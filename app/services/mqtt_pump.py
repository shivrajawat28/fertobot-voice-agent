"""Hardware irrigation/fertilizer pump controller.

Production: every command is published over MQTT (optionally TLS) with an HTTP
webhook fallback. Optional, for local bench testing only (SERIAL_ENABLED=true):
the command is also mirrored to a USB-attached ESP32 (`PUMP_ON:<sec>` / `PUMP_OFF`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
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
    transport: str  # "mqtt" | "http_webhook" | "usb_serial" | "failed"
    topic: str
    payload: dict
    detail: str
    serial: SerialSendResult | None = None


# --------------------------------------------------------------------------
# USB Serial Bridge (ESP32-S3 over USB)
# --------------------------------------------------------------------------

# USB vendor ids of the chips found on ESP32-S3 dev boards, best match first.
_SERIAL_PREFERRED_VIDS = (
    0x303A,  # Espressif native USB (USB-Serial/JTAG)
    0x1A86,  # WCH CH340 / CH343 (the "COM" port on most N16R8 boards)
    0x10C4,  # Silicon Labs CP210x
    0x0403,  # FTDI
)
_SERIAL_NAME_PATTERNS = ("usbserial", "usbmodem", "wchusbserial", "slab_usbtouart", "ttyusb", "ttyacm")


@dataclass(slots=True)
class SerialSendResult:
    """Outcome of one newline command written to the USB serial board."""

    ok: bool
    port: str | None
    command: str
    ack: str | None
    detail: str


def build_serial_command(payload: dict) -> str:
    """Map a pump payload to the board's line protocol: `PUMP_ON:<sec>` / `PUMP_OFF`."""
    if payload.get("command") == "ON":
        return f"PUMP_ON:{max(0, int(payload.get('duration_sec') or 0))}"
    return "PUMP_OFF"


def detect_serial_port() -> str | None:
    """Find the most likely ESP32 board port (macOS /dev/cu.*, Linux /dev/tty*)."""
    try:
        from serial.tools import list_ports
    except ImportError:  # pyserial not installed
        return None

    candidates = []
    for p in list_ports.comports():
        name = p.device.lower()
        if "bluetooth" in name or "debug-console" in name:
            continue
        if p.vid in _SERIAL_PREFERRED_VIDS:
            rank = _SERIAL_PREFERRED_VIDS.index(p.vid)
        elif any(pat in name for pat in _SERIAL_NAME_PATTERNS):
            rank = len(_SERIAL_PREFERRED_VIDS)
        else:
            continue
        # On macOS prefer the call-out device (/dev/cu.*) over /dev/tty.*
        candidates.append((rank, 0 if "/cu." in p.device else 1, p.device))
    if not candidates:
        return None
    return sorted(candidates)[0][2]


class _BoardNotResponding(OSError):
    """Port opened but the firmware never answered PING (wrong sketch / still flashing)."""


