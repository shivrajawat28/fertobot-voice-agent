# FertoBot — Hardware Team Integration Handoff Guide

This document explains how to connect the **FertoBot AI Agronomist** backend to physical field hardware (ESP32 / microcontroller relay boards, soil NPK/moisture probes, camera intrusion alerts, and tank load sensors).

---

## 1. `.env` Variables Needed From the Hardware Teammate

All hardware transport settings live in [app/config.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/config.py#L42-L49) and [.env.example](file:///Users/shivrajawat/Documents/fertobot-voiceagent/.env.example#L23-L30).

| `.env` Variable | Default Value | What Your Hardware Teammate Must Provide |
| :--- | :--- | :--- |
| `MQTT_BROKER_HOST` | `localhost` | IP address or hostname of the MQTT broker (e.g., local Mosquitto IP `192.168.1.50` or broker domain). |
| `MQTT_BROKER_PORT` | `1883` | Broker TCP port (typically `1883` for standard MQTT). |
| `MQTT_USERNAME` | *(empty)* | Broker username if authentication is enabled on the broker (leave blank if unauthenticated). |
| `MQTT_PASSWORD` | *(empty)* | Broker password if authentication is enabled (leave blank if unauthenticated). |
| `MQTT_CLIENT_ID` | `fertobot-backend` | Optional unique client ID for the backend publisher (usually keep default). |
| `PUMP_WEBHOOK_URL` | `http://localhost:8000/api/v1/hardware/webhook-sink` | HTTP endpoint on the hardware/ESP32 gateway to receive pump `ON`/`OFF` POST requests if MQTT fails or is unused. |
| `PUMP_WEBHOOK_TIMEOUT_SEC` | `5.0` | Timeout in seconds for the HTTP webhook fallback request. |

### Zero-Code-Changes Compatibility Check
- **Standard MQTT (port `1883`, no auth or username/password) & HTTP Webhook Fallback:** **Yes — zero Python code changes needed.** Pasting the hardware teammate's values into `.env` and restarting `uvicorn` immediately connects live hardware.
- **Important Note on TLS / Port `8883` (`MQTT_TLS_ENABLED`):** `MQTT_TLS_ENABLED` is **not** currently defined in `app/config.py`, and `aiomqtt.Client(...)` in `app/services/mqtt_pump.py` does not pass `tls_context` yet. If the hardware teammate's broker requires TLS/SSL (e.g., HiveMQ Cloud or AWS IoT on port `8883`), a small `tls_context=ssl.create_default_context()` update in `app/services/mqtt_pump.py` will be required first.

---

## 2. Exact File & Line References (For Payload / Topic Customization)

If the hardware firmware expects a different MQTT topic format, JSON field names, or telemetry schema, modify only these exact locations:

1. **Outgoing MQTT Topic (`fertobot/{farm_id}/{zone_id}/pump/control`):**
   - File: [app/services/mqtt_pump.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/services/mqtt_pump.py#L52-L57)
   - Function: `PumpControlService.build_topic(farm_id, zone_id)` (lines 52–57)

2. **Outgoing Pump `ON` / `OFF` JSON Payload:**
   - File: [app/services/mqtt_pump.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/services/mqtt_pump.py#L60-L78)
   - Function: `PumpControlService.build_payload(zone_id, action, duration_minutes, mode, reason)` (lines 60–78)

3. **MQTT Publish + Automatic HTTP Webhook Fallback (`PUMP_WEBHOOK_URL`):**
   - File: [app/services/mqtt_pump.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/services/mqtt_pump.py#L80-L177)
   - Function: `PumpControlService.dispatch_pump_command(...)`
     - MQTT publish (`aiomqtt.Client`, QoS `1`, 3s timeout): lines 97–114
     - HTTP `POST` fallback to `PUMP_WEBHOOK_URL`: lines 122–168
   - Background auto-cutoff timer (sends `"OFF"` with `"reason": "TIMER_COMPLETED"` when spray duration expires): `PumpTimerManager.start_timer(...)` in [app/services/mqtt_pump.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/services/mqtt_pump.py#L216-L286)

4. **Incoming Soil Probe Telemetry Endpoint (`POST /api/v1/telemetry/ingest`):**
   - Schema: `TelemetryIngestRequest` in [app/main.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/main.py#L106-L120)
   - Handler: `ingest_probe_telemetry(...)` in [app/main.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/main.py#L627-L658)

5. **Incoming Tank Load-Sensor Telemetry & Auto-Cutoff Endpoint (`POST /api/v1/telemetry/load-sensor`):**
   - Schema: `LoadSensorTelemetryRequest` in [app/main.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/main.py#L123-L128)
   - Handler (auto-publishes MQTT `"OFF"` with `"reason": "TANK_EMPTY_LOAD_SENSOR"` when `tank_weight_kg <= tank_empty_threshold_kg`): `ingest_load_sensor_telemetry(...)` in [app/main.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/app/main.py#L669-L758)

6. **Local Reference Subscriber Simulator:**
   - File: [scripts/simulate_hardware.py](file:///Users/shivrajawat/Documents/fertobot-voiceagent/scripts/simulate_hardware.py#L17-L46) (subscribes to `fertobot/+/+/pump/control`)

---

## 3. Ready-to-Share Hardware Integration Contract

Copy and send the specification below directly to your hardware teammate:

```markdown
### FertoBot Hardware Integration Spec (ESP32 / IoT Gateway)

#### A. Pump Relay Control (Subscribe via MQTT — QoS 1)
- **Topic Pattern (wildcard):** `fertobot/+/+/pump/control`
  - **Exact Topic Format:** `fertobot/{farm_id}/{zone_id}/pump/control`
  - *Example:* `fertobot/farm-01/Zone B/pump/control` *(Note: zone_id keeps its space if named `Zone B`)*

- **Payload on Pump ON (Timed Pesticide Spray):**
```json
{
  "command": "ON",
  "zone": "Zone B",
  "duration_sec": 300,
  "mode": "pesticide_spray"
}
```

- **Payload on Pump OFF (Manual Stop / Timer End / Tank Empty Cutoff):**
```json
{
  "command": "OFF",
  "zone": "Zone B",
  "duration_sec": 0,
  "mode": "pesticide_spray",
  "reason": "TANK_EMPTY_LOAD_SENSOR"
}
```
*(Possible `reason` values: `"TIMER_COMPLETED"`, `"TANK_EMPTY_LOAD_SENSOR"`, or omitted on manual OFF.)*

- **Optional HTTP Webhook Alternative (if using HTTP instead of MQTT):**
  Expose a `POST` endpoint on your gateway and share its URL for `PUMP_WEBHOOK_URL`. The backend will `POST` this JSON when MQTT is unavailable:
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

---

#### B. Load Sensor Telemetry (Hardware -> Backend HTTP POST)
Send a `POST` request whenever tank weight changes or drops below the empty threshold (`2.0 kg` default). If `tank_weight_kg <= tank_empty_threshold_kg`, the backend immediately cancels the timer and sends a pump `OFF` command.

- **URL:** `POST http://<BACKEND_HOST>:8000/api/v1/telemetry/load-sensor`
- **Headers:** `Content-Type: application/json`
- **Body:**
```json
{
  "farm_id": "farm-01",
  "zone_id": "Zone B",
  "tank_weight_kg": 1.2,
  "tank_empty_threshold_kg": 2.0,
  "language_code": "hi-IN"
}
```

---

#### C. Soil Probe & Animal Intrusion Telemetry (Hardware -> Backend HTTP POST)
Send periodic probe readings (NPK, moisture, pH, temperature, camera animal alert, and tank weight):

- **URL:** `POST http://<BACKEND_HOST>:8000/api/v1/telemetry/ingest`
- **Headers:** `Content-Type: application/json`
- **Body:**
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
```
