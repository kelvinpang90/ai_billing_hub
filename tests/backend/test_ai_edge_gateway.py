"""Real nginx in front of a stub upstream, the real SDK on the other side (设计闸门 #911 v7 §7).

覆盖 §7 的「nginx 自产错误」与「地址与查询参数」两行在边缘这一层的部分：
用与 docker-compose.yml 相同的 nginx 镜像在 docker 里跑 deploy/nginx/billing.conf，
官方 SDK 经它访问一个只会按脚本应答的测试上游（另起的 Python 进程，不是应用，
不调用真实的 Anthropic）。

对配置只做 `edge_config` 里写明的替换：上游地址、解析器、监听端口；读超时用例另把
新 location 的 90 秒改短。容器用宿主机网络，上游写成回环 IP，所以解析器不会被用到。

「SDK 发了几次」数的是 nginx 访问日志里这个路径的行数（访问日志在镜像里就是容器的 stdout）；
「上游被调了几次」数的是测试上游收完请求体后记下的行数。

没有 docker 时整个文件 skip：CI 有 docker，而且 CI 把 skip 判成失败。
容器名与端口按 xdist worker 区分，每个用例结束时删掉容器、杀掉上游。
"""

from __future__ import annotations

import concurrent.futures
import http.client
import importlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
import yaml

from app.ai_api import anthropic_routes

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = REPO_ROOT / "docker-compose.yml"
NGINX_CONF = REPO_ROOT / "deploy" / "nginx" / "billing.conf"
NGINX_HEADERS = REPO_ROOT / "deploy" / "nginx" / "billing-proxy-headers.inc"
NGINX_CONF_DIR = "/etc/nginx/conf.d"

LOOPBACK = "127.0.0.1"
PATH = anthropic_routes.PATH
# 低于 Linux 的临时端口范围（32768 起），出站连接占不到它们。每个 worker 一段。
PORT_BASE = 29100
PORTS_PER_WORKER = 3
# 读超时用例把 90 秒换成它；其余用例不动。
SHORT_READ_TIMEOUT_SECONDS = 2
# §2.0「等待与重试」：读超时 ≥ 100 秒才可以用 SDK 默认的重试。写明 2 次，用例不随 SDK 默认值变。
SDK_TIMEOUT_SECONDS = 100.0
SDK_RETRIES = 2
DOCKER_SECONDS = 60.0
PULL_SECONDS = 300.0
STARTUP_SECONDS = 30.0
WAIT_SECONDS = 10.0
RATE_LIMIT_REQUESTS = 300
# limit_req 的 burst=120 nodelay：一开始连续放行 1 + 120 个，之后按每秒 10 个补。
BURST_PASSES = 121
RATE_PER_SECOND = 10

