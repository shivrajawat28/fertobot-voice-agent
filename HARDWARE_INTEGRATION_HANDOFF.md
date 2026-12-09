# FertoBot — Hardware Team Integration Handoff Guide

This guide is for connecting the **FertoBot AI Agronomist** backend to field hardware: ESP32 or other microcontroller relay boards, soil NPK/moisture probes, camera intrusion alerts and tank load sensors.

**Production architecture:**

```
                    ┌──────────── MQTT (QoS 1, optional TLS) ────────────┐
 Voice / text  ──►  │ fertobot/{farm_id}/{zone_id}/pump/control          │ ──► Field relay / ESP32 gateway
 Spray timer   ──►  │   fallback if broker unreachable:                  │
 Load cutoff   ──►  │ HTTP POST → PUMP_WEBHOOK_URL                       │
                    └────────────────────────────────────────────────────┘
 Field probes  ──►  POST /api/v1/telemetry/ingest        (NPK, moisture, pH, temp, intrusion, tank)
 Load cell     ──►  POST /api/v1/telemetry/load-sensor   (tank weight → automatic pump OFF when empty)
```

The backend sends every pump command (voice/text ON or OFF, spray-timer completion and load-sensor emergency cutoff) through `PumpControlService.dispatch_pump_command` in `app/services/mqtt_pump.py`. MQTT is always tried first. If the broker can't be reached within 3 s, the same command is POSTed to `PUMP_WEBHOOK_URL`.

---

## 1. `.env` settings for production

All of these live in `app/config.py` (class `Settings`) and `.env.example`.

| `.env` variable | Default | What to set for the field deployment |
| :--- | :--- | :--- |
| `MQTT_BROKER_HOST` | `localhost` | Broker IP or hostname, such as a farm Mosquitto at `192.168.1.50` or `xxxx.s1.eu.hivemq.cloud`. |
| `MQTT_BROKER_PORT` | `1883` | `1883` for plain MQTT, `8883` for MQTT over TLS. |
| `MQTT_USERNAME` | *(empty)* | Broker username. Leave blank if the broker has no auth. |
| `MQTT_PASSWORD` | *(empty)* | Broker password. Leave blank if the broker has no auth. |
| `MQTT_CLIENT_ID` | `fertobot-backend` | Backend publisher client ID. It must be unique on the broker. |
| `MQTT_TLS_ENABLED` | `false` | `true` for TLS brokers such as HiveMQ Cloud, AWS IoT or EMQX Cloud. Uses the system trust store. |
| `MQTT_TLS_CA_FILE` | *(empty)* | Optional path to a custom CA bundle (PEM), for self-signed or private brokers. |
| `PUMP_WEBHOOK_URL` | `http://localhost:8000/api/v1/hardware/webhook-sink` | HTTP endpoint on your gateway that receives pump commands when MQTT is down. The default is a local sink that only logs. |
| `PUMP_WEBHOOK_TIMEOUT_SEC` | `5.0` | Timeout for the webhook POST. |
| `SERIAL_ENABLED` | `false` | **Keep `false` in production.** Local bench testing only (see section 5). |

No code changes are needed. Paste the values into `.env` and restart `uvicorn`.

---

## 2. Pump control: what your hardware receives

### A. MQTT (primary): subscribe with QoS 1

- **Topic:** `fertobot/{farm_id}/{zone_id}/pump/control`
  - Wildcard subscription: `fertobot/+/+/pump/control`
  - Example: `fertobot/farm-01/Zone B/pump/control`. `zone_id` keeps its spaces. The characters `/`, `+` and `#` are replaced with `_`.
- **Payload:** UTF-8 JSON.

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `command` | `"ON"` \| `"OFF"` | Relay state to apply. |
| `zone` | string | Zone ID (same as in the topic). |
| `duration_sec` | int | Run time for `ON` (60–14400 s; the backend caps at 240 min). Always `0` for `OFF`. |
| `mode` | string, optional | Currently `"pesticide_spray"`. |
| `reason` | string, optional | Only on `OFF`. `"TIMER_COMPLETED"` means the spray timer ran out. `"TANK_EMPTY_LOAD_SENSOR"` means an emergency cutoff. Missing means a manual OFF by voice or text. |

