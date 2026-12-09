# ESP32-S3-N16R8 pump LED: flashing and live voice test

The FertoBot backend mirrors every pump command to the board over USB serial (115200 baud):

| Backend event | Line sent | Board does | Board replies |
|---|---|---|---|
| Pump ON after "haan" confirmation | `PUMP_ON:<duration_sec>` | LED bright green (0,255,0) and arms a local auto-OFF timer | `ACK:PUMP_ON:<sec>` |
| Pump OFF (voice/text, spray timer finished, load-sensor empty-tank cutoff) | `PUMP_OFF` | LED off | `ACK:PUMP_OFF` |
| Local timer runs out with no OFF from the backend | (none) | LED off | `ACK:PUMP_OFF:FAILSAFE_TIMER` |
| Backend connects | `PING` | nothing | `PONG` |

This is a local bench-testing aid, enabled with `SERIAL_ENABLED=true` (off by default). Serial runs in parallel with MQTT and the HTTP webhook, which remain the production path. If the board is unplugged, busy, or running another sketch, the backend logs a warning and carries on; it never blocks a pump command or a safety cutoff.

## 1. Which USB-C port

Use the port labelled **COM** (sometimes **UART**). On your board it is the WCH CH343 chip, and macOS already shows it as `/dev/cu.usbmodem5CF91183361`. It gives reliable auto-reset for uploads, and it is the port the firmware's `Serial` talks to when "USB CDC On Boot" is Disabled (step 3).

Do not use the port labelled **USB** (the native USB-OTG port) with these settings, because `Serial` will not be routed to it. Use a data cable, not a charge-only one.

## 2. Install the ESP32 core (one time)

1. Install the Arduino IDE 2.x.
2. Open **Arduino IDE → Settings**. In "Additional boards manager URLs" add
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
3. Open **Tools → Board → Boards Manager**, search **esp32**, and install **esp32 by Espressif Systems** (3.x).

No extra libraries are needed. The sketch uses the core's built-in `rgbLedWrite()`.

## 3. Board settings for the N16R8 (Tools menu)

| Setting | Value |
|---|---|
| Board | ESP32S3 Dev Module |
| Port | `/dev/cu.usbmodem5CF91183361` (or whichever `/dev/cu.usbmodem*` / `/dev/cu.usbserial-*` / `/dev/cu.wchusbserial*` appears) |
| USB CDC On Boot | **Disabled** |
| Flash Size | 16MB (128Mb) |
| PSRAM | OPI PSRAM |
| Flash Mode | QIO 80MHz |
| Partition Scheme | 16M Flash (3MB APP/9.9MB FATFS) |
| Upload Mode | UART0 / Hardware CDC |
| Upload Speed | 921600 (drop to 460800 if uploads fail) |
| CPU Frequency | 240MHz (WiFi) |

## 4. Flash

1. **Stop the FertoBot backend first, and close any Serial Monitor.** Only one program can hold the port at a time.
2. Open `firmware/esp32_s3_pump_led/esp32_s3_pump_led.ino` in the Arduino IDE.
3. Click **Upload**. This replaces the load-cell test sketch that is on the board now.
   - If the upload stops at `Connecting...`: hold **BOOT**, tap **RST/EN**, release **BOOT**, then upload again. Press **RST** once it finishes.
4. Optional check: open Serial Monitor at **115200**, line ending **Newline**. Press RST and you should see `READY:FERTOBOT_PUMP_LED`. Type `PUMP_ON:5` and the LED turns green, then turns off by itself after 5 s with `ACK:PUMP_OFF:FAILSAFE_TIMER`. **Close the Serial Monitor afterwards.**

## 5. Check from the backend side (no voice needed)

```bash
.venv/bin/python -m scripts.serial_led_test
```

This sends `PUMP_ON:5`, waits 3 s, then `PUMP_OFF`, and prints each ACK. `on 30`, `off` and `status` also work as arguments.

## 6. Live voice test

1. In `.env`, turn the bench bridge on: `SERIAL_ENABLED=true` (it is `false` by default and must stay off in production). Leave `SERIAL_PORT=` empty to auto-detect; `SERIAL_BAUDRATE=115200`.
2. Start the backend:
   ```bash
   .venv/bin/uvicorn app.main:app --port 8000
   ```
3. Check the bridge: open `http://localhost:8000/api/v1/hardware/serial`. `detected_port` should be your `/dev/cu.*` port.
4. Open `http://localhost:8000`, pick farm-01 / Zone A, and use the mic:
   - Say: *"Zone A ka pesticide pump 1 minute ke liye chalu karo."* The agent asks for confirmation. Say *"Haan."*
     The LED goes **green**, and the backend log shows `USB serial pump command PUMP_ON:60 -> ACK:PUMP_ON:60 on /dev/cu.usbmodem…`.
   - Wait about 60 s. The spray timer sends `PUMP_OFF` and the LED goes **off**.
   - Turn it on again, then say *"Pump band karo"* and then *"Haan."* The LED goes **off**.
5. Load-sensor emergency cutoff: with the pump ON (LED green), run
   ```bash
   curl -s -X POST http://localhost:8000/api/v1/telemetry/load-sensor -H 'Content-Type: application/json' -d '{"farm_id":"farm-01","zone_id":"Zone A","tank_weight_kg":0}'
   ```
   The LED goes **off** immediately and the response has `"pump_forced_off": true`.

The first command after the backend starts takes about 1 s longer. Opening the COM port resets the ESP32, so the backend waits for `PONG` before sending. After that the port stays open.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Log says `did not answer PING (is esp32_s3_pump_led flashed?)` | The board is running another sketch, or "USB CDC On Boot" is Enabled. Reflash with the settings in step 3. After a failed PING the backend skips the board for 15 s, then tries again. |
| `could not open port` / `Resource busy` | The Arduino Serial Monitor or another program has the port open. Close it. |
| ACKs work but the LED never lights | Many N16R8 clone boards (YD-ESP32-S3 / VCC-GND) need the small **RGB** solder jumper next to the LED bridged. Some DevKitC-1 v1.1 boards wire the LED to GPIO 38: change `RGB_LED_PIN` at the top of the sketch. |
| The LED shows red instead of green | Set `#define LED_SWAP_RG 1` and reflash. |
| Wrong port picked | Set `SERIAL_PORT=/dev/cu.usbmodem5CF91183361` in `.env`. |
| Want to turn the bridge off | `SERIAL_ENABLED=false` in `.env`. |
