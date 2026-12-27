"""The real app on a loopback port for the official Anthropic SDK tests (registered in conftest.py).

设计闸门 #911 v7 §7「SDK 兼容」：真实的 SDK 经真实的 HTTP
打到 uvicorn 起的应用。应用发往 Anthropic 的请求在 transport 层
接到 `ScriptedAnthropic`：它记下每一次请求并按脚本应答，
不调用真实的 Anthropic。鉴权、模型目录、outbox 写入都是真的，
库是 SQLite 临时文件。

没装 SDK 时 fixture 直接失败，不 skip：CI 按 pyproject.toml 的
dev 依赖装它，缺了就是环境坏了。SDK 只在 fixture 里导入，
没装时其他测试文件照常收集。

不以 `test_` 开头，pytest 不会把它当用例收集。conftest.py 导入它时
还没执行 `pytest_configure`，而 test_ai_messages_api 在模块顶层
读库地址，所以用例辅助模块都在 fixture 里才导入。
"""

from __future__ import annotations

import importlib
import inspect
import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.ai_api import anthropic_routes
from app.ai_api.anthropic_provider import send_message
from app.ai_api.database import AiDatabaseExecutor, create_ai_session_factory
from app.ai_api.held import HeldBuffer
from app.ai_api.large_requests import LargeRequestSlots
from app.ai_api.outbox import AiUsageOutbox
from app.ai_api.routes import AiRuntime
from app.main import create_app

# 唯一的地址：本机回环。端口由系统临时分配。
LOOPBACK = "127.0.0.1"
SDK_MODULE = "anthropic"
STARTUP_SECONDS = 10.0
STOP_SECONDS = 10.0
WAIT_SECONDS = 8.0

Responder = Callable[[httpx2.Request], Any]


@dataclass
class ScriptedAnthropic:
    """The mocked Anthropic: records every request the app sends, answers from a script.

    `then` 排上接下来几次的应答，用完后都用 `default`。
    应答函数可以是协程，用来放慢应答。
    """

    default: Responder
    script: list[Responder] = field(default_factory=list)
    requests: list[httpx2.Request] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def then(self, *responders: Responder) -> None:
        with self._lock:
            self.script.extend(responders)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        with self._lock:
            self.requests.append(request)
            responder = self.script.pop(0) if self.script else self.default
        result = responder(request)
        return await result if inspect.isawaitable(result) else result


@dataclass(frozen=True)
class HubRequest:
    """One HTTP request as the app received it: path, raw query, lower-cased headers."""

    path: str
    query: str
    headers: tuple[tuple[str, str], ...]

    def header(self, name: str) -> list[str]:
        return [value for key, value in self.headers if key == name.lower()]


def _recording(app: FastAPI, sink: list[HubRequest]) -> Callable[..., Any]:
    async def asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            sink.append(
                HubRequest(
                    scope["path"],
                    scope["query_string"].decode("latin-1"),
                    tuple(
                        (name.decode("latin-1").lower(), value.decode("latin-1"))
                        for name, value in scope["headers"]
                    ),
                )
            )
        await app(scope, receive, send)

    return asgi


@dataclass
class SdkServer:
    sdk: ModuleType
    app: FastAPI
    factory: sessionmaker[Session]
    runtime: AiRuntime
    a: Any
    b: Any
    key_a: tuple[str, str]
    key_b: tuple[str, str]
    base_url: str
    provider: ScriptedAnthropic
    received: list[HubRequest]

    @property
    def messages_url(self) -> str:
        return self.base_url + "/v1/messages"

    def client(
        self,
        key: tuple[str, str] | None = None,
        *,
        feature: str,
        conversation_id: str | None = None,
        **options: Any,
    ) -> Any:
        """An SDK client configured the way §2.0 tells a product to: key, client id, feature."""
        client_id, token = key or self.key_a
        headers = {"X-Acuven-Client-Id": client_id, "X-Acuven-Feature": feature}
        if conversation_id is not None:
            headers["X-Acuven-Conversation-Id"] = conversation_id
        return self.sdk.Anthropic(
            api_key=token, base_url=self.base_url, default_headers=headers, **options
        )

    def hub_requests(self) -> list[HubRequest]:
        return [item for item in self.received if item.path == anthropic_routes.PATH]

    def rows(self) -> list[AiUsageOutbox]:
        with self.factory() as session:
            return list(session.scalars(select(AiUsageOutbox).order_by(AiUsageOutbox.id)))

    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(row.payload_json) for row in self.rows()]

    def idle(self) -> bool:
        return not anthropic_routes._in_flight

    def wait_until(self, condition: Callable[[], bool], seconds: float = WAIT_SECONDS) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                raise AssertionError(f"not reached within {seconds} s")
            time.sleep(0.02)


