"""Uninterrupted AI requests while a deploy runs (AIH-TASK-343, design #916 v11 §7).

三种请求同时跑，都走 `/anthropic/v1/messages`，都不重试：

- 短请求：每秒 5 个，供应商 0.3 秒回答；
- 长请求：供应商拖 45 秒，`long_lanes` 路，每路一个接一个。设计写的是 60 秒，但服务自己的上游时限
  约 52 秒就返回 AI_PROVIDER_TIMEOUT（AIH-TASK-292 演练测得），与部署无关，所以用 45 秒；
- 慢速上传：约 6 MB，匀速发约 40 秒，`upload_lanes` 路，每路一个接一个。

长请求与上传的各路错开着起跑。路数是为「不等旧工作进程」那条反证定的：会失败的是在「只走 api」期间
开始、在 api 停机期间才发完的上传。api 要等手上的长请求答完才停，长请求每隔约 11 秒起一个，停机
总有三十多秒以上；上传每隔 5 秒起一个，切走之前十来秒里总有几个。只有一路长请求时，剩余时间碰巧
很短就看不到失败（实测过）。

并发不超过现有限额：nginx 每个来源每秒 10 个、可突发 120 个；应用每个进程同时处理 2 个大请求，
慢速上传先由 nginx 收齐才转给应用，占名额的时间很短，错开之后不会排队。
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

PATH = "/anthropic/v1/messages"
FEATURE = "customer_service.reply"
SHORT, LONG, UPLOAD = "short", "long", "upload"
KINDS = (SHORT, LONG, UPLOAD)

# 比应用的总时限（75 秒）加慢速上传都长：客户端自己不先放弃。
CLIENT_TIMEOUT_SECONDS = 150


@dataclass(frozen=True)
class Target:
    """Where to send, and the caller's key (made for this run, in the test database)."""

    host: str
    port: int
    client_id: str
    token: str = field(repr=False)
    model: str


@dataclass(frozen=True)
class Profile:
    short_per_second: float = 5.0
    short_delay: float = 0.3
    long_seconds: float = 45.0
    long_lanes: int = 4  # 0 是不跑
    upload_lanes: int = 8  # 0 是不跑
    upload_bytes: int = 6_000_000
    upload_seconds: float = 40.0


@dataclass(frozen=True)
class Result:
    request_id: str
    kind: str
    started: float  # epoch 秒
    finished: float
    status: int  # 0 是没拿到应答
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.error


class Load:
    """`with Load(...) as load:` sends until the block ends, then lets every request finish."""

    def __init__(self, name: str, target: Target, profile: Profile = Profile()) -> None:
        self.name = name
        self.target = target
        self.profile = profile
        self._results: list[Result] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._loops: list[threading.Thread] = []

    def __enter__(self) -> Load:
        profile = self.profile
        self._loop(self._shorts)
        for lane in range(profile.long_lanes):
            self._lane(LONG, lane, profile.long_seconds, profile.long_seconds / profile.long_lanes)
        for lane in range(profile.upload_lanes):
            self._lane(UPLOAD, lane, 0.0, profile.upload_seconds / profile.upload_lanes)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        for thread in self._loops:
            thread.join()
        for thread in self._threads:
            thread.join()

    @property
    def results(self) -> list[Result]:
        with self._lock:
            return sorted(self._results, key=lambda result: result.started)

    @property
    def failures(self) -> list[Result]:
        return [result for result in self.results if not result.ok]

    def wait_until_answered(self, seconds: float = 30) -> None:
        """Do not start a deploy before the load is known to work."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if any(result.ok for result in self.results):
                return
            time.sleep(0.2)
        raise AssertionError(f"no request succeeded within {seconds}s: {self.results[:3]}")

    def summary(self) -> str:
        lines = [f"load {self.name}:"]
        for kind in KINDS:
            of_kind = [result for result in self.results if result.kind == kind]
            if of_kind:
                failed = sum(not result.ok for result in of_kind)
                slowest = max(result.finished - result.started for result in of_kind)
                lines.append(
                    f"  {kind}: {len(of_kind)} requests, {failed} failed, slowest {slowest:.1f}s"
                )
        for result in self.failures[:20]:
            when = time.strftime("%H:%M:%S", time.gmtime(result.finished))
            lines.append(f"  failed {when} {result.request_id}: {result.status} {result.error}")
        return "\n".join(lines)

    # -- senders --

    def _loop(self, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target, daemon=True)
        self._loops.append(thread)
        thread.start()

    def _shorts(self) -> None:
        profile = self.profile
        began = time.monotonic()
        number = 0
        while not self._stop.is_set():
            thread = threading.Thread(
                target=self._send, args=(SHORT, f"0-{number}", profile.short_delay), daemon=True
            )
            self._threads.append(thread)
            thread.start()
            number += 1
            # 按起点算下一次的时刻，不累积误差
            self._stop.wait(max(0.0, began + number / profile.short_per_second - time.monotonic()))

    def _lane(self, kind: str, lane: int, delay: float, stagger: float) -> None:
        def repeat() -> None:
            self._stop.wait(lane * stagger)
            number = 0
            while not self._stop.is_set():
                self._send(kind, f"{lane}-{number}", delay)
                number += 1

        self._loop(repeat)

    def _send(self, kind: str, number: str, delay: float) -> None:
        request_id = f"{self.name}-{kind}-{number}"
        padding = "x" * (self.profile.upload_bytes if kind == UPLOAD else 1)
        body = json.dumps(
            {
                "model": self.target.model,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": f"{request_id} {delay} {padding}"}],
            }
        ).encode()
        started = time.time()
        status, error = 0, ""
        connection = http.client.HTTPConnection(
            self.target.host, self.target.port, timeout=CLIENT_TIMEOUT_SECONDS
        )
        try:
            connection.putrequest("POST", PATH)
            for name, value in self._headers(len(body)).items():
                connection.putheader(name, value)
            connection.endheaders()
            if kind == UPLOAD:
                self._trickle(connection, body)
            else:
                connection.send(body)
            response = connection.getresponse()
            answer = response.read()
            status = response.status
            if status != 200:
                error = answer[:200].decode("utf-8", "replace")
            elif json.loads(answer)["content"][0]["text"] != request_id:
                error = "the answer belongs to another request"
        except (OSError, http.client.HTTPException, ValueError, LookupError) as exc:
            error = repr(exc)
        finally:
            connection.close()
        with self._lock:
            self._results.append(Result(request_id, kind, started, time.time(), status, error))

    def _headers(self, length: int) -> dict[str, str]:
        return {
            "X-Api-Key": self.target.token,
            "X-Acuven-Client-Id": self.target.client_id,
            "anthropic-version": "2023-06-01",
            "X-Acuven-Feature": FEATURE,
            "Content-Type": "application/json",
            "Content-Length": str(length),
        }

    def _trickle(self, connection: http.client.HTTPConnection, body: bytes) -> None:
        steps = max(1, round(self.profile.upload_seconds * 2))
        size = -(-len(body) // steps)
        began = time.monotonic()
        for step in range(steps):
            connection.send(body[step * size : (step + 1) * size])
            due = began + (step + 1) * self.profile.upload_seconds / steps
            time.sleep(max(0.0, due - time.monotonic()))