**Pump ON (timed pesticide spray, after the farmer has confirmed):**
```json
{
  "command": "ON",
  "zone": "Zone B",
  "duration_sec": 300,
  "mode": "pesticide_spray"
}
```

**Pump OFF: spray timer finished:**
```json
{
  "command": "OFF",
  "zone": "Zone B",
  "duration_sec": 0,
  "mode": "pesticide_spray",
  "reason": "TIMER_COMPLETED"
}
```

**Pump OFF: load-sensor emergency cutoff:**
```json
{
  "command": "OFF",
  "zone": "Zone B",
  "duration_sec": 0,
  "mode": "pesticide_spray",
  "reason": "TANK_EMPTY_LOAD_SENSOR"
}
```

**Firmware requirements:**
1. Treat `OFF` as highest priority and apply it right away, whatever the current state.
2. On `ON`, also start a **local** timer of `duration_sec` and switch the relay off when it ends, even if the backend's `TIMER_COMPLETED` OFF never arrives (for example because the network is down).
3. Messages are QoS 1, so a command can arrive twice. Applying the same command again must be harmless.

### B. HTTP webhook (fallback)

If the broker is unreachable, the backend sends `POST PUMP_WEBHOOK_URL` with `Content-Type: application/json`:
```json
{
  "topic": "fertobot/farm-01/Zone B/pump/control",
  "farm_id": "farm-01",
  "zone_id": "Zone B",
  "payload": {
    "command": "ON",
    "zone": "Zone B",
    "duration_sec": 300,
    "mode": "pesticide_spray"
  }
}
```
`payload` is exactly the MQTT payload. Reply with any `2xx` to acknowledge. A status of `4xx` or `5xx`, or a timeout, is logged as a failed actuation in the pump audit log.

---

## 3. Telemetry: what your hardware sends to the backend

Base URL: `http://<BACKEND_HOST>:8000`. All requests use `Content-Type: application/json`. A `422` response means the body failed validation, and the response lists the bad fields. A `404` means the `farm_id`, or for the load sensor the `zone_id`, is unknown.

### A. Soil probe and animal intrusion: `POST /api/v1/telemetry/ingest`

Send periodically, for example every 5–15 minutes per zone, and immediately when the camera detects an animal.

<!-- schema:telemetry-ingest -->
```json
{
  "farm_id": "farm-01",
  "zone_id": "Zone B",
  "radius_meters": 30.0,
  "soil_type": "Alluvial",
  "nitrogen": 205.0,
  "phosphorus": 18.0,
  "potassium": 155.0,
  "moisture_pct": 24.5,
  "ph": 7.2,
  "temperature_c": 26.8,
  "animal_intrusion_detected": false,
  "animal_type": null,
  "tank_weight_kg": 18.5,
  "tank_empty_threshold_kg": 2.0
}
```

| Field | Type | Required | Notes |
| :--- | :--- | :--- | :--- |
| `farm_id` | string (1–64) | yes | Must be an existing farm. |
| `zone_id` | string (1–64) | yes | Creates the zone on its first reading. |
| `radius_meters` | float | no (25.0) | Probe coverage radius. |
| `soil_type` | string | yes | E.g. `Alluvial`, `Black`, `Red`, `Laterite`, `Sandy`, `Clay`. |
| `nitrogen`, `phosphorus`, `potassium` | float | yes | Units: kg/ha. |
| `moisture_pct` | float | yes | Volumetric soil moisture, %. |
| `ph` | float | yes | Soil pH. |
| `temperature_c` | float | yes | Soil temperature, °C. |
| `animal_intrusion_detected` | bool | no (false) | `true` raises an intrusion alert with the time of this reading. |
| `animal_type` | string \| null | no | E.g. `"Nilgai"`, `"Wild Boar"`. |
| `tank_weight_kg` | float | no (18.5) | Current pesticide tank weight. |
| `tank_empty_threshold_kg` | float | no (2.0) | Weight at or below which the tank counts as empty. |

Response: `{"status": "ingested", "reading_id": 42, "zone_id": "Zone B"}`

