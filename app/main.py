"""FastAPI application for Fertobot — AI Agronomist."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import build_agronomist_graph
from app.config import get_settings
from app.db import repository as repo
from app.db.models import Farm, ProbeReading, PumpActionLog
from app.db.session import get_db, init_db
from app.services.mqtt_pump import (
    PumpControlService,
    detect_serial_port,
    pump_timer_manager,
    serial_pump_bridge,
)
from app.services.sarvam_voice import (
    SarvamVoiceError,
    SarvamVoiceService,
    close_shared_sarvam_client,
    normalize_farming_transcript,
)
from scripts.seed_demo_data import seed_if_empty

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database schema and auto-seed demo data if empty."""
    await init_db()
    try:
        seeded = await seed_if_empty()
        if seeded:
            logger.info("Auto-seeded demo farms and probe telemetry on startup.")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Startup seed check skipped: %s", exc)
    if serial_pump_bridge.enabled:
        logger.info(
            "USB serial pump bridge enabled (port: %s)",
            serial_pump_bridge.configured_port or detect_serial_port() or "none detected yet",
        )
    yield
    await close_shared_sarvam_client()
    serial_pump_bridge.close()


app = FastAPI(
    title="Fertobot — AI Agronomist API",
    version="0.2.0",
    description="Multilingual Indian voice & text AI Agronomist for IoT soil-monitoring and smart fertigation.",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- Dependency Providers (easily overridable in tests) ---


def get_sarvam_service() -> SarvamVoiceService:
    return SarvamVoiceService()


def get_pump_service() -> PumpControlService:
    return PumpControlService()


def get_llm_override() -> Any | None:
    return None


# --- Request / Response Schemas ---


class TextQueryRequest(BaseModel):
    farmer_id: str = Field(..., min_length=1, max_length=64)
    farm_id: str = Field(..., min_length=1, max_length=64)
    zone_id: str | None = Field(default=None, max_length=64)
    query: str = Field(..., min_length=1, max_length=1000)
    language_code: str | None = Field(default=None, description="Optional BCP-47 hint, e.g. hi-IN")
    include_audio: bool = Field(default=False, description="Also synthesize TTS WAV base64")


class AgentResponse(BaseModel):
    reply_text: str
    language_code: str
    transcript: str | None = None
    audio_base64: str | None = None
    audio_format: str | None = None
    quota_exceeded: bool = False
    used_chars_today: int = 0
    daily_char_limit: int = 1000
    blocked_reason: str | None = None
    pending_confirmation: bool = False
    pending_pump_details: dict | None = None


class TelemetryIngestRequest(BaseModel):
    farm_id: str = Field(..., min_length=1, max_length=64)
    zone_id: str = Field(..., min_length=1, max_length=64)
    radius_meters: float = 25.0
    soil_type: str
    nitrogen: float
    phosphorus: float
    potassium: float
    moisture_pct: float
    ph: float
    temperature_c: float
    animal_intrusion_detected: bool = False
    animal_type: str | None = None
    tank_weight_kg: float = 18.5
    tank_empty_threshold_kg: float = 2.0


class LoadSensorTelemetryRequest(BaseModel):
    farm_id: str = Field(..., min_length=1, max_length=64)
    zone_id: str = Field(..., min_length=1, max_length=64)
    tank_weight_kg: float = Field(..., ge=0.0, le=5000.0)
    tank_empty_threshold_kg: float | None = Field(default=None, ge=0.0, le=500.0)
    language_code: str = Field(default="hi-IN")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


async def _pending_payload(
    session: AsyncSession, farmer_id: str, farm_id: str
) -> tuple[bool, dict | None]:
    pending = await repo.get_active_pending_pump_confirmation(session, farmer_id, farm_id)
    if pending is None:
        return False, None
    return True, {
        "farm_id": pending.farm_id,
        "zone_id": pending.zone_id,
        "action": pending.action,
        "duration_minutes": pending.duration_minutes,
        "stage": getattr(pending, "stage", "awaiting_confirm"),
        "mode": getattr(pending, "mode", "pesticide_spray"),
    }


# --- UI & Health Endpoints ---


@app.get("/", include_in_schema=False)
async def serve_frontend() -> FileResponse:
    """Serve the Fertobot Dark Emerald web UI."""
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend UI not found.")
    return FileResponse(index_path)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/health")
async def health_check() -> dict:
    settings = get_settings()
    return {
        "status": "ok",
        "service": settings.app_name,
    }


# --- Agent Endpoints ---


@app.post("/api/v1/agent/text", response_model=AgentResponse)
async def query_text_agent(
    payload: TextQueryRequest,
    session: AsyncSession = Depends(get_db),
    sarvam: SarvamVoiceService = Depends(get_sarvam_service),
    pump_svc: PumpControlService = Depends(get_pump_service),
    llm_override: Any | None = Depends(get_llm_override),
) -> AgentResponse:
    """Process a farmer's text query through quota, guardrails, and stateless LangGraph."""
    settings = get_settings()
    _, invoke_agronomist = build_agronomist_graph(
        session=session, pump_service=pump_svc, llm_override=llm_override
    )
    result = await invoke_agronomist(
        farmer_id=payload.farmer_id,
        farm_id=payload.farm_id,
        raw_input=payload.query,
        hint_language_code=payload.language_code,
        zone_id=payload.zone_id,
    )

    reply_text = result.get("final_reply", "")
    lang = result.get("language_code", "hi-IN")
    audio_b64 = result.get("precached_audio_base64")
    audio_fmt = "wav" if audio_b64 else None

    if payload.include_audio and not audio_b64 and reply_text:
        try:
            tts = await sarvam.text_to_speech(reply_text, language_code=lang)
            audio_b64 = tts.audio_base64
            audio_fmt = tts.audio_format
        except SarvamVoiceError as exc:
            logger.warning("TTS synthesis skipped/failed on text endpoint: %s", exc)

    has_pending, pending_info = await _pending_payload(
        session, payload.farmer_id, payload.farm_id
    )

    return AgentResponse(
        reply_text=reply_text,
        language_code=lang,
        audio_base64=audio_b64,
        audio_format=audio_fmt,
        quota_exceeded=bool(result.get("quota_exceeded", False)),
        used_chars_today=int(result.get("used_chars_today", 0)),
        daily_char_limit=settings.daily_char_limit,
        blocked_reason=result.get("blocked_reason"),
        pending_confirmation=has_pending,
        pending_pump_details=pending_info,
    )


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/v1/agent/stream")
async def stream_text_agent(
    payload: TextQueryRequest,
    session: AsyncSession = Depends(get_db),
    sarvam: SarvamVoiceService = Depends(get_sarvam_service),
    pump_svc: PumpControlService = Depends(get_pump_service),
    llm_override: Any | None = Depends(get_llm_override),
) -> StreamingResponse:
    """SSE endpoint streaming token-by-token reply text followed by TTS audio."""
    settings = get_settings()
    _, invoke_agronomist = build_agronomist_graph(
        session=session, pump_service=pump_svc, llm_override=llm_override
    )
    result = await invoke_agronomist(
        farmer_id=payload.farmer_id,
        farm_id=payload.farm_id,
        raw_input=payload.query,
        hint_language_code=payload.language_code,
        zone_id=payload.zone_id,
    )

    reply_text = result.get("final_reply", "")
    lang = result.get("language_code", "hi-IN")
    audio_b64 = result.get("precached_audio_base64")
    audio_fmt = "wav" if audio_b64 else None
    has_pending, pending_info = await _pending_payload(
        session, payload.farmer_id, payload.farm_id
    )

    async def event_generator():
        yield _sse_event(
            "meta",
            {
                "language_code": lang,
                "quota_exceeded": bool(result.get("quota_exceeded", False)),
                "used_chars_today": int(result.get("used_chars_today", 0)),
                "daily_char_limit": settings.daily_char_limit,
                "blocked_reason": result.get("blocked_reason"),
                "pending_confirmation": has_pending,
                "pending_pump_details": pending_info,
            },
        )
        words = reply_text.split(" ") if reply_text else []
        for idx, word in enumerate(words):
            chunk = word if idx == 0 else " " + word
            yield _sse_event("token", {"token": chunk})
            await asyncio.sleep(0.025)

        nonlocal audio_b64, audio_fmt
        if payload.include_audio and not audio_b64 and reply_text:
            try:
                tts = await sarvam.text_to_speech(reply_text, language_code=lang)
                audio_b64 = tts.audio_base64
                audio_fmt = tts.audio_format
            except SarvamVoiceError as exc:
                logger.warning("TTS synthesis skipped/failed on stream endpoint: %s", exc)

        if audio_b64:
            yield _sse_event(
                "audio",
                {"audio_base64": audio_b64, "audio_format": audio_fmt or "wav"},
            )
        yield _sse_event("done", {"reply_text": reply_text})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/v1/agent/voice", response_model=AgentResponse)
async def query_voice_agent(
    farmer_id: str = Form(...),
    farm_id: str = Form(...),
    zone_id: str | None = Form(None),
    language_code: str = Form("hi-IN"),
    browser_transcript: str | None = Form(None),
    audio: UploadFile = File(...),
    session: AsyncSession = Depends(get_db),
    sarvam: SarvamVoiceService = Depends(get_sarvam_service),
    pump_svc: PumpControlService = Depends(get_pump_service),
    llm_override: Any | None = Depends(get_llm_override),
) -> AgentResponse:
    """Full voice pipeline: Quota pre-check -> Sarvam STT -> LangGraph -> Sarvam TTS."""
    settings = get_settings()

    # Hard Quota Check BEFORE calling STT or LLM
    exceeded, used = await repo.is_quota_exceeded(
        session, farmer_id, settings.daily_char_limit
    )
    if exceeded:
        lang = "hi-IN" if language_code == "unknown" else language_code
        cached_text, cached_audio = SarvamVoiceService.get_precached_quota_response(lang)
        return AgentResponse(
            reply_text=cached_text,
            language_code=lang,
            audio_base64=cached_audio,
            audio_format="wav",
            quota_exceeded=True,
            used_chars_today=used,
            daily_char_limit=settings.daily_char_limit,
            blocked_reason="daily_quota_exceeded",
        )

    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Uploaded audio file is empty.")

    try:
        stt = await sarvam.speech_to_text(
            audio_bytes=audio_bytes,
            filename=audio.filename or "voice.wav",
            content_type=audio.content_type or "audio/wav",
            language_code=language_code or "hi-IN",
        )
    except SarvamVoiceError as exc:
        logger.error("Voice STT upstream failure: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    def _valid_word_chars(text: str | None) -> int:
        return len(re.sub(r"[^\w\u0900-\u097f\u0a00-\u0a7f]", "", text or ""))

    final_transcript = normalize_farming_transcript(stt.transcript)
    clean_browser_tx = normalize_farming_transcript(browser_transcript or "")
    if _valid_word_chars(final_transcript) < 2 and _valid_word_chars(clean_browser_tx) >= 2:
        logger.info("Using normalized browser_transcript fallback for unclear Sarvam STT output.")
        final_transcript = clean_browser_tx

    if not final_transcript:
        unclear_msg = "आवाज़ साफ़ सुनाई नहीं दी, कृपया फिर से बोलें।"
        lang = "hi-IN" if language_code == "unknown" else language_code
        audio_b64 = None
        try:
            tts = await sarvam.text_to_speech(unclear_msg, language_code=lang)
            audio_b64 = tts.audio_base64
        except SarvamVoiceError as exc:
            logger.warning("TTS skipped for empty STT transcript: %s", exc)
        return AgentResponse(
            reply_text=unclear_msg,
            language_code=lang,
            transcript="",
            audio_base64=audio_b64,
            audio_format="wav" if audio_b64 else None,
            quota_exceeded=False,
            used_chars_today=used,
            daily_char_limit=settings.daily_char_limit,
            blocked_reason="empty_transcript",
        )

    _, invoke_agronomist = build_agronomist_graph(
        session=session, pump_service=pump_svc, llm_override=llm_override
    )
    result = await invoke_agronomist(
        farmer_id=farmer_id,
        farm_id=farm_id,
        raw_input=final_transcript,
        hint_language_code=stt.language_code,
        zone_id=zone_id,
    )

    reply_text = result.get("final_reply", "")
    detected_lang = result.get("language_code", stt.language_code or "hi-IN")
    audio_b64 = result.get("precached_audio_base64")
    audio_fmt = "wav" if audio_b64 else None

    if not audio_b64 and reply_text:
        try:
            tts = await sarvam.text_to_speech(reply_text, language_code=detected_lang)
            audio_b64 = tts.audio_base64
            audio_fmt = tts.audio_format
        except SarvamVoiceError as exc:
            logger.error("Voice TTS upstream failure: %s", exc)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    has_pending, pending_info = await _pending_payload(session, farmer_id, farm_id)

    return AgentResponse(
        reply_text=reply_text,
        language_code=detected_lang,
        transcript=final_transcript,
        audio_base64=audio_b64,
        audio_format=audio_fmt,
        quota_exceeded=bool(result.get("quota_exceeded", False)),
        used_chars_today=int(result.get("used_chars_today", 0)),
        daily_char_limit=settings.daily_char_limit,
        blocked_reason=result.get("blocked_reason"),
        pending_confirmation=has_pending,
        pending_pump_details=pending_info,
    )


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/v1/agent/stream")
async def stream_text_agent(
    payload: TextQueryRequest,
    session: AsyncSession = Depends(get_db),
    sarvam: SarvamVoiceService = Depends(get_sarvam_service),
    pump_svc: PumpControlService = Depends(get_pump_service),
    llm_override: Any | None = Depends(get_llm_override),
) -> StreamingResponse:
    """SSE endpoint streaming token-by-token reply text followed by TTS audio."""
    settings = get_settings()
    _, invoke_agronomist = build_agronomist_graph(
        session=session, pump_service=pump_svc, llm_override=llm_override
    )
    result = await invoke_agronomist(
        farmer_id=payload.farmer_id,
        farm_id=payload.farm_id,
        raw_input=payload.query,
        hint_language_code=payload.language_code,
        zone_id=payload.zone_id,
    )

    reply_text = result.get("final_reply", "")
    lang = result.get("language_code", "hi-IN")
    audio_b64 = result.get("precached_audio_base64")
    audio_fmt = "wav" if audio_b64 else None
    has_pending, pending_info = await _pending_payload(
        session, payload.farmer_id, payload.farm_id
    )

    async def event_generator():
        yield _sse_event(
            "meta",
            {
                "language_code": lang,
                "quota_exceeded": bool(result.get("quota_exceeded", False)),
                "used_chars_today": int(result.get("used_chars_today", 0)),
                "daily_char_limit": settings.daily_char_limit,
                "blocked_reason": result.get("blocked_reason"),
                "pending_confirmation": has_pending,
                "pending_pump_details": pending_info,
            },
        )
        words = reply_text.split(" ") if reply_text else []
        for idx, word in enumerate(words):
            chunk = word if idx == 0 else " " + word
            yield _sse_event("token", {"token": chunk})
            await asyncio.sleep(0.025)

        nonlocal audio_b64, audio_fmt
        if payload.include_audio and not audio_b64 and reply_text:
            try:
                tts = await sarvam.text_to_speech(reply_text, language_code=lang)
                audio_b64 = tts.audio_base64
                audio_fmt = tts.audio_format
            except SarvamVoiceError as exc:
                logger.warning("TTS synthesis skipped/failed on stream endpoint: %s", exc)

        if audio_b64:
            yield _sse_event(
                "audio",
                {"audio_base64": audio_b64, "audio_format": audio_fmt or "wav"},
            )
        yield _sse_event("done", {"reply_text": reply_text})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Telemetry, Farm & Usage Endpoints ---


@app.get("/api/v1/farms")
async def list_farms(session: AsyncSession = Depends(get_db)) -> dict:
    """List registered farms for UI farm selector."""
    farms = (await session.execute(select(Farm).order_by(Farm.id))).scalars().all()
    return {
        "farms": [
            {
                "id": f.id,
                "name": f.name,
                "farmer_id": f.farmer_id,
                "location_name": f.location_name,
                "latitude": f.latitude,
                "longitude": f.longitude,
            }
            for f in farms
        ]
    }


@app.get("/api/v1/farms/{farm_id}/status")
async def get_farm_status(
    farm_id: str, session: AsyncSession = Depends(get_db)
) -> dict:
    """Return farm metadata, latest zone probe readings, active pump state, and recent pump logs."""
    farm = await repo.get_farm(session, farm_id)
    if farm is None:
        raise HTTPException(status_code=404, detail=f"Farm '{farm_id}' not found.")

    readings = await repo.get_latest_probe_readings(session, farm_id)
    readings.sort(key=lambda r: r.zone_id)

    logs_stmt = (
        select(PumpActionLog)
        .where(PumpActionLog.farm_id == farm_id)
        .order_by(desc(PumpActionLog.executed_at), desc(PumpActionLog.id))
        .limit(20)
    )
    pump_logs = (await session.execute(logs_stmt)).scalars().all()

    now = datetime.now(timezone.utc)
    zone_pump_state: dict[str, str] = {}
    zone_pump_remaining: dict[str, int] = {}
    for log in pump_logs:
        key = log.zone_id.strip().lower()
        if key in zone_pump_state:
            continue
        if log.status == "executed" and log.action == "ON":
            exec_at = _ensure_utc(log.executed_at)
            if exec_at and exec_at + timedelta(seconds=log.duration_sec) > now:
                zone_pump_state[key] = "ON"
                zone_pump_remaining[key] = max(
                    0, int((exec_at + timedelta(seconds=log.duration_sec) - now).total_seconds())
                )
            else:
                zone_pump_state[key] = "OFF"
                zone_pump_remaining[key] = 0
        else:
            zone_pump_state[key] = "OFF"
            zone_pump_remaining[key] = 0

    zones_out = []
    for r in readings:
        key = r.zone_id.strip().lower()
        live_rem = pump_timer_manager.get_remaining_seconds(farm_id, r.zone_id)
        db_state = zone_pump_state.get(key, "OFF")
        rem_sec = live_rem if live_rem > 0 else zone_pump_remaining.get(key, 0)
        if db_state == "OFF":
            rem_sec = 0
        zones_out.append(
            {
                "zone_id": r.zone_id,
                "radius_meters": r.radius_meters,
                "soil_type": r.soil_type,
                "nitrogen": r.nitrogen,
                "phosphorus": r.phosphorus,
                "potassium": r.potassium,
                "moisture_pct": r.moisture_pct,
                "ph": r.ph,
                "temperature_c": r.temperature_c,
                "animal_intrusion_detected": r.animal_intrusion_detected,
                "animal_type": r.animal_type,
                "intrusion_alert_at": r.intrusion_alert_at.isoformat()
                if r.intrusion_alert_at
                else None,
                "tank_weight_kg": r.tank_weight_kg,
                "tank_empty_threshold_kg": r.tank_empty_threshold_kg,
                "tank_empty": r.tank_weight_kg <= r.tank_empty_threshold_kg,
                "pump_state": db_state,
                "pump_remaining_sec": rem_sec,
                "pump_mode": "pesticide_spray" if db_state == "ON" else None,
                "recorded_at": r.recorded_at.isoformat() if r.recorded_at else None,
            }
        )

    return {
        "farm": {
            "id": farm.id,
            "name": farm.name,
            "farmer_id": farm.farmer_id,
            "location_name": farm.location_name,
            "latitude": farm.latitude,
            "longitude": farm.longitude,
        },
        "zones": zones_out,
        "recent_pump_logs": [
            {
                "id": log.id,
                "zone_id": log.zone_id,
                "action": log.action,
                "duration_sec": log.duration_sec,
                "transport": log.transport,
                "status": log.status,
                "executed_at": log.executed_at.isoformat() if log.executed_at else None,
            }
            for log in pump_logs[:10]
        ],
    }


@app.post("/api/v1/telemetry/ingest")
async def ingest_probe_telemetry(
    payload: TelemetryIngestRequest, session: AsyncSession = Depends(get_db)
) -> dict:
    """Ingest live sensor reading from a Fertobot IoT field probe."""
    farm = await repo.get_farm(session, payload.farm_id)
    if farm is None:
        raise HTTPException(status_code=404, detail=f"Farm '{payload.farm_id}' not found.")

    now = datetime.now(timezone.utc)
    reading = ProbeReading(
        farm_id=payload.farm_id,
        zone_id=payload.zone_id,
        radius_meters=payload.radius_meters,
        soil_type=payload.soil_type,
        nitrogen=payload.nitrogen,
        phosphorus=payload.phosphorus,
        potassium=payload.potassium,
        moisture_pct=payload.moisture_pct,
        ph=payload.ph,
        temperature_c=payload.temperature_c,
        animal_intrusion_detected=payload.animal_intrusion_detected,
        animal_type=payload.animal_type,
        intrusion_alert_at=now if payload.animal_intrusion_detected else None,
        tank_weight_kg=payload.tank_weight_kg,
        tank_empty_threshold_kg=payload.tank_empty_threshold_kg,
        recorded_at=now,
    )
    session.add(reading)
    await session.commit()
    await session.refresh(reading)
    return {"status": "ingested", "reading_id": reading.id, "zone_id": reading.zone_id}


_TANK_EMPTY_ALERTS: dict[str, str] = {
    "hi-IN": "चेतावनी: लोड सेंसर के अनुसार कीटनाशक टैंक खाली हो गया है, इसलिए पंप अपने आप बंद कर दिया गया है।",
    "mr-IN": "इशारा: लोड सेन्सरनुसार कीटकनाशक टाकी रिकामी झाली आहे, म्हणून पंप आपोआप बंद केला आहे.",
    "pa-IN": "ਚੇਤਾਵਨੀ: ਲੋਡ ਸੈਂਸਰ ਮੁਤਾਬਕ ਕੀਟਨਾਸ਼ਕ ਟੈਂਕ ਖਾਲੀ ਹੋ ਗਿਆ ਹੈ, ਇਸ ਲਈ ਪੰਪ ਬੰਦ ਕਰ ਦਿੱਤਾ ਗਿਆ ਹੈ।",
    "en-IN": "Warning: Load sensor detected an empty pesticide tank, so the pump was automatically turned OFF.",
}


@app.post("/api/v1/telemetry/load-sensor")
async def ingest_load_sensor_telemetry(
    payload: LoadSensorTelemetryRequest,
    session: AsyncSession = Depends(get_db),
    pump_svc: PumpControlService = Depends(get_pump_service),
    sarvam: SarvamVoiceService = Depends(get_sarvam_service),
) -> dict:
    """Update tank load sensor weight and immediately auto-cutoff pump if tank is empty."""
    farm = await repo.get_farm(session, payload.farm_id)
    if farm is None:
        raise HTTPException(status_code=404, detail=f"Farm '{payload.farm_id}' not found.")

    reading = await repo.record_load_sensor_reading(
        session,
        farm_id=payload.farm_id,
        zone_id=payload.zone_id,
        tank_weight_kg=payload.tank_weight_kg,
        tank_empty_threshold_kg=payload.tank_empty_threshold_kg,
    )
    if reading is None:
        raise HTTPException(
            status_code=404,
            detail=f"Zone '{payload.zone_id}' not found for farm '{payload.farm_id}'.",
        )

    is_empty = reading.tank_weight_kg <= reading.tank_empty_threshold_kg
    lang = payload.language_code if payload.language_code in _TANK_EMPTY_ALERTS else "hi-IN"

    if not is_empty:
        return {
            "status": "ok",
            "farm_id": reading.farm_id,
            "zone_id": reading.zone_id,
            "tank_weight_kg": reading.tank_weight_kg,
            "tank_empty_threshold_kg": reading.tank_empty_threshold_kg,
            "tank_empty": False,
            "pump_forced_off": False,
            "alert_text": None,
            "audio_base64": None,
            "audio_format": None,
            "language_code": lang,
        }

    # Emergency Safety Interlock: cancel active timer & force-OFF pump immediately
    pump_timer_manager.cancel_timer(reading.farm_id, reading.zone_id)
    dispatch = await pump_svc.dispatch_pump_command(
        farm_id=reading.farm_id,
        zone_id=reading.zone_id,
        action="OFF",
        duration_minutes=0,
        mode="pesticide_spray",
        reason="TANK_EMPTY_LOAD_SENSOR",
    )
    await repo.clear_pending_pump_confirmation(session, farm.farmer_id, reading.farm_id)
    await repo.log_pump_action(
        session,
        farm_id=reading.farm_id,
        zone_id=reading.zone_id,
        farmer_id=farm.farmer_id,
        action="OFF",
        duration_sec=0,
        transport=dispatch.transport,
        status="executed" if dispatch.success else "failed",
        payload=dispatch.payload,
    )

    alert_text = _TANK_EMPTY_ALERTS[lang]
    audio_b64: str | None = None
    audio_fmt: str | None = None
    try:
        tts = await sarvam.text_to_speech(alert_text, language_code=lang)
        audio_b64 = tts.audio_base64
        audio_fmt = tts.audio_format
    except SarvamVoiceError as exc:
        logger.warning("TTS skipped for load-sensor alert: %s", exc)

    return {
        "status": "emergency_cutoff",
        "farm_id": reading.farm_id,
        "zone_id": reading.zone_id,
        "tank_weight_kg": reading.tank_weight_kg,
        "tank_empty_threshold_kg": reading.tank_empty_threshold_kg,
        "tank_empty": True,
        "pump_forced_off": True,
        "mqtt_payload": dispatch.payload,
        "alert_text": alert_text,
        "audio_base64": audio_b64,
        "audio_format": audio_fmt,
        "language_code": lang,
    }


@app.get("/api/v1/farmers/{farmer_id}/usage")
async def get_farmer_usage(
    farmer_id: str, session: AsyncSession = Depends(get_db)
) -> dict:
    """Return today's character consumption and remaining free quota."""
    settings = get_settings()
    record = await repo.get_daily_usage(session, farmer_id)
    total = record.total_chars if record else 0
    return {
        "farmer_id": farmer_id,
        "input_chars": record.input_chars if record else 0,
        "output_chars": record.output_chars if record else 0,
        "total_chars": total,
        "daily_char_limit": settings.daily_char_limit,
        "remaining_chars": max(0, settings.daily_char_limit - total),
        "quota_exceeded": total >= settings.daily_char_limit,
    }


@app.post("/api/v1/hardware/webhook-sink")
async def pump_webhook_sink(body: dict) -> dict:
    """Local HTTP webhook adapter endpoint simulating an IoT relay gateway fallback."""
    logger.info("HTTP Webhook Pump Sink triggered: %s", body)
    return {"received": True, "adapter": "fertobot-http-relay-fallback", "data": body}


@app.get("/api/v1/hardware/serial")
async def serial_bridge_status(probe: bool = True) -> dict:
    """Show the USB serial (ESP32-S3) bridge state; `probe` sends STATUS to the board."""
    board = None
    if probe and serial_pump_bridge.enabled:
        res = await serial_pump_bridge.send_async("STATUS")
        board = {"ok": res.ok, "reply": res.ack, "detail": res.detail}
    return {
        "board": board,
        "enabled": serial_pump_bridge.enabled,
        "configured_port": serial_pump_bridge.configured_port or None,
        "detected_port": detect_serial_port(),
        "connected_port": serial_pump_bridge.port,
        "baudrate": serial_pump_bridge.baudrate,
        "last_command": serial_pump_bridge.last_state,
    }