def _load_sdk() -> ModuleType:
    try:
        return importlib.import_module(SDK_MODULE)
    except ImportError:
        pytest.fail(
            "The official anthropic SDK is not installed; pyproject.toml's dev extra declares it.",
            pytrace=False,
        )


def _start(asgi: Callable[..., Any]) -> tuple[uvicorn.Server, threading.Thread, int]:
    config = uvicorn.Config(
        asgi,
        host=LOOPBACK,
        port=0,
        interface="asgi3",
        lifespan="off",
        loop="asyncio",
        http="h11",
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=5,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="ai-sdk-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + STARTUP_SECONDS
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            server.should_exit = True
            pytest.fail("uvicorn did not start on the loopback address", pytrace=False)
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, port


@pytest.fixture
def ai_sdk_server(tmp_path, monkeypatch) -> Iterator[SdkServer]:
    """Deadline 12 s, read 2 s, write 5 s, provider 6 s: room for a provider that takes seconds."""
    sdk = _load_sdk()
    from test_ai_anthropic_api import reply_bytes
    from test_ai_messages_api import (
        TENANT_A,
        TENANT_B,
        _clean,
        _engine,
        _seed,
        integration_settings,
    )

    settings = integration_settings(
        tmp_path, ai_provider_timeout_seconds=6.0, ai_request_deadline_seconds=12.0
    )
    engine = _engine("sqlite", monkeypatch)
    factory = create_ai_session_factory(engine)
    a, b = _seed(factory)
    application = create_app(settings)
    runtime = AiRuntime(
        engine=engine,
        session_factory=factory,
        executor=AiDatabaseExecutor(
            threads=settings.ai_db_threads, queue_max=settings.ai_db_queue_max
        ),
        held_buffer=HeldBuffer(10),
        key_file=settings.ai_anthropic_key_file,
        large_requests=LargeRequestSlots(
            threshold_bytes=settings.ai_standard_large_request_bytes,
            slots=settings.ai_standard_large_request_slots,
            wait_seconds=settings.ai_standard_large_request_wait_seconds,
        ),
    )
    application.state.engine = engine
    application.state.session_factory = factory
    application.state.ai_runtime = runtime
    provider = ScriptedAnthropic(
        default=lambda request: httpx2.Response(200, content=reply_bytes())
    )

    async def send(body: bytes, key: str | None, remaining: float, **kwargs: Any):
        return await send_message(body, key, remaining, transport=httpx2.MockTransport(provider))

    monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", send)
    # 默认 5 秒放不进用例里调短的供应商时限；要 AI_BUSY 的用例再改大。
    monkeypatch.setattr("app.ai_api.anthropic_routes.MIN_PROVIDER_SECONDS", 0.5)
    received: list[HubRequest] = []
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    try:
        server, thread, port = _start(_recording(application, received))
        yield SdkServer(
            sdk=sdk,
            app=application,
            factory=factory,
            runtime=runtime,
            a=a,
            b=b,
            key_a=TENANT_A,
            key_b=TENANT_B,
            base_url=f"http://{LOOPBACK}:{port}/anthropic",
            provider=provider,
            received=received,
        )
    finally:
        if server is not None and thread is not None:
            server.should_exit = True
            thread.join(STOP_SECONDS)
        runtime.executor.shutdown()
        _clean(engine, [a, b])
        engine.dispose()
