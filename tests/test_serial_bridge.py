"""Tests for the USB serial (ESP32-S3) pump bridge."""

from __future__ import annotations

import time
from unittest.mock import patch

import httpx
import pytest

from app.services.mqtt_pump import (
    PumpControlService,
    SerialPumpBridge,
    SerialSendResult,
    build_serial_command,
)


class FakeBoard:
    """Minimal pyserial.Serial stand-in that speaks the firmware's line protocol."""

    def __init__(self, boot_lines: int = 0, fail_open: bool = False, mute: bool = False):
        self.port = None
        self.baudrate = None
        self.timeout = None
        self.write_timeout = None
        self.dtr = True
        self.rts = True
        self.is_open = False
        self.written: list[str] = []
        self._rx: list[bytes] = []
        self._boot_lines = boot_lines  # PINGs ignored while "booting"
        self._fail_open = fail_open
        self._mute = mute
        self.led_green = False

    def open(self):
        if self._fail_open:
            raise OSError("[Errno 2] could not open port: No such file or directory")
        self.is_open = True

    def close(self):
        self.is_open = False

    def flush(self):
        pass

    def reset_input_buffer(self):
        self._rx.clear()

    def write(self, data: bytes):
        if not self.is_open:
            raise OSError("port closed")
        line = data.decode().strip()
        self.written.append(line)
        if self._mute:
            return len(data)
        if line == "PING":
            if self._boot_lines > 0:
                self._boot_lines -= 1
            else:
                self._rx.append(b"PONG\n")
        elif line.startswith("PUMP_ON"):
            self.led_green = True
            secs = line.split(":", 1)[1] if ":" in line else "0"
            self._rx.append(f"ACK:PUMP_ON:{secs}\n".encode())
        elif line == "PUMP_OFF":
            self.led_green = False
            self._rx.append(b"ACK:PUMP_OFF\n")
        return len(data)

    def readline(self):
        if self._rx:
            return self._rx.pop(0)
        time.sleep(0.005)
        return b""


def _bridge(board: FakeBoard, **kw) -> SerialPumpBridge:
    kw.setdefault("ack_timeout_sec", 0.2)
    kw.setdefault("boot_wait_sec", 0.6)
    return SerialPumpBridge(port="/dev/cu.fake", enabled=True, serial_factory=lambda: board, **kw)


def test_build_serial_command():
    assert build_serial_command({"command": "ON", "duration_sec": 600}) == "PUMP_ON:600"
    assert build_serial_command({"command": "OFF", "duration_sec": 0}) == "PUMP_OFF"


def test_bridge_handshake_on_and_off_with_ack():
    board = FakeBoard(boot_lines=2)  # board reboots when the port opens
    bridge = _bridge(board, boot_wait_sec=2.0)
    on = bridge.send("PUMP_ON:30")
    assert on.ok and on.ack == "ACK:PUMP_ON:30" and on.port == "/dev/cu.fake"
    assert board.led_green and board.dtr is False and board.rts is False
    off = bridge.send("PUMP_OFF")
    assert off.ok and off.ack == "ACK:PUMP_OFF"
    assert not board.led_green
    # Port stays open between commands (only one handshake)
    assert [w for w in board.written if w != "PING"] == ["PUMP_ON:30", "PUMP_OFF"]


def test_bridge_unplugged_never_raises():
    bridge = _bridge(FakeBoard(fail_open=True))
    res = bridge.send("PUMP_OFF")
    assert res.ok is False and "could not open port" in res.detail


def test_bridge_no_port_detected_never_raises():
    with patch("app.services.mqtt_pump.detect_serial_port", return_value=None):
        bridge = SerialPumpBridge(port="", enabled=True)
        res = bridge.send("PUMP_ON:60")
    assert res.ok is False and "no USB serial board found" in res.detail


def test_bridge_wrong_firmware_times_out_cleanly():
    bridge = _bridge(FakeBoard(mute=True), boot_wait_sec=0.3)
    res = bridge.send("PUMP_ON:60")
    assert res.ok is False and "did not answer PING" in res.detail