MODEL = "claude-haiku-5-5"
REQUEST_ID = "01JEDGETESTREQUEST00000000"
REQUEST = {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "Hello"}]}
REPLY = {
    "id": "msg_edge_test",
    "type": "message",
    "role": "assistant",
    "model": MODEL,
    "content": [{"type": "text", "text": "answer", "citations": None}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {
        "input_tokens": 10,
        "output_tokens": 4,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    },
}
GATEWAY_UNAVAILABLE = {
    "type": "error",
    "error": {
        "type": "api_error",
        "code": "AI_GATEWAY_UNAVAILABLE",
        "message": "AI gateway is unavailable.",
    },
    "request_id": None,
}

# 测试上游：收完请求体后记一行路径（含查询串），再按脚本应答；脚本为 null 时一直不答。
# 用 -I 起，只用标准库。
STUB = r"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

port, spec, log = int(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with open(log, "a", encoding="utf-8") as sink:
            sink.write(self.path + "\n")
        if spec is None:
            time.sleep(3600)
            return
        body = spec["body"].encode()
        self.send_response(spec["status"])
        for name, value in spec["headers"].items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer


ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""

Spec = dict[str, Any] | None


def _docker(*args: str, timeout: float = DOCKER_SECONDS, check: bool = True) -> Any:
    docker = shutil.which("docker")
    assert docker is not None
    done = subprocess.run([docker, *args], capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        pytest.fail(f"docker {args[0]} exited {done.returncode}:\n{done.stderr}", pytrace=False)
    return done


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return _docker("info", timeout=30.0, check=False).returncode == 0
    except subprocess.TimeoutExpired:
        return False


@pytest.fixture(scope="session")
def nginx_image() -> str:
    if not _docker_available():
        pytest.skip("docker is not available here; CI has docker and counts this skip as a failure")
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    image = compose["services"]["billing_nginx"]["image"]
    if _docker("image", "inspect", image, check=False).returncode != 0:
        _docker("pull", image, timeout=PULL_SECONDS)
    return image


def _load_sdk() -> ModuleType:
    try:
        return importlib.import_module("anthropic")
    except ImportError:
        pytest.fail(
            "The official anthropic SDK is not installed; pyproject.toml's dev extra declares it.",
            pytrace=False,
        )


def _worker_slot() -> tuple[str, int]:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    matched = re.fullmatch(r"gw([0-9]+)", worker)
    index = int(matched.group(1)) + 1 if matched else 0
    return worker or "main", PORT_BASE + index * PORTS_PER_WORKER


def _replace_once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"billing.conf no longer has exactly one `{old}`; update this test"
    return text.replace(old, new)


def edge_config(
    edge_port: int, upstream_port: int, frontend_port: int, read_timeout: int | None = None
) -> str:
    """billing.conf with only the substitutions listed here; everything else is the real file."""
    text = NGINX_CONF.read_text(encoding="utf-8")
    text = _replace_once(text, "listen 80;", f"listen {LOOPBACK}:{edge_port};")
    text = _replace_once(
        text,
        "resolver 127.0.0.11 valid=10s ipv6=off;",
        f"resolver {LOOPBACK} valid=10s ipv6=off;",
    )
    text = _replace_once(
        text,
        "set $billing_api http://billing_api:8000;",
        f"set $billing_api http://{LOOPBACK}:{upstream_port};",
    )
    text = _replace_once(
        text,
        "set $billing_frontend http://frontend:80;",
        f"set $billing_frontend http://{LOOPBACK}:{frontend_port};",
    )
    if read_timeout is not None:
        start = text.index(f"location = {PATH} {{")
        end = text.index("}", start)
        block = _replace_once(
            text[start:end], "proxy_read_timeout 90s;", f"proxy_read_timeout {read_timeout}s;"
        )
        text = text[:start] + block + text[end:]
    return text


def security_headers() -> dict[str, str]:
    """The server-level `add_header … always` lines of billing.conf, comments excluded."""
    found = re.findall(
        r'^\s*add_header\s+(\S+)\s+"([^"]*)"\s+always;',
        NGINX_CONF.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    assert len(found) == 5, found
    return dict(found)


def assert_security_headers(headers: Any) -> None:
    for name, value in security_headers().items():
        assert headers.get(name) == value, name


def _wait_until(condition: Callable[[], bool], what: str, seconds: float = WAIT_SECONDS) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what}: not reached within {seconds} s")
        time.sleep(0.05)


def _listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex((LOOPBACK, port)) == 0


def _assert_free(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((LOOPBACK, port))
        except OSError:
            pytest.fail(f"port {port} on {LOOPBACK} is taken; this worker's ports must be free")


def app_error(code: str) -> dict[str, Any]:
    """What the application itself answers for `code`: the real response, byte for byte."""
    response = anthropic_routes._error_response(REQUEST_ID, anthropic_routes._Failure(code))
    headers = {
        name: value
        for name, value in response.headers.items()
        if name not in {"content-length", "content-type"}
    }
    return {"status": response.status_code, "headers": headers, "body": response.body.decode()}


SUCCESS = {
    "status": 200,
    "headers": {anthropic_routes.REQUEST_ID_HEADER: REQUEST_ID},
    "body": json.dumps(REPLY),
}


@dataclass
class Edge:
    sdk: ModuleType
    image: str
    name: str
    directory: Path
    edge_port: int
    upstream_port: int
    frontend_port: int
    upstream: subprocess.Popen[bytes] | None = None

    @property
    def upstream_log(self) -> Path:
        return self.directory / "upstream.log"

    def url(self, path: str) -> str:
        return f"http://{LOOPBACK}:{self.edge_port}{path}"

    def start(self, read_timeout: int | None = None) -> None:
        for port in (self.edge_port, self.upstream_port, self.frontend_port):
            _assert_free(port)
        conf_dir = self.directory / "conf.d"
        conf_dir.mkdir()
        (conf_dir / "billing.conf").write_text(
            edge_config(self.edge_port, self.upstream_port, self.frontend_port, read_timeout),
            encoding="utf-8",
        )
        shutil.copy(NGINX_HEADERS, conf_dir / NGINX_HEADERS.name)
        # 挂整个目录，与 compose 一样遮住镜像自带的 default.conf。
        _docker(
            "run",
            "--detach",
            "--name",
            self.name,
            "--network",
            "host",
            "--mount",
            f"type=bind,source={conf_dir},target={NGINX_CONF_DIR},readonly",
            self.image,
        )
        deadline = time.monotonic() + STARTUP_SECONDS
        with httpx2.Client(trust_env=False, timeout=2.0) as client:
            while True:
                try:
                    if client.get(self.url("/nginx-health")).status_code == 200:
                        return
                except httpx2.HTTPError:
                    pass
                running = _docker("inspect", "-f", "{{.State.Running}}", self.name, check=False)
                if running.stdout.strip() != "true" or time.monotonic() > deadline:
                    logs = _docker("logs", self.name, check=False)
                    pytest.fail(f"nginx did not start:\n{logs.stderr}", pytrace=False)
                time.sleep(0.1)

    def serve(self, spec: Spec) -> None:
        """Start the stub upstream; `None` means it receives the request and never answers."""
        self.upstream = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                STUB,
                str(self.upstream_port),
                json.dumps(spec),
                str(self.upstream_log),
            ]
        )
        _wait_until(lambda: _listening(self.upstream_port), "the stub upstream listens")

    def kill_upstream(self) -> None:
        assert self.upstream is not None
        self.upstream.kill()
        self.upstream.wait(WAIT_SECONDS)

    def upstream_paths(self) -> list[str]:
        if not self.upstream_log.exists():
            return []
        return self.upstream_log.read_text(encoding="utf-8").splitlines()

    def edge_entries(self) -> list[dict[str, Any]]:
        """Access-log lines for the standard interface; `uri` carries no query string."""
        entries = []
        for line in _docker("logs", self.name).stdout.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("uri") == PATH:
                entries.append(entry)
        return entries

    def wait_for_entries(self, count: int) -> list[dict[str, Any]]:
        _wait_until(lambda: len(self.edge_entries()) >= count, f"{count} access-log lines")
        return self.edge_entries()

    def client(self) -> Any:
        """Configured the way §2.0 lets a product keep the SDK's retries: read timeout ≥ 100 s."""
        return self.sdk.Anthropic(
            api_key="edge-test-key",
            base_url=self.url("/anthropic"),
            default_headers={
                "X-Acuven-Client-Id": "aic_edge_test",
                "X-Acuven-Feature": "edge.test",
            },
            max_retries=SDK_RETRIES,
            timeout=SDK_TIMEOUT_SECONDS,
        )

    def close(self) -> None:
        if self.upstream is not None and self.upstream.poll() is None:
            self.kill_upstream()
        _docker("rm", "--force", self.name, check=False)


@pytest.fixture
def edge(nginx_image: str, tmp_path: Path) -> Iterator[Edge]:
    worker, base = _worker_slot()
    item = Edge(
        sdk=_load_sdk(),
        image=nginx_image,
        name=f"aih-edge-test-{worker}",
        directory=tmp_path,
        edge_port=base,
        upstream_port=base + 1,
        frontend_port=base + 2,
    )
    # 上一轮崩掉留下的同名容器。
    _docker("rm", "--force", item.name, check=False)
    try:
        yield item
    finally:
        item.close()


def _create(client: Any) -> Any:
    """One SDK call; the raised error is returned so a worker thread can hand it back."""
    try:
        return client.messages.create(**REQUEST)
    except Exception as error:
        return error


def assert_gateway_unavailable(edge: Edge, error: Any, upstream_status: str) -> None:
    """424, the §2.3 shape, no x-should-retry from this layer, the SDK sent it once.

    `upstream_status` is what nginx itself produced before error_page turned it into 424.
    """
    assert isinstance(error, edge.sdk.APIStatusError), error
    # 5xx 一律是 InternalServerError，SDK 会重试它；424 不是。
    assert not isinstance(error, edge.sdk.InternalServerError)
    assert error.status_code == 424
    assert error.response.json() == GATEWAY_UNAVAILABLE
    assert error.response.headers["content-type"].startswith("application/json")
    assert "x-should-retry" not in error.response.headers
    assert_security_headers(error.response.headers)
    entries = edge.wait_for_entries(1)
    assert [(entry["status"], entry["upstream_status"]) for entry in entries] == [
        (424, upstream_status)
    ]


# --- 对照：成功与应用自己返回的错误原样通过 ---


def test_a_success_passes_through_with_the_security_headers(edge: Edge) -> None:
    edge.start()
    edge.serve(SUCCESS)

    raw = edge.client().messages.with_raw_response.create(**REQUEST)

    assert raw.status_code == 200
    assert raw.parse().content[0].text == "answer"
    assert raw.headers[anthropic_routes.REQUEST_ID_HEADER] == REQUEST_ID
    assert_security_headers(raw.headers)
    assert edge.upstream_paths() == [PATH]
    assert [entry["status"] for entry in edge.wait_for_entries(1)] == [200]


@pytest.mark.parametrize(
    ("code", "attempts"),
    [
        # 可以重试：没有产生费用。SDK 默认再发两次，三次都到了上游。
        ("AI_PROVIDER_UNAVAILABLE", 1 + SDK_RETRIES),
        # 不许重试：对方可能已计费。只发一次。
        ("AI_PROVIDER_RESULT_UNKNOWN", 1),
    ],
)
def test_the_applications_own_502_passes_through_and_x_should_retry_decides(
    edge: Edge, code: str, attempts: int
) -> None:
    """nginx 默认不拦截上游返回的错误：应用的 502 带着 x-should-retry 原样到 SDK（§2.3）。"""
    spec = app_error(code)
    assert spec["status"] == 502
    edge.start()
    edge.serve(spec)

    error = _create(edge.client())

    assert isinstance(error, edge.sdk.InternalServerError), error
    assert error.status_code == 502
    assert error.response.json() == json.loads(spec["body"])
    assert error.response.headers["x-should-retry"] == spec["headers"]["x-should-retry"]
    assert error.response.headers[anthropic_routes.REQUEST_ID_HEADER] == REQUEST_ID
    assert_security_headers(error.response.headers)
    assert edge.upstream_paths() == [PATH] * attempts
    entries = edge.wait_for_entries(attempts)
    assert [(entry["status"], entry["upstream_status"]) for entry in entries] == [
        (502, "502")
    ] * attempts


# --- nginx 自己产生的 502、504 改成 424（§2.3），SDK 只发一次 ---


def test_an_upstream_that_is_not_running_answers_424_once(edge: Edge) -> None:
    edge.start()

    error = _create(edge.client())

    # 连接被拒：nginx 自己的 502。
    assert_gateway_unavailable(edge, error, "502")
    assert edge.upstream_paths() == []


def test_an_upstream_killed_mid_request_answers_424_once(edge: Edge) -> None:
    edge.start()
    edge.serve(None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_create, edge.client())
        # 上游已经收完请求体、正在「处理」时把进程杀掉。
        _wait_until(lambda: edge.upstream_paths() == [PATH], "the upstream received the request")
        edge.kill_upstream()
        error = pending.result(timeout=WAIT_SECONDS)

    # 连接在应答头之前断开：nginx 自己的 502。
    assert_gateway_unavailable(edge, error, "502")
    assert edge.upstream_paths() == [PATH]


def test_an_upstream_past_the_read_timeout_answers_424_once(edge: Edge) -> None:
    edge.start(read_timeout=SHORT_READ_TIMEOUT_SECONDS)
    edge.serve(None)

    started = time.monotonic()
    error = _create(edge.client())
    waited = time.monotonic() - started

    # 超过读超时：nginx 自己的 504。
    assert_gateway_unavailable(edge, error, "504")
    assert SHORT_READ_TIMEOUT_SECONDS <= waited < SDK_TIMEOUT_SECONDS
    assert edge.upstream_paths() == [PATH]


# --- nginx 自己拒绝的请求：413、429 ---


def test_an_oversized_body_is_refused_with_413_before_the_upstream(edge: Edge) -> None:
    """Content-Length 超过 30m 时 nginx 不读正文就回 413；这里只发请求头，不必真的传 30 MB。"""
    edge.start()
    edge.serve(SUCCESS)
    status, _, message = anthropic_routes._ERRORS["PAYLOAD_TOO_LARGE"]
    connection = http.client.HTTPConnection(LOOPBACK, edge.edge_port, timeout=WAIT_SECONDS)
    try:
        connection.putrequest("POST", PATH)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(30 * 1024 * 1024 + 1))
        connection.endheaders()
        response = connection.getresponse()
        body = json.loads(response.read())
        headers = httpx2.Headers(response.getheaders())
    finally:
        connection.close()

    assert response.status == status == 413
    assert body == {
        "type": "error",
        "error": {
            "type": anthropic_routes._ERROR_TYPES[413],
            "code": "PAYLOAD_TOO_LARGE",
            "message": message,
        },
        "request_id": None,
    }
    assert headers["content-type"].startswith("application/json")
    assert "x-should-retry" not in headers
    assert_security_headers(headers)
    assert edge.upstream_paths() == []


def test_the_rate_limit_answers_429_with_the_sdk_shape(edge: Edge) -> None:
    """每来源每分钟 600 次、突发 120 且 nodelay：前 121 个立刻放行，之后按每秒 10 个补。"""
    edge.start()
    edge.serve(SUCCESS)

    responses = []
    with httpx2.Client(trust_env=False, timeout=WAIT_SECONDS) as client:
        started = time.monotonic()
        for _ in range(RATE_LIMIT_REQUESTS):
            responses.append(client.post(edge.url(PATH), json=REQUEST))
        elapsed = time.monotonic() - started

    statuses = [response.status_code for response in responses]
    assert set(statuses) == {200, 429}
    assert statuses[:BURST_PASSES] == [200] * BURST_PASSES
    passed = statuses.count(200)
    assert passed <= BURST_PASSES + RATE_PER_SECOND * elapsed + 1, (passed, elapsed)
    assert len(edge.upstream_paths()) == passed

    limited = next(response for response in responses if response.status_code == 429)
    assert limited.json() == {
        "type": "error",
        "error": {
            "type": "rate_limit_error",
            "code": "RATE_LIMITED",
            "message": "Too many requests.",
        },
        "request_id": None,
    }
    assert limited.headers["content-type"].startswith("application/json")
    # 这一层不加 x-should-retry：SDK 对 429 默认就重试（§2.7）。
    assert "x-should-retry" not in limited.headers
    assert_security_headers(limited.headers)


# --- 地址与查询参数（§2.1、§2.7） ---


def test_the_query_string_reaches_the_application_unchanged(edge: Edge) -> None:
    """`?beta=true` 由应用放行、其他查询参数由应用回 400；边缘只管原样转过去。"""
    edge.start()
    edge.serve(SUCCESS)

    with httpx2.Client(trust_env=False, timeout=WAIT_SECONDS) as client:
        for query in ("?beta=true", "?other=1"):
            response = client.post(edge.url(PATH + query), json=REQUEST)
            assert response.status_code == 200, query
            assert_security_headers(response.headers)

    assert edge.upstream_paths() == [PATH + "?beta=true", PATH + "?other=1"]


def test_other_paths_under_anthropic_are_404_and_never_proxied(edge: Edge) -> None:
    edge.start()
    edge.serve(SUCCESS)

    with httpx2.Client(trust_env=False, timeout=WAIT_SECONDS) as client:
        for path in (
            "/anthropic/",
            "/anthropic/v1/complete",
            "/anthropic/v1/messages/",
            "/anthropic/v1/messages/count_tokens",
            "/anthropic/v1/models",
        ):
            for method in ("GET", "POST"):
                response = client.request(method, edge.url(path), json=REQUEST)
                assert response.status_code == 404, (method, path)

    assert edge.upstream_paths() == []
