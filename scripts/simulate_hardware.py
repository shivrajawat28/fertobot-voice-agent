"""Local MQTT subscriber simulator representing physical Fertobot field relay hardware.

Usage:
    python scripts/simulate_hardware.py
"""

from __future__ import annotations

import json
import os
import signal
import sys
from datetime import datetime

import paho.mqtt.client as mqtt

BROKER_HOST = os.getenv("MQTT_BROKER_HOST", "localhost")
BROKER_PORT = int(os.getenv("MQTT_BROKER_PORT", "1883"))
TOPIC_PATTERN = "fertobot/+/+/pump/control"


def on_connect(client, userdata, flags, reason_code, properties=None):
    print(f"[{datetime.now().isoformat()}] Connected to MQTT broker {BROKER_HOST}:{BROKER_PORT} (rc={reason_code})")
    client.subscribe(TOPIC_PATTERN, qos=1)
    print(f"Subscribed to topic pattern: {TOPIC_PATTERN}")


def on_message(client, userdata, msg):
    raw = msg.payload.decode("utf-8", errors="replace")
    print(f"\n=== HARDWARE RELAY TRIGGERED ===")
    print(f"Topic   : {msg.topic}")
    print(f"Payload : {raw}")
    try:
        data = json.loads(raw)
        cmd = data.get("command")
        zone = data.get("zone")
        duration_sec = data.get("duration_sec", 0)
        if cmd == "ON":
            print(f"[RELAY] -> Pump ON in {zone} for {duration_sec} seconds ({duration_sec // 60} min)")
        elif cmd == "OFF":
            print(f"[RELAY] -> Pump OFF in {zone}")
        else:
            print(f"[RELAY] -> Unknown command: {cmd}")
    except json.JSONDecodeError:
        print("[RELAY] -> Non-JSON payload received")
    print("================================\n")


def main() -> None:
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="fertobot-hardware-simulator",
    )
    username = os.getenv("MQTT_USERNAME")
    password = os.getenv("MQTT_PASSWORD")
    if username:
        client.username_pw_set(username, password)

    client.on_connect = on_connect
    client.on_message = on_message

    def handle_exit(sig, frame):
        print("\nShutting down Fertobot hardware simulator...")
        client.disconnect()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_exit)
    signal.signal(signal.SIGTERM, handle_exit)

    print(f"Connecting Fertobot Hardware Relay Simulator to {BROKER_HOST}:{BROKER_PORT}...")
    client.connect(BROKER_HOST, BROKER_PORT, keepalive=60)
    client.loop_forever()


if __name__ == "__main__":
    main()
