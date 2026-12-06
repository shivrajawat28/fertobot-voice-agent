"""Hardware irrigation/fertilizer pump controller via MQTT with HTTP webhook fallback."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

import aiomqtt
import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PumpDispatchResult:
    """Outcome of dispatching a physical pump command to IoT hardware."""

    success: bool
    transport: str  # "mqtt" | "http_webhook" | "failed"
    topic: str
    payload: dict
    detail: str


@dataclass(slots=True)
class ActivePumpTimer:
    """Tracks an active background pesticide-spray countdown timer."""

    farm_id: str
    zone_id: str
    farmer_id: str
    mode: str
    duration_sec: int
    started_at: datetime
    expires_at: datetime
    task: asyncio.Task | None = None


class PumpControlService:
    """Publishes pump commands to MQTT broker, falling back to an HTTP webhook adapter."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = get_settings()
        self._http_client = http_client

    @staticmethod
    def build_topic(farm_id: str, zone_id: str) -> str:
        """Build MQTT topic `fertobot/{farm_id}/{zone_id}/pump/control` safely."""
        clean_farm = farm_id.strip().replace("/", "_").replace("+", "_").replace("#", "_")
        clean_zone = zone_id.strip().replace("/", "_").replace("+", "_").replace("#", "_")
        return f"fertobot/{clean_farm}/{clean_zone}/pump/control"

    @staticmethod
    def build_payload(
        zone_id: str,
        action: Literal["ON", "OFF"],
        duration_minutes: int,
        mode: str | None = None,
        reason: str | None = None,
    ) -> dict:
        """Build JSON hardware command payload."""
        duration_sec = max(0, duration_minutes) * 60 if action == "ON" else 0
        payload: dict = {
            "command": action,
            "zone": zone_id,
            "duration_sec": duration_sec,
        }
        if mode:
            payload["mode"] = mode
        if reason:
            payload["reason"] = reason
        return payload

    async def dispatch_pump_command(
        self,
        farm_id: str,
        zone_id: str,
        action: Literal["ON", "OFF"],
        duration_minutes: int,
        mode: str | None = None,
        reason: str | None = None,
    ) -> PumpDispatchResult:
        """Publish to MQTT first; on broker failure, fall back to HTTP webhook adapter."""
        topic = self.build_topic(farm_id, zone_id)
        payload = self.build_payload(
            zone_id, action, duration_minutes, mode=mode, reason=reason
        )
        payload_str = json.dumps(payload)

        # 1. Primary: Real async MQTT publish
        try:
            async with aiomqtt.Client(
                hostname=self._settings.mqtt_broker_host,
                port=self._settings.mqtt_broker_port,
                username=self._settings.mqtt_username or None,
                password=self._settings.mqtt_password or None,
                identifier=self._settings.mqtt_client_id,
                timeout=3.0,
            ) as client:
                await client.publish(topic, payload=payload_str, qos=1)
            logger.info("MQTT pump command published to %s: %s", topic, payload_str)
            return PumpDispatchResult(
                success=True,
                transport="mqtt",
                topic=topic,
                payload=payload,
                detail=f"Published via MQTT to {topic}",
            )
        except Exception as mqtt_exc:  # noqa: BLE001
            logger.warning(
                "MQTT publish failed (%s); falling back to HTTP webhook %s",
                mqtt_exc,
                self._settings.pump_webhook_url,
            )

        # 2. Fallback: HTTP Webhook Adapter
        webhook_body = {
            "topic": topic,
            "farm_id": farm_id,
            "zone_id": zone_id,
            "payload": payload,
        }
        try:
            if self._http_client is not None:
                resp = await self._http_client.post(
                    self._settings.pump_webhook_url,
                    json=webhook_body,
                    timeout=self._settings.pump_webhook_timeout_sec,
                )
            else:
                is_local = any(
                    host in self._settings.pump_webhook_url
                    for host in ("localhost", "127.0.0.1")
                )
                async with httpx.AsyncClient(
                    timeout=self._settings.pump_webhook_timeout_sec,
                    trust_env=not is_local,
                ) as client:
                    resp = await client.post(
                        self._settings.pump_webhook_url, json=webhook_body
                    )

            if resp.status_code < 400:
                logger.info(
                    "HTTP webhook pump fallback succeeded (%s) for %s",
                    resp.status_code,
                    topic,
                )
                return PumpDispatchResult(
                    success=True,
                    transport="http_webhook",
                    topic=topic,
                    payload=payload,
                    detail=f"Dispatched via HTTP webhook ({resp.status_code})",
                )
            return PumpDispatchResult(
                success=False,
                transport="failed",
                topic=topic,
                payload=payload,
                detail=f"HTTP webhook returned status {resp.status_code}",
            )
        except Exception as http_exc:  # noqa: BLE001
            logger.error("Pump HTTP webhook fallback failed: %s", http_exc)
            return PumpDispatchResult(
                success=False,
                transport="failed",
                topic=topic,
                payload=payload,
                detail=f"Both MQTT and HTTP webhook failed: {http_exc}",
            )


