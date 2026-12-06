# FertoBot — AI Agronomist

**FertoBot** is an intelligent IoT soil-monitoring, smart-fertigation, and multilingual Indian voice-and-text agronomist platform built to help farmers manage their fields effortlessly in their native language.

## Overview

- **Multi-Zone IoT Soil Monitoring:** Continuously tracks zone-level soil Nitrogen (N), Phosphorus (P), Potassium (K), moisture percentage, pH, temperature, soil type, and camera-based animal intrusion alerts across farm zones.
- **Multilingual Indian Voice & Text Agronomist:** Enables farmers to speak or type naturally in Hindi, Hinglish, Marathi, Punjabi, and Indian English to inspect field health, receive grounded crop and fertilizer recommendations, and listen to spoken responses in their detected language.
- **Weather-Aware Irrigation Advisory:** Combines live zone moisture telemetry with localized weather and rain-probability forecasts to advise whether irrigation is needed before watering.
- **2-Step Confirmed Timed Spray & Pump Control:** Enforces explicit farmer confirmation before triggering physical relay commands over MQTT (with HTTP webhook fallback) for timed irrigation or targeted pesticide spraying, backed by immutable action audit logs.
- **Tank Load-Sensor Auto-Cutoff Safety System:** Integrates tank level/load-sensor monitoring to prevent dry-run pump operation and automatically cut off spraying or fertigation when tank reserves drop below safe operating thresholds.
