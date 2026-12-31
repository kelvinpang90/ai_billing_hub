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

另有两种由用例控制何时结束的请求（AIH-TASK-345）：`SlowUpload` 上传到剩最后一段时停住，
`SlowDownload` 慢慢读一个导出，都到用例说可以了才一口气做完。

并发不超过现有限额：nginx 每个来源每秒 10 个、可突发 120 个；应用每个进程同时处理 2 个大请求，
慢速上传先由 nginx 收齐才转给应用，占名额的时间很短，错开之后不会排队。
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

PATH = "/anthropic/v1/messages"
FEATURE = "customer_service.reply"
SHORT, LONG, UPLOAD = "short", "long", "upload"
KINDS = (SHORT, LONG, UPLOAD)

EXPORT_PATH = "/api/v1/customer/usage-events/export"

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


def ask(
    target: Target,
    request_id: str,
    delay: float,
    *,
    kind: str = SHORT,
    padding: int = 1,
    send: Callable[[http.client.HTTPConnection, bytes], None] | None = None,
) -> Result:
    """One request, never retried. `send` decides how the body goes out; at once by default."""
    body = json.dumps(
        {
            "model": target.model,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": f"{request_id} {delay} {'x' * padding}"}],
        }
    ).encode()
    headers = {
        "X-Api-Key": target.token,
        "X-Acuven-Client-Id": target.client_id,
        "anthropic-version": "2023-06-01",
        "X-Acuven-Feature": FEATURE,
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }
    started = time.time()
    status, error = 0, ""
    connection = http.client.HTTPConnection(
        target.host, target.port, timeout=CLIENT_TIMEOUT_SECONDS
    )
    try:
        connection.putrequest("POST", PATH)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()
        if send is None:
            connection.send(body)
        else:
            send(connection, body)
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
    return Result(request_id, kind, started, time.time(), status, error)


class SlowUpload:
    """A 6 MB request that is complete except for its end until `finish()` is called.

    等的时候每秒发一个字节：nginx 两次收到数据之间最多等 60 秒。
    """

    HELD_BACK = 1000

    def __init__(self, target: Target, request_id: str, *, size: int = 6_000_000) -> None:
        self.request_id = request_id
        self._arguments = (target, request_id, 0.0)
        self._size = size
        self._waiting = threading.Event()
        self._finish = threading.Event()
        self._result: Result | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self, seconds: float = 30) -> None:
        """Returns once only the end is missing."""
        self._thread.start()
        assert self._waiting.wait(seconds), f"{self.request_id} is not under way within {seconds}s"

    def finish(self) -> None:
        self._finish.set()

    def result(self, seconds: float = CLIENT_TIMEOUT_SECONDS) -> Result:
        self._thread.join(seconds)
        assert self._result is not None, f"{self.request_id} was not answered within {seconds}s"
        return self._result

    def _run(self) -> None:
        self._result = ask(*self._arguments, kind=UPLOAD, padding=self._size, send=self._hold)

    def _hold(self, connection: http.client.HTTPConnection, body: bytes) -> None:
        sent = len(body) - self.HELD_BACK
        connection.send(body[:sent])
        self._waiting.set()
        while not self._finish.wait(1) and sent < len(body) - 1:
            connection.send(body[sent : sent + 1])
            sent += 1
        self._finish.wait()
        connection.send(body[sent:])


class SlowDownload:
    """A CSV export read slowly until `finish()`, then to its end as fast as it comes.

    每个接口同时只做一个导出：被占用（503 `EXPORT_BUSY`）就隔一会再试，直到有一个接口接下。

    沿途的内核缓冲区能装下十几 MB，机器不同、大小也不同。读得要够慢，85 秒后接口那边
    才一定还有没发完的；每秒 50 KB 时，CI 上出现过 nginx 在第 84 秒就全部接走。
    也不能更慢：nginx 60 秒写不出去就断开。
    """

    BYTES_PER_SECOND = 20_000

    def __init__(self, target: Target, name: str, query: str, token: str) -> None:
        self.name = name
        self.busy = 0  # 被拒了几次
        self.received = 0
        self.length = 0
        self.lines = 0
        self.error = ""
        self.finished = 0.0  # epoch 秒
        self._target = target
        self._path = f"{EXPORT_PATH}?{query}"
        self._token = token
        self._begun = threading.Event()
        self._finish = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self, seconds: float = 60) -> None:
        """Returns once the export is on its way."""
        self._thread.start()
        assert self._begun.wait(seconds), f"{self.name} did not begin within {seconds}s"
        assert not self.error, f"{self.name}: {self.error}"

    @property
    def running(self) -> bool:
        return self._begun.is_set() and self._thread.is_alive()

    @property
    def complete(self) -> bool:
        return not self.error and 0 < self.length == self.received

    def finish(self) -> None:
        self._finish.set()

    def join(self, seconds: float = 60) -> None:
        self._thread.join(seconds)
        assert not self._thread.is_alive(), f"{self.name} did not end within {seconds}s"

    def summary(self) -> str:
        state = "complete" if self.complete else f"NOT complete {self.error}"
        return (
            f"  {self.name}: {state}, {self.received} of {self.length} bytes, {self.lines} lines,"
            f" refused {self.busy} times before it began"
        )

    def _run(self) -> None:
        try:
            while not self._try():
                self.busy += 1
                time.sleep(0.5)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            self.error = repr(exc)
        self.finished = time.time()
        self._begun.set()

    def _try(self) -> bool:
        target = self._target
        connection = http.client.HTTPConnection(target.host, target.port)
        # 收得少，数据才留在接口那边；接收缓冲要在连接之前改
        connection.sock = socket.socket()
        connection.sock.settimeout(CLIENT_TIMEOUT_SECONDS)
        connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65_536)
        connection.sock.connect((target.host, target.port))
        try:
            headers = {"Authorization": f"Bearer {self._token}"}
            connection.request("GET", self._path, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                answer = response.read(300).decode("utf-8", "replace")
                if response.status == 503 and "EXPORT_BUSY" in answer:
                    return False
                raise ValueError(f"{response.status} {answer}")
            self.length = int(response.headers["Content-Length"])
            self._begun.set()
            while chunk := response.read(self.BYTES_PER_SECOND // 10):
                self.received += len(chunk)
                self.lines += chunk.count(b"\n")
                self._finish.wait(0.1)
            return True
        finally:
            connection.close()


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
                if not self._send(kind, f"{lane}-{number}", delay):
                    # 入口不在时连接马上被拒：不歇一下，一路一秒能发出几十个
                    self._stop.wait(1)
                number += 1

        self._loop(repeat)

    def _send(self, kind: str, number: str, delay: float) -> bool:
        request_id = f"{self.name}-{kind}-{number}"
        if kind == UPLOAD:
            result = ask(
                *(self.target, request_id, delay),
                kind=kind,
                padding=self.profile.upload_bytes,
                send=self._trickle,
            )
        else:
            result = ask(self.target, request_id, delay, kind=kind)
        with self._lock:
            self._results.append(result)
        return result.ok

    def _trickle(self, connection: http.client.HTTPConnection, body: bytes) -> None:
        steps = max(1, round(self.profile.upload_seconds * 2))
        size = -(-len(body) // steps)
        began = time.monotonic()
        for step in range(steps):
            connection.send(body[step * size : (step + 1) * size])
            due = began + (step + 1) * self.profile.upload_seconds / steps
            time.sleep(max(0.0, due - time.monotonic()))