### B. Tank load sensor and auto-cutoff: `POST /api/v1/telemetry/load-sensor`

Send whenever the tank weight changes noticeably, and at least every few seconds while the pump is running. If `tank_weight_kg <= tank_empty_threshold_kg`, the backend cancels the spray timer, publishes pump `OFF` with `"reason": "TANK_EMPTY_LOAD_SENSOR"`, and returns a spoken alert.

<!-- schema:load-sensor -->
```json
{
  "farm_id": "farm-01",
  "zone_id": "Zone B",
  "tank_weight_kg": 1.2,
  "tank_empty_threshold_kg": 2.0,
  "language_code": "hi-IN"
}
```

| Field | Type | Required | Notes |
| :--- | :--- | :--- | :--- |
| `farm_id` | string (1–64) | yes | Must be an existing farm. |
| `zone_id` | string (1–64) | yes | The zone must already have at least one `/telemetry/ingest` reading. |
| `tank_weight_kg` | float, 0–5000 | yes | Current load-cell weight. |
| `tank_empty_threshold_kg` | float, 0–500 | no | If missing, the zone's last threshold is used (default 2.0). |
| `language_code` | string | no (`hi-IN`) | Alert language: `hi-IN`, `mr-IN`, `pa-IN` or `en-IN`. |

Response when the tank is OK: `{"status": "ok", "tank_empty": false, "pump_forced_off": false, ...}`

Response on cutoff:
```json
{
  "status": "emergency_cutoff",
  "farm_id": "farm-01",
  "zone_id": "Zone B",
  "tank_weight_kg": 1.2,
  "tank_empty_threshold_kg": 2.0,
  "tank_empty": true,
  "pump_forced_off": true,
  "mqtt_payload": {"command": "OFF", "zone": "Zone B", "duration_sec": 0, "mode": "pesticide_spray", "reason": "TANK_EMPTY_LOAD_SENSOR"},
  "alert_text": "चेतावनी: लोड सेंसर के अनुसार कीटनाशक टैंक खाली हो गया है, ...",
  "audio_base64": "<WAV base64 or null>",
  "audio_format": "wav",
  "language_code": "hi-IN"
}
```

**Recommended:** also cut the relay locally on the field board when its own load cell reads empty. Don't rely only on the round trip to the backend.

---

## 4. Where to change things in the code

| What | Where |
| :--- | :--- |
| MQTT topic format | `PumpControlService.build_topic` in `app/services/mqtt_pump.py` |
| Pump JSON payload | `PumpControlService.build_payload` in `app/services/mqtt_pump.py` |
| MQTT publish, TLS and webhook fallback | `PumpControlService._dispatch_network` / `_mqtt_tls_context` in `app/services/mqtt_pump.py` |
| Spray auto-OFF timer (`TIMER_COMPLETED`) | `PumpTimerManager.start_timer` in `app/services/mqtt_pump.py` |
| Probe telemetry schema and handler | `TelemetryIngestRequest` / `ingest_probe_telemetry` in `app/main.py` |
| Load-sensor schema and cutoff | `LoadSensorTelemetryRequest` / `ingest_load_sensor_telemetry` in `app/main.py` |
| Local MQTT subscriber for testing | `scripts/simulate_hardware.py` (subscribes to `fertobot/+/+/pump/control`) |

The tests in `tests/test_production_hardware.py` read the JSON examples in section 3 of this file and post them to the API. If you change a schema, update this document too, or those tests will fail.

---

## 5. Optional: USB serial bench testing (not for production)

For desk testing with an ESP32-S3 plugged into the developer's laptop, set `SERIAL_ENABLED=true`. Each pump command is then **also** written over USB as `PUMP_ON:<duration_sec>` or `PUMP_OFF` at 115200 baud. The flow is otherwise unchanged and MQTT/webhook still run first. A missing or unresponsive board never blocks or fails a pump command. The firmware and flashing steps are in `firmware/esp32_s3_pump_led/README.md`, and you can check the bridge at `GET /api/v1/hardware/serial`.

Leave `SERIAL_ENABLED=false` on servers. With it off, the serial adapter is never invoked.
