/*
 * FertoBot — ESP32-S3-N16R8 pump indicator over USB Serial
 * ---------------------------------------------------------
 * The FertoBot backend (app/services/mqtt_pump.py, SerialPumpBridge) writes one
 * newline-terminated command per pump action at 115200 baud:
 *
 *   PUMP_ON            -> LED bright green, no local timer
 *   PUMP_ON:<seconds>  -> LED bright green + local fail-safe auto-OFF after <seconds>
 *   PUMP_OFF           -> LED off
 *   PING               -> PONG            (backend handshake after opening the port)
 *   STATUS             -> ACK:STATUS:ON:<remaining_s> | ACK:STATUS:OFF
 *
 * Replies: ACK:PUMP_ON:<seconds>, ACK:PUMP_OFF, ACK:PUMP_OFF:FAILSAFE_TIMER, ERR:<reason>
 *
 * Onboard addressable RGB LED (WS2812) is on GPIO 48 on most N16R8 boards.
 * No extra library is needed: uses rgbLedWrite() (Arduino-ESP32 core 3.x) or
 * neopixelWrite() (core 2.x).
 *
 * Arduino IDE board settings (Tools menu):
 *   Board: "ESP32S3 Dev Module"         Flash Size: "16MB (128Mb)"
 *   PSRAM: "OPI PSRAM"                  Flash Mode: "QIO 80MHz"
 *   Partition Scheme: "16M Flash (3MB APP/9.9MB FATFS)"
 *   USB CDC On Boot: "Disabled"  (Serial = the COM/UART port, the one FertoBot uses)
 *   Upload Mode: "UART0 / Hardware CDC" Upload Speed: 921600
 */

#include <Arduino.h>

// ---- Hardware config -------------------------------------------------------
#ifndef RGB_LED_PIN
#define RGB_LED_PIN 48          // DevKitC-1 v1.1 uses 38: change here if needed
#endif
#define LED_BRIGHTNESS 255      // 0..255, "bright green" = 255
#define LED_SWAP_RG 0           // set to 1 if your board shows RED for "green"
#define SERIAL_BAUD 115200
#define MAX_PUMP_SECONDS (4UL * 60UL * 60UL)  // backend caps at 240 min
#define CMD_BUF_LEN 64

// ---- State -----------------------------------------------------------------
static bool pumpOn = false;
static bool failSafeArmed = false;
static uint32_t pumpStartedMs = 0;
static uint32_t pumpDurationMs = 0;
static char cmdBuf[CMD_BUF_LEN];
static size_t cmdLen = 0;

static void setLed(uint8_t r, uint8_t g, uint8_t b) {
#if LED_SWAP_RG
  uint8_t t = r; r = g; g = t;
#endif
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  rgbLedWrite(RGB_LED_PIN, r, g, b);
#else
  neopixelWrite(RGB_LED_PIN, r, g, b);
#endif
}

static void pumpOnCmd(uint32_t seconds) {
  if (seconds > MAX_PUMP_SECONDS) seconds = MAX_PUMP_SECONDS;
  pumpOn = true;
  pumpStartedMs = millis();
  pumpDurationMs = seconds * 1000UL;
  failSafeArmed = seconds > 0;
  setLed(0, LED_BRIGHTNESS, 0);
  Serial.printf("ACK:PUMP_ON:%lu\n", (unsigned long)seconds);
}

static void pumpOffCmd(const char *reason) {
  pumpOn = false;
  failSafeArmed = false;
  setLed(0, 0, 0);
  if (reason) {
    Serial.printf("ACK:PUMP_OFF:%s\n", reason);
  } else {
    Serial.println("ACK:PUMP_OFF");
  }
}

static bool parseSeconds(const char *s, uint32_t *out) {
  if (*s == '\0') return false;
  uint32_t v = 0;
  for (; *s; ++s) {
    if (*s < '0' || *s > '9') return false;
    v = v * 10 + (uint32_t)(*s - '0');
    if (v > 1000000UL) return false;
  }
  *out = v;
  return true;
}

static void handleCommand(char *line) {
  // trim spaces and upper-case so "pump_on:30 " also works
  while (*line == ' ' || *line == '\t') ++line;
  size_t n = strlen(line);
  while (n && (line[n - 1] == ' ' || line[n - 1] == '\t')) line[--n] = '\0';
  for (size_t i = 0; i < n; ++i) line[i] = toupper((unsigned char)line[i]);
  if (n == 0) return;

  if (strcmp(line, "PING") == 0) {
    Serial.println("PONG");
  } else if (strcmp(line, "PUMP_OFF") == 0) {
    pumpOffCmd(nullptr);
  } else if (strcmp(line, "PUMP_ON") == 0) {
    pumpOnCmd(0);
  } else if (strncmp(line, "PUMP_ON:", 8) == 0) {
    uint32_t secs;
    if (parseSeconds(line + 8, &secs)) {
      pumpOnCmd(secs);
    } else {
      Serial.println("ERR:BAD_DURATION");
    }
  } else if (strcmp(line, "STATUS") == 0) {
    if (pumpOn && failSafeArmed) {
      uint32_t elapsed = millis() - pumpStartedMs;
      uint32_t remain = elapsed >= pumpDurationMs ? 0 : (pumpDurationMs - elapsed) / 1000UL;
      Serial.printf("ACK:STATUS:ON:%lu\n", (unsigned long)remain);
    } else {
      Serial.println(pumpOn ? "ACK:STATUS:ON" : "ACK:STATUS:OFF");
    }
  } else {
    Serial.print("ERR:UNKNOWN_COMMAND:");
    Serial.println(line);
  }
}

void setup() {
  Serial.begin(SERIAL_BAUD);
  setLed(0, 0, 0);               // pump OFF on every boot / reset
  delay(50);
  Serial.println();
  Serial.println("READY:FERTOBOT_PUMP_LED");
}

void loop() {
  // 1. Read newline-terminated commands without blocking
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      cmdBuf[cmdLen] = '\0';
      handleCommand(cmdBuf);
      cmdLen = 0;
    } else if (cmdLen < CMD_BUF_LEN - 1) {
      cmdBuf[cmdLen++] = c;
    } else {
      cmdLen = 0;                // overflow: drop the line
      Serial.println("ERR:LINE_TOO_LONG");
    }
  }

  // 2. Local hardware fail-safe: auto-OFF even if the backend/USB link dies
  if (pumpOn && failSafeArmed && (millis() - pumpStartedMs) >= pumpDurationMs) {
    pumpOffCmd("FAILSAFE_TIMER");
  }
}
