"""The request path remains available while billing dependencies are down.

三个调用接口各跑一遍：现有的 `/v1/messages`、标准接口 `/anthropic/v1/messages`
（设计闸门 #911 v7 §3 INV-1、§7「计费全挂」）与语音转写 `/openai/v1/audio/transcriptions`
（设计闸门 #927 v3 §3 INV-1、§7）。
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from test_ai_anthropic_api import _build_world as _build_standard_world
from test_ai_messages_api import _build_world
from test_ai_openai_api import _build_world as _build_transcription_world

from app.ai_api.outbox import AiUsageOutboxStatus
from app.core.celery_app import RedisNotConfigured

_WORLDS = {
    "messages": _build_world,
    "anthropic": _build_standard_world,
    "openai": _build_transcription_world,
}


def _unavailable(*args, **kwargs) -> None:
    raise RuntimeError("billing dependency unavailable")


@pytest.mark.parametrize("interface", sorted(_WORLDS))
@pytest.mark.parametrize("outage", ["ingest", "billing_worker", "broker"])
def test_ai_request_succeeds_and_leaves_pending_outbox_when_billing_is_down(
    outage: str, interface: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if outage == "ingest":
        monkeypatch.setattr("app.services.usage_ingest.ingest_one", _unavailable)
    elif outage == "billing_worker":
        monkeypatch.setattr("app.services.usage_billing.bill_pending_events", _unavailable)
    else:
        monkeypatch.setattr(
            "app.main.create_celery_app",
            lambda settings: (_ for _ in ()).throw(RedisNotConfigured("broker unavailable")),
        )

    with contextmanager(_WORLDS[interface])("sqlite", tmp_path, monkeypatch) as world:
        response = world.post()

        assert response.status_code == 200
        assert [row.status for row in world.rows()] == [AiUsageOutboxStatus.PENDING]
