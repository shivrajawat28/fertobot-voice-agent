"""Production hardware contract: MQTT/webhook dispatch, TLS, serial off by default,
and the exact telemetry payloads documented in HARDWARE_INTEGRATION_HANDOFF.md."""

from __future__ import annotations

import json
import re
import ssl
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import Settings
from app.services import mqtt_pump
from app.services.mqtt_pump import PumpControlService, SerialPumpBridge
from tests.test_fertobot import db_session  # noqa: F401  (shared in-memory DB fixture)

HANDOFF = Path(__file__).resolve().parent.parent / "HARDWARE_INTEGRATION_HANDOFF.md"


def test_serial_bridge_is_off_by_default_in_code():
    assert Settings.model_fields["serial_enabled"].default is False
    assert Settings.model_fields["mqtt_tls_enabled"].default is False


def test_env_example_ships_with_serial_off_and_tls_key():
    env = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
    assert re.search(r"^SERIAL_ENABLED=false$", env, re.M)
    for key in ("MQTT_BROKER_HOST", "MQTT_BROKER_PORT", "MQTT_USERNAME", "MQTT_PASSWORD",
                "MQTT_TLS_ENABLED", "PUMP_WEBHOOK_URL"):
        assert re.search(rf"^{key}=", env, re.M), key


@pytest.mark.asyncio
async def test_disabled_serial_is_never_touched():
    bridge = SerialPumpBridge(enabled=False)
    bridge.send_async = AsyncMock()  # type: ignore[method-assign]
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    svc = PumpControlService(http_client=http_client, serial_bridge=bridge)
    with patch("app.services.mqtt_pump.aiomqtt.Client", side_effect=OSError("down")):
        res = await svc.dispatch_pump_command("farm-01", "Zone A", "OFF", 0, reason="TIMER_COMPLETED")
    bridge.send_async.assert_not_called()
    assert res.success and res.transport == "http_webhook" and res.serial is None
    await http_client.aclose()


@pytest.mark.asyncio
async def test_mqtt_is_primary_with_exact_topic_and_payload():
    published = {}

    class FakeClient:
        def __init__(self, **kwargs):
            published["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def publish(self, topic, payload, qos):
            published.update(topic=topic, payload=json.loads(payload), qos=qos)

    svc = PumpControlService(serial_bridge=SerialPumpBridge(enabled=False))
    with patch("app.services.mqtt_pump.aiomqtt.Client", FakeClient):
        res = await svc.dispatch_pump_command("farm-01", "Zone B", "ON", 5, mode="pesticide_spray")
    assert res.transport == "mqtt" and res.success
    assert published["topic"] == "fertobot/farm-01/Zone B/pump/control"
    assert published["qos"] == 1
    assert published["payload"] == {
        "command": "ON", "zone": "Zone B", "duration_sec": 300, "mode": "pesticide_spray"
    }
    assert published["kwargs"]["tls_context"] is None


@pytest.mark.asyncio
async def test_mqtt_tls_context_when_enabled(monkeypatch):
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def publish(self, *a, **k):
            pass

    svc = PumpControlService(serial_bridge=SerialPumpBridge(enabled=False))
    monkeypatch.setattr(svc._settings, "mqtt_tls_enabled", True)
    with patch("app.services.mqtt_pump.aiomqtt.Client", FakeClient):
        await svc.dispatch_pump_command("farm-01", "Zone A", "OFF", 0)
    assert isinstance(seen["tls_context"], ssl.SSLContext)


def _doc_json_after(marker: str) -> dict:
    """Pull the first ```json block after `marker` from the handoff doc."""
    text = HANDOFF.read_text()
    idx = text.index(marker)
    m = re.search(r"```json\n(.*?)\n```", text[idx:], re.S)
    return json.loads(m.group(1))


@pytest.mark.asyncio
async def test_documented_telemetry_payloads_are_accepted(db_session):
    from app.db.session import get_db
    from app.main import app, get_pump_service, get_sarvam_service
    from app.services.mqtt_pump import PumpDispatchResult, pump_timer_manager
    from app.services.sarvam_voice import SarvamVoiceService, TTSResult

    ingest_body = _doc_json_after("<!-- schema:telemetry-ingest -->")
    load_body = _doc_json_after("<!-- schema:load-sensor -->")

    mock_pump = MagicMock(spec=PumpControlService)
    mock_pump.dispatch_pump_command = AsyncMock(
        return_value=PumpDispatchResult(
            True, "mqtt", "fertobot/farm-01/Zone B/pump/control",
            {"command": "OFF", "zone": "Zone B", "duration_sec": 0,
             "mode": "pesticide_spray", "reason": "TANK_EMPTY_LOAD_SENSOR"},
            "ok",
        )
    )
    mock_sarvam = MagicMock(spec=SarvamVoiceService)
    mock_sarvam.text_to_speech = AsyncMock(return_value=TTSResult("", "hi-IN", "wav", "x"))

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_pump_service] = lambda: mock_pump
    app.dependency_overrides[get_sarvam_service] = lambda: mock_sarvam
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.post("/api/v1/telemetry/ingest", json=ingest_body)
            assert r1.status_code == 200, r1.text
            assert r1.json()["status"] == "ingested"

            r2 = await client.post("/api/v1/telemetry/load-sensor", json=load_body)
            assert r2.status_code == 200, r2.text
            data = r2.json()
            assert data["status"] == "emergency_cutoff" and data["pump_forced_off"] is True
            assert data["mqtt_payload"]["reason"] == "TANK_EMPTY_LOAD_SENSOR"
            mock_pump.dispatch_pump_command.assert_awaited_once()

            bad = dict(ingest_body, zone_id="")
            assert (await client.post("/api/v1/telemetry/ingest", json=bad)).status_code == 422
    finally:
        pump_timer_manager.cancel_timer("farm-01", "Zone B")
        app.dependency_overrides.clear()
