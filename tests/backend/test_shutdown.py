"""The api leaves only after its last bytes are delivered (app/core/shutdown.py)."""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import shutdown
from app.core.config import Settings
from app.main import create_app

HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"


def _row(port: int, unsent: int, state: str = "01") -> str:
    return (
        f"   0: 0100007F:{port:04X} 0200007F:C350 {state} {unsent:08X}:00000007"
        " 00:00000000 00000000     0        0 1 1\n"
    )


@pytest.fixture
def table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "tcp"
    path.write_text(HEADER, encoding="ascii")
    monkeypatch.setattr(shutdown, "TCP_TABLE", path)
    monkeypatch.setattr(shutdown, "POLL_SECONDS", 0.01)
    return path


def test_counts_only_what_the_api_port_has_not_delivered(table: Path) -> None:
    table.write_text(
        HEADER + _row(8000, 0, "0A") + _row(8000, 700) + _row(8000, 11, "04") + _row(3306, 5000),
        encoding="ascii",
    )
    assert shutdown.unsent_bytes(8000) == 711


def test_nothing_to_wait_for_without_the_table(table: Path) -> None:
    table.unlink()
    assert shutdown.unsent_bytes(8000) == 0


def test_waits_while_a_peer_keeps_taking_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    # 总时长超过「没有进展」的上限，但一直有进展：要等到送完
    left = iter([5, 4, 3, 2, 1, 0])
    monkeypatch.setattr(shutdown, "unsent_bytes", lambda port: next(left))
    monkeypatch.setattr(shutdown, "POLL_SECONDS", 0.1)
    asyncio.run(shutdown.wait_until_sent(stalled_after_seconds=0.25))
    assert next(left, None) is None


def test_gives_up_on_a_peer_that_takes_nothing(
    table: Path, caplog: pytest.LogCaptureFixture
) -> None:
    table.write_text(HEADER + _row(8000, 700), encoding="ascii")
    with caplog.at_level(logging.WARNING, logger=shutdown.__name__):
        started = time.monotonic()
        asyncio.run(shutdown.wait_until_sent(stalled_after_seconds=0.2))
    assert 0.2 <= time.monotonic() - started < 5
    assert "700 bytes were not delivered" in caplog.text


@pytest.mark.skipif(sys.platform != "linux", reason="needs the kernel's own TCP table")
def test_waits_for_a_closed_connection_the_kernel_is_still_sending() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server, socket.socket() as client:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        client.connect(server.getsockname())
        port = server.getsockname()[1]
        served, _ = server.accept()
        served.setblocking(False)
        sent = served.send(b"x" * 1_000_000)
        served.close()
        assert shutdown.unsent_bytes(port) > 0

        async def read_later() -> int:
            waiting = asyncio.create_task(shutdown.wait_until_sent(port))
            await asyncio.sleep(0.3)
            assert not waiting.done()
            received = 0
            while chunk := await asyncio.to_thread(client.recv, 65_536):
                received += len(chunk)
            await asyncio.wait_for(waiting, 10)
            return received

        assert asyncio.run(read_later()) == sent
        assert shutdown.unsent_bytes(port) == 0


def test_the_api_waits_last(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    steps: list[str] = []

    async def flush(*args: object, **kwargs: object) -> None:
        steps.append("flush")

    async def wait() -> None:
        steps.append("wait")

    monkeypatch.setattr("app.main.final_held_attempt", flush)
    monkeypatch.setattr("app.main.wait_until_sent", wait)
    database = f"sqlite:///{(tmp_path / 'ai.sqlite3').as_posix()}"
    with TestClient(create_app(Settings(_env_file=None, database_url=database))):
        assert steps == []
    assert steps == ["flush", "wait"]
