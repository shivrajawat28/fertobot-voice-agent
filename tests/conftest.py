"""Shared pytest fixtures."""

from __future__ import annotations

import pytest

from app.services import mqtt_pump


@pytest.fixture(autouse=True)
def _isolate_usb_serial_board(monkeypatch):
    """Keep the test suite from toggling a real ESP32 that happens to be plugged in.

    Tests that exercise the serial bridge build their own SerialPumpBridge with a fake port.
    Set FERTOBOT_TEST_REAL_SERIAL=1 to let tests talk to the attached board.
    """
    import os

    if os.environ.get("FERTOBOT_TEST_REAL_SERIAL") == "1":
        yield
        return
    monkeypatch.setattr(mqtt_pump, "serial_pump_bridge", mqtt_pump.SerialPumpBridge(enabled=False))
    yield