def test_bridge_disabled_is_noop():
    board = FakeBoard()
    bridge = SerialPumpBridge(port="/dev/cu.fake", enabled=False, serial_factory=lambda: board)
    assert bridge.send("PUMP_ON:5").ok is False
    assert board.written == []


@pytest.mark.asyncio
async def test_dispatch_mirrors_on_and_off_to_serial_alongside_webhook():
    board = FakeBoard()
    bridge = _bridge(board)
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    svc = PumpControlService(http_client=http_client, serial_bridge=bridge)
    with patch("app.services.mqtt_pump.aiomqtt.Client", side_effect=OSError("Broker unreachable")):
        on = await svc.dispatch_pump_command("farm-01", "Zone A", "ON", 2)
        assert on.success and on.transport == "http_webhook"
        assert on.serial.ok and on.serial.command == "PUMP_ON:120"
        assert board.led_green
        off = await svc.dispatch_pump_command(
            "farm-01", "Zone A", "OFF", 0, reason="TANK_EMPTY_LOAD_SENSOR"
        )
        assert off.success and off.serial.ack == "ACK:PUMP_OFF"
        assert not board.led_green
    await http_client.aclose()


@pytest.mark.asyncio
async def test_serial_failure_does_not_break_network_dispatch():
    bridge = _bridge(FakeBoard(fail_open=True))
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    svc = PumpControlService(http_client=http_client, serial_bridge=bridge)
    with patch("app.services.mqtt_pump.aiomqtt.Client", side_effect=OSError("Broker unreachable")):
        res = await svc.dispatch_pump_command("farm-01", "Zone A", "OFF", 0)
    assert res.success is True and res.transport == "http_webhook"
    assert res.serial is not None and res.serial.ok is False
    await http_client.aclose()


@pytest.mark.asyncio
async def test_serial_only_success_when_network_down():
    board = FakeBoard()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    svc = PumpControlService(http_client=http_client, serial_bridge=_bridge(board))
    with patch("app.services.mqtt_pump.aiomqtt.Client", side_effect=OSError("Broker unreachable")):
        res = await svc.dispatch_pump_command("farm-01", "Zone A", "ON", 1)
    assert res.success is True and res.transport == "usb_serial"
    assert board.led_green
    await http_client.aclose()


@pytest.mark.asyncio
async def test_hung_serial_is_bounded_and_does_not_block():
    class HangingBridge:
        enabled = True

        async def send_async(self, command, timeout=None):
            return SerialSendResult(False, None, command, None, "USB serial timed out/failed: TimeoutError()")

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    svc = PumpControlService(http_client=http_client, serial_bridge=HangingBridge())
    with patch("app.services.mqtt_pump.aiomqtt.Client", side_effect=OSError("Broker unreachable")):
        res = await svc.dispatch_pump_command("farm-01", "Zone A", "OFF", 0)
    assert res.success and res.transport == "http_webhook"
    await http_client.aclose()


@pytest.mark.asyncio
async def test_send_async_timeout_returns_result():
    board = FakeBoard()
    bridge = _bridge(board)

    def slow_send(cmd):
        time.sleep(0.5)
        return SerialSendResult(True, "x", cmd, "ACK", "late")

    bridge.send = slow_send  # type: ignore[method-assign]
    res = await bridge.send_async("PUMP_OFF", timeout=0.05)
    assert res.ok is False and "timed out" in res.detail


def test_unresponsive_board_is_skipped_during_cooldown():
    board = FakeBoard(mute=True)
    bridge = _bridge(board, boot_wait_sec=0.2)
    assert "did not answer PING" in bridge.send("PUMP_ON:60").detail
    pings = board.written.count("PING")
    t0 = time.monotonic()
    second = bridge.send("PUMP_OFF")
    assert time.monotonic() - t0 < 0.05
    assert second.ok is False and "skipped" in second.detail
    assert board.written.count("PING") == pings