class PumpTimerManager:
    """Manages live countdown timers that auto-stop timed pesticide spray pumps."""

    def __init__(self) -> None:
        self._timers: dict[tuple[str, str], ActivePumpTimer] = {}

    @staticmethod
    def _key(farm_id: str, zone_id: str) -> tuple[str, str]:
        return (farm_id.strip(), zone_id.strip().lower())

    def cancel_timer(self, farm_id: str, zone_id: str) -> bool:
        """Cancel an active countdown timer if present."""
        key = self._key(farm_id, zone_id)
        entry = self._timers.pop(key, None)
        if entry and entry.task and not entry.task.done():
            entry.task.cancel()
            return True
        return entry is not None

    def get_active_timer(self, farm_id: str, zone_id: str) -> ActivePumpTimer | None:
        key = self._key(farm_id, zone_id)
        entry = self._timers.get(key)
        if entry is None:
            return None
        if datetime.now(timezone.utc) >= entry.expires_at:
            self._timers.pop(key, None)
            return None
        return entry

    def get_remaining_seconds(self, farm_id: str, zone_id: str) -> int:
        entry = self.get_active_timer(farm_id, zone_id)
        if entry is None:
            return 0
        diff = (entry.expires_at - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(diff))

    def start_timer(
        self,
        farm_id: str,
        zone_id: str,
        farmer_id: str,
        duration_sec: int,
        mode: str = "pesticide_spray",
        pump_service: PumpControlService | None = None,
    ) -> ActivePumpTimer:
        """Start (or replace) a background timer that auto-turns OFF the pump on expiry."""
        self.cancel_timer(farm_id, zone_id)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=max(1, duration_sec))
        svc = pump_service or PumpControlService()
        key = self._key(farm_id, zone_id)

        async def _auto_stop():
            try:
                await asyncio.sleep(max(1, duration_sec))
                dispatch = await svc.dispatch_pump_command(
                    farm_id=farm_id,
                    zone_id=zone_id,
                    action="OFF",
                    duration_minutes=0,
                    mode=mode,
                    reason="TIMER_COMPLETED",
                )
                from app.db import repository as repo
                from app.db.session import AsyncSessionLocal

                async with AsyncSessionLocal() as session:
                    await repo.log_pump_action(
                        session,
                        farm_id=farm_id,
                        zone_id=zone_id,
                        farmer_id=farmer_id,
                        action="OFF",
                        duration_sec=0,
                        transport=dispatch.transport,
                        status="executed" if dispatch.success else "failed",
                        payload=dispatch.payload,
                    )
                logger.info(
                    "Spray timer finished; auto-stopped pump for %s / %s", farm_id, zone_id
                )
            except asyncio.CancelledError:
                logger.info("Spray timer cancelled for %s / %s", farm_id, zone_id)
            except Exception as exc:  # noqa: BLE001
                logger.error("Spray timer auto-stop failed: %s", exc)
            finally:
                self._timers.pop(key, None)

        task: asyncio.Task | None = None
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_auto_stop())
        except RuntimeError:
            task = None

        entry = ActivePumpTimer(
            farm_id=farm_id,
            zone_id=zone_id,
            farmer_id=farmer_id,
            mode=mode,
            duration_sec=duration_sec,
            started_at=now,
            expires_at=expires_at,
            task=task,
        )
        self._timers[key] = entry
        return entry


pump_timer_manager = PumpTimerManager()
