"""Manually drive the ESP32-S3 pump LED over USB serial, without the voice agent.

Usage (from the repo root):
    .venv/bin/python -m scripts.serial_led_test            # ON 5 s, then OFF
    .venv/bin/python -m scripts.serial_led_test on 30      # PUMP_ON:30
    .venv/bin/python -m scripts.serial_led_test off        # PUMP_OFF
    .venv/bin/python -m scripts.serial_led_test status     # STATUS
"""

from __future__ import annotations

import sys
import time

from app.services.mqtt_pump import SerialPumpBridge, detect_serial_port


def main(argv: list[str]) -> int:
    bridge = SerialPumpBridge(enabled=True)
    print(f"Port: {bridge.configured_port or detect_serial_port() or 'NOT FOUND'}")
    cmd = (argv[0].lower() if argv else "demo")
    try:
        if cmd == "on":
            secs = int(argv[1]) if len(argv) > 1 else 0
            res = bridge.send(f"PUMP_ON:{secs}")
            print(res)
        elif cmd == "off":
            print(bridge.send("PUMP_OFF"))
        elif cmd == "status":
            print(bridge.send("STATUS"))
        else:
            print(bridge.send("PUMP_ON:5"))
            print("LED should be bright green for ~5 s (firmware fail-safe)...")
            time.sleep(3)
            print(bridge.send("PUMP_OFF"))
            print("LED should now be off.")
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