class SerialPumpBridge:
    """Thread-safe, persistent USB serial link to the ESP32-S3 pump/LED firmware.

    Never raises: every failure (board unplugged, port busy, no ACK) comes back as
    `SerialSendResult(ok=False, ...)` so MQTT/webhook dispatch and safety cutoffs carry on.
    The port is kept open between commands because opening it resets the ESP32 over
    the CH343/CP210x auto-reset lines; after a (re)open we PING until the firmware answers.
    """

    def __init__(
        self,
        port: str | None = None,
        baudrate: int | None = None,
        ack_timeout_sec: float | None = None,
        boot_wait_sec: float | None = None,
        enabled: bool | None = None,
        serial_factory=None,
    ) -> None:
        s = get_settings()
        self.enabled = s.serial_enabled if enabled is None else enabled
        self.configured_port = (s.serial_port if port is None else port).strip()
        self.baudrate = baudrate or s.serial_baudrate
        self.ack_timeout_sec = s.serial_ack_timeout_sec if ack_timeout_sec is None else ack_timeout_sec
        self.boot_wait_sec = s.serial_boot_wait_sec if boot_wait_sec is None else boot_wait_sec
        self._serial_factory = serial_factory
        self._lock = threading.Lock()
        self._ser = None
        self._port: str | None = None
        self.last_state: str | None = None
        # After a failed handshake, skip the board briefly instead of making every
        # pump command wait for another full boot/PING cycle.
        self.retry_cooldown_sec = 15.0
        self._skip_until = 0.0

    @property
    def port(self) -> str | None:
        return self._port

    def _make_serial(self):
        if self._serial_factory is not None:
            return self._serial_factory()
        import serial  # pyserial

        return serial.Serial()

    def _open(self) -> None:
        port = self.configured_port or detect_serial_port()
        if not port:
            raise OSError("no USB serial board found (set SERIAL_PORT or plug in the ESP32-S3)")
        ser = self._make_serial()
        ser.port = port
        ser.baudrate = self.baudrate
        ser.timeout = 0.1
        ser.write_timeout = 1.0
        # Keep EN/IO0 released so we do not hold the chip in reset/bootloader.
        ser.dtr = False
        ser.rts = False
        ser.open()
        self._ser, self._port = ser, port
        try:
            self._handshake()
        except Exception:
            self._close()
            raise
        logger.info("USB serial pump bridge connected on %s @ %d", port, self.baudrate)

    def _handshake(self) -> None:
        """PING until the firmware answers PONG (it may be rebooting after the port opened)."""
        deadline = time.monotonic() + max(0.5, self.boot_wait_sec)
        while time.monotonic() < deadline:
            self._ser.write(b"PING\n")
            self._ser.flush()
            line = self._read_until(lambda l: l.startswith("PONG"), timeout=0.5)
            if line:
                return
        raise _BoardNotResponding(
            f"board on {self._port} did not answer PING (is esp32_s3_pump_led flashed?)"
        )

    def _read_until(self, predicate, timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        buf = b""
        while time.monotonic() < deadline:
            chunk = self._ser.readline()
            if not chunk:
                continue
            buf += chunk
            if not buf.endswith(b"\n"):
                continue
            line = buf.decode("utf-8", errors="replace").strip()
            buf = b""
            if line:
                logger.debug("serial <- %s", line)
                if predicate(line):
                    return line
        return None

    def _close(self) -> None:
        try:
            if self._ser is not None:
                self._ser.close()
        except Exception:  # noqa: BLE001
            pass
        self._ser = None

    def close(self) -> None:
        with self._lock:
            self._close()

    def _write_and_ack(self, command: str) -> str | None:
        self._ser.reset_input_buffer()
        self._ser.write((command + "\n").encode("ascii"))
        self._ser.flush()
        expected = "ACK:" + command.split(":", 1)[0]
        return self._read_until(lambda l: l.startswith(expected) or l.startswith("ERR"), self.ack_timeout_sec)

    def send(self, command: str) -> SerialSendResult:
        """Blocking send of one command; retries once on a fresh connection."""
        if not self.enabled:
            return SerialSendResult(False, None, command, None, "USB serial bridge disabled")
        with self._lock:
            if self._ser is None and time.monotonic() < self._skip_until:
                return SerialSendResult(
                    False, self._port, command, None,
                    "USB serial skipped: board did not respond recently (retrying shortly)",
                )
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    if self._ser is None:
                        self._open()
                    ack = self._write_and_ack(command)
                    if ack and ack.startswith("ACK:"):
                        if command.startswith("PUMP_"):
                            self.last_state = command
                        return SerialSendResult(True, self._port, command, ack, f"{ack} on {self._port}")
                    last_err = OSError(f"no ACK for {command} on {self._port} (got {ack!r})")
                except _BoardNotResponding as exc:
                    self._close()
                    self._skip_until = time.monotonic() + self.retry_cooldown_sec
                    return SerialSendResult(False, self._port, command, None, f"USB serial failed: {exc}")
                except Exception as exc:  # noqa: BLE001 - unplugged, busy, permission, ...
                    last_err = exc
                # Drop the link and retry once (board may have been replugged / re-enumerated).
                self._close()
                if attempt == 0:
                    logger.info("USB serial send of %s failed (%s); reconnecting", command, last_err)
            return SerialSendResult(False, self._port, command, None, f"USB serial failed: {last_err}")

    async def send_async(self, command: str, timeout: float | None = None) -> SerialSendResult:
        """Run `send` in a worker thread, bounded so it never stalls the event loop."""
        if not self.enabled:
            return SerialSendResult(False, None, command, None, "USB serial bridge disabled")
        budget = timeout or (2 * (self.boot_wait_sec + self.ack_timeout_sec) + 2.0)
        try:
            return await asyncio.wait_for(asyncio.to_thread(self.send, command), timeout=budget)
        except Exception as exc:  # noqa: BLE001 - includes TimeoutError
            return SerialSendResult(False, self._port, command, None, f"USB serial timed out/failed: {exc!r}")


serial_pump_bridge = SerialPumpBridge()  # disabled unless SERIAL_ENABLED=true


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

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        serial_bridge: SerialPumpBridge | None = None,
    ) -> None:
        self._settings = get_settings()
        self._http_client = http_client
        # Looked up at call time so tests can swap the module-level bridge.
        self._serial_bridge = serial_bridge if serial_bridge is not None else serial_pump_bridge

    def _mqtt_tls_context(self) -> ssl.SSLContext | None:
        """TLS context for MQTTS brokers (MQTT_TLS_ENABLED=true), else plain TCP."""
        if not self._settings.mqtt_tls_enabled:
            return None
        cafile = self._settings.mqtt_tls_ca_file.strip() or None
        return ssl.create_default_context(cafile=cafile)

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
        """Dispatch a pump command to field hardware.

        Production path: MQTT publish (QoS 1) to `fertobot/{farm_id}/{zone_id}/pump/control`,
        falling back to an HTTP POST to PUMP_WEBHOOK_URL. Used for voice/text ON/OFF,
        spray-timer completion and load-sensor emergency cutoffs alike.

        Only when SERIAL_ENABLED=true (local bench testing) is the command also mirrored
        to a USB-attached ESP32. That mirror runs concurrently, is time-bounded and never
        raises, so it can't block or break the MQTT/webhook path.
        """
        topic = self.build_topic(farm_id, zone_id)
        payload = self.build_payload(
            zone_id, action, duration_minutes, mode=mode, reason=reason
        )
        if not self._serial_bridge.enabled:
            return await self._dispatch_network(topic, farm_id, zone_id, payload)

        serial_cmd = build_serial_command(payload)
        serial_task = asyncio.create_task(self._serial_bridge.send_async(serial_cmd))
        result = await self._dispatch_network(topic, farm_id, zone_id, payload)
        try:
            serial_res = await serial_task
        except Exception as exc:  # noqa: BLE001 - defensive; send_async never raises
            serial_res = SerialSendResult(False, None, serial_cmd, None, repr(exc))
        result.serial = serial_res

        if serial_res.ok:
            logger.info("USB serial pump command %s -> %s", serial_res.command, serial_res.detail)
            if result.success:
                result.detail = f"{result.detail}; USB serial {serial_res.detail}"
            else:
                # Bench setup: the USB board is the only hardware that got it.
                result.success = True
                result.transport = "usb_serial"
                result.detail = f"Dispatched via USB serial ({serial_res.detail}); {result.detail}"
        else:
            logger.warning("USB serial pump mirror failed: %s", serial_res.detail)
        return result

    async def _dispatch_network(
        self, topic: str, farm_id: str, zone_id: str, payload: dict
    ) -> PumpDispatchResult:
        """Publish to MQTT first; on broker failure, fall back to HTTP webhook adapter."""
        payload_str = json.dumps(payload)

        # 1. Primary: Real async MQTT publish
        try:
            async with aiomqtt.Client(
                hostname=self._settings.mqtt_broker_host,
                port=self._settings.mqtt_broker_port,
                username=self._settings.mqtt_username or None,
                password=self._settings.mqtt_password or None,
                identifier=self._settings.mqtt_client_id,
                tls_context=self._mqtt_tls_context(),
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
