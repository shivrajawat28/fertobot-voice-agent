"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Typed application settings for Fertobot AI Agronomist."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # App
    app_name: str = "Fertobot AI Agronomist"
    environment: str = "development"
    log_level: str = "INFO"

    # LLM (Groq)
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-20b"
    llm_max_tokens: int = 220
    llm_temperature: float = 0.1

    # Sarvam AI Voice Pipeline
    sarvam_api_key: str = ""
    sarvam_base_url: str = "https://api.sarvam.ai"
    sarvam_stt_model: str = "saaras:v3"
    sarvam_tts_model: str = "bulbul:v3"
    sarvam_tts_speaker: str = "shubh"

    # Database (SQLite out-of-the-box locally; PostgreSQL via asyncpg in production)
    database_url: str = "sqlite+aiosqlite:///./fertobot.db"

    # Hardware Pump Control — PRODUCTION PATH
    # Pump ON/OFF is published over MQTT (QoS 1) to fertobot/{farm_id}/{zone_id}/pump/control,
    # falling back to an HTTP POST to PUMP_WEBHOOK_URL if the broker is unreachable.
    mqtt_broker_host: str = "localhost"
    mqtt_broker_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_client_id: str = "fertobot-backend"
    mqtt_tls_enabled: bool = False  # true for TLS brokers (HiveMQ Cloud, AWS IoT, EMQX Cloud; usually port 8883)
    mqtt_tls_ca_file: str = ""  # optional custom CA bundle path; empty = system trust store
    pump_webhook_url: str = "http://localhost:8000/api/v1/hardware/webhook-sink"
    pump_webhook_timeout_sec: float = 5.0

    # USB Serial Bridge — OPTIONAL, LOCAL BENCH TESTING ONLY (off in production).
    # When true, every pump ON/OFF is also mirrored as `PUMP_ON:<sec>\n` / `PUMP_OFF\n`
    # to an ESP32 plugged into this machine (see firmware/esp32_s3_pump_led).
    # Leave SERIAL_PORT empty to auto-detect /dev/cu.usbserial-*, /dev/cu.usbmodem*, etc.
    serial_enabled: bool = False
    serial_port: str = ""
    serial_baudrate: int = 115200
    serial_ack_timeout_sec: float = 1.0
    serial_boot_wait_sec: float = 4.0

    # Cost & Safety Guardrails
    daily_char_limit: int = 1000
    pump_confirmation_ttl_seconds: int = 300

    # Local Agronomy KB
    agronomy_kb_path: Path = BASE_DIR / "app" / "data" / "agronomy_kb.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
