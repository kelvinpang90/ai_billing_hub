"""Audio usage payloads through the real ingest endpoint.

设计闸门 #927 v3 §2.5, §7「载荷能过摄取」.

Every quantity the AI module can produce — from the response's seconds or the measured
fallback — is built into a payload by `audio_usage_payload` and sent, signed, to
`POST /api/v1/integration/usage-events` on SQLite. The stored quantity must be the same number
digit for digit. Two controls (no `unit`, an extra token field) must be rejected, which shows
the endpoint really checks what the payload leaves out.

The route that calls these functions is a later task; nothing here calls OpenAI.
"""

from __future__ import annotations

import base64
import datetime as dt
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from test_usage_ingest_api import (
    NOW,
    Clock,
    FakeRedis,
    assert_accepted,
    assert_error,
    events,
    make_credential,
    post,
    seed_meter_types,
)

from app.ai_api.client_rules import audio_quantity, audio_usage_payload, normalize_quantity
from app.api import integration_usage
from app.core.config import Settings
from app.core.database import create_session_factory
from app.core.nonce import NonceStore
from app.main import create_app
from app.models.ai_catalog import PayloadShape, QuantityKind
from app.models.base import Base

OCCURRED = dt.datetime(2026, 10, 5, 7, 59, 30, 250000, tzinfo=dt.UTC)
EVENT_ID = "01J00000000000000000000000"


@pytest.fixture
def ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, FastAPI]]:
    """The ingest app on SQLite, as test_usage_ingest_api builds it."""
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(bytes(32)).decode()}\n", encoding="utf-8")
    application = create_app(Settings(database_url="", master_key_file=str(master), redis_url=""))
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    application.state.engine = engine
    application.state.session_factory = create_session_factory(engine)
    application.state.nonce_store = NonceStore(FakeRedis())
    monkeypatch.setattr(integration_usage, "utc_now", Clock(NOW))
    seed_meter_types(application.state.session_factory)
    try:
        yield TestClient(application, raise_server_exceptions=False), application
    finally:
        engine.dispose()


def _payload(credential, quantity: str) -> dict:
    return audio_usage_payload(
        tenant_id=credential.tenant_public_id,
        project_id=credential.project_public_id,
        feature="industry_demo.transcribe",
        request_id=EVENT_ID,
        model="gpt-transcribe",
        quantity=quantity,
        occurred_at=OCCURRED,
        event_id=EVENT_ID,
        conversation_id="conv-42",
    )


# (应答的秒数, Hub 量的秒数)：§7「数量的写法」里合格的值，以及改用 Hub 量的整秒数的几种。
QUANTITY_SOURCES = [
    pytest.param(Decimal("15"), Decimal("14.65"), id="integer"),
    pytest.param(Decimal("295"), Decimal("294.24"), id="real-call"),
    pytest.param(Decimal("1e1"), Decimal("10"), id="exponent"),
    pytest.param(Decimal("14.649999999999999"), Decimal("14.65"), id="binary-noise"),
    pytest.param(Decimal("1.123456781"), Decimal("1"), id="nine-places"),
    pytest.param(Decimal("1.12345678"), Decimal("1"), id="eight-places"),
    pytest.param(Decimal("0.000000001"), Decimal("0.5"), id="tiny"),
    pytest.param(Decimal("86400"), Decimal("86400"), id="maximum"),
    pytest.param(None, Decimal("13.80"), id="fallback-missing"),
    pytest.param(Decimal("0"), Decimal("0.000001"), id="fallback-zero"),
    pytest.param(Decimal("86401"), Decimal("299.999"), id="fallback-over-maximum"),
    pytest.param(Decimal("NaN"), Decimal("7.3"), id="fallback-nan"),
]


@pytest.mark.parametrize(("response", "measured"), QUANTITY_SOURCES)
def test_each_generated_quantity_is_accepted_and_stored_digit_for_digit(
    ingest, response: Decimal | None, measured: Decimal
) -> None:
    client, application = ingest
    credential = make_credential(application, 1)
    quantity, _warning = audio_quantity(response, measured)

    assert_accepted(post(client, credential, _payload(credential, quantity)), EVENT_ID)

    [row] = events(application.state.session_factory)
    assert row.payload_shape is PayloadShape.QUANTITY
    assert (row.provider_code_raw, row.model_code_raw) == ("openai", "gpt-transcribe")
    assert (row.unit, row.quantity_kind) == ("SECOND", QuantityKind.DECIMAL)
    assert row.quantity == Decimal(quantity)
    assert normalize_quantity(row.quantity) == quantity
    assert (row.input_tokens, row.output_tokens) == (None, None)
    assert (row.cache_creation_input_tokens, row.cache_read_input_tokens) == (None, None)
    assert row.conversation_id == "conv-42"
    assert row.feature == "industry_demo.transcribe"


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda payload: payload.pop("unit"), id="without-unit"),
        pytest.param(lambda payload: payload.update(input_tokens=0), id="with-a-token-field"),
    ],
)
def test_the_controls_are_rejected(ingest, change) -> None:
    client, application = ingest
    credential = make_credential(application, 1)
    payload = _payload(credential, "15")
    change(payload)

    assert_error(post(client, credential, payload), 422, "VALIDATION_ERROR", False)
    assert events(application.state.session_factory) == []
