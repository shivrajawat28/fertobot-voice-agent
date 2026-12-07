"""LangChain @tool definitions for Fertobot probes, weather, agronomy KB, and pump control."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import AsyncIterator, Literal

import httpx
from langchain_core.tools import tool
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import repository as repo
from app.db.session import AsyncSessionLocal
from app.services.mqtt_pump import PumpControlService, pump_timer_manager

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolRuntimeContext:
    """Per-request runtime dependencies injected via ContextVar."""

    session: AsyncSession
    farmer_id: str
    pump_service: PumpControlService
    default_farm_id: str = "farm-01"


_tool_ctx: ContextVar[ToolRuntimeContext | None] = ContextVar("fertobot_tool_ctx", default=None)


def set_tool_context(ctx: ToolRuntimeContext):
    """Bind request runtime context and return reset token."""
    return _tool_ctx.set(ctx)


def reset_tool_context(token) -> None:
    """Restore previous ContextVar state."""
    _tool_ctx.reset(token)


@asynccontextmanager
async def _get_runtime() -> AsyncIterator[ToolRuntimeContext]:
    ctx = _tool_ctx.get()
    if ctx is not None:
        yield ctx
        return

    async with AsyncSessionLocal() as session:
        yield ToolRuntimeContext(
            session=session,
            farmer_id="system",
            pump_service=PumpControlService(),
        )


@lru_cache(maxsize=1)
def _load_agronomy_kb() -> dict:
    kb_path = get_settings().agronomy_kb_path
    with kb_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _normalize_soil_key(soil_type: str, kb: dict) -> str | None:
    s = soil_type.strip().lower()
    aliases = {
        "alluvial": ["alluvial", "jaloadh", "jalodh", "doab"],
        "black": ["black", "kali", "regur", "cotton"],
        "red": ["red", "lal", "laal", "laterite"],
        "loamy": ["loam", "loamy", "domat", "dumat"],
        "sandy": ["sand", "sandy", "balui", "arid", "retili"],
        "clay": ["clay", "chikni", "heavy"],
    }
    profiles = kb.get("soil_profiles", {})
    if s in profiles:
        return s
    for key, keywords in aliases.items():
        if key in profiles and any(kw in s for kw in keywords):
            return key
    return None


@tool
async def get_field_probe_readings(farm_id: str = "farm-01", zone_id: str | None = None) -> str:
    """Fetch farm-wide soil averages, zone anomaly alerts, and exact per-probe readings (NPK, moisture, pH, temp, intrusion, tank weight)."""
    async with _get_runtime() as rt:
        resolved_farm_id = (farm_id or "").strip() or rt.default_farm_id or "farm-01"
        all_readings = await repo.get_latest_probe_readings(rt.session, resolved_farm_id, None)

    if not all_readings:
        return json.dumps(
            {
                "status": "offline",
                "farm_id": resolved_farm_id,
                "zone_id": zone_id,
                "message": "Sensor data is offline or unavailable for this farm/zone.",
            }
        )

    all_readings.sort(key=lambda r: r.zone_id)

    # Filter if a specific zone/probe was requested (supports "Zone B" or "Probe B")
    target_readings = all_readings
    if zone_id:
        clean_target = zone_id.strip().lower().replace("probe", "zone")
        matched = [
            r for r in all_readings
            if r.zone_id.strip().lower() == clean_target
            or r.zone_id.strip().lower().replace("zone", "").strip() == clean_target.replace("zone", "").strip()
        ]
        if matched:
            target_readings = matched

    # Farm-wide averages across all active probes
    count = len(all_readings)
    avg_moisture = round(sum(r.moisture_pct for r in all_readings) / count, 1)
    avg_n = round(sum(r.nitrogen for r in all_readings) / count, 1)
    avg_p = round(sum(r.phosphorus for r in all_readings) / count, 1)
    avg_k = round(sum(r.potassium for r in all_readings) / count, 1)
    avg_ph = round(sum(r.ph for r in all_readings) / count, 2)
    avg_temp = round(sum(r.temperature_c for r in all_readings) / count, 1)

    zone_alerts: list[str] = []
    exact_readings: list[dict] = []
    for r in target_readings:
        probe_label = r.zone_id.replace("Zone", "Probe") if r.zone_id.startswith("Zone") else f"Probe {r.zone_id}"
        issues: list[str] = []
        if r.moisture_pct < 35:
            issues.append(f"paani/nami kam hai ({r.moisture_pct}%), sinchai ki zaroorat hai")
        if r.nitrogen < 180 or r.phosphorus < 14 or r.potassium < 120:
            issues.append("khad/NPK kam hai")
        if r.animal_intrusion_detected:
            animal = r.animal_type or "Animal"
            issues.append(f"{animal} intrusion alert")
        if r.tank_weight_kg <= r.tank_empty_threshold_kg:
            issues.append("pesticide tank khali hai")

        if issues:
            zone_alerts.append(f"{r.zone_id} ({probe_label}): " + "; ".join(issues))

        exact_readings.append(
            {
                "zone_id": r.zone_id,
                "probe_id": probe_label,
                "radius_meters": r.radius_meters,
                "soil_type": r.soil_type,
                "nitrogen_kg_ha": r.nitrogen,
                "phosphorus_kg_ha": r.phosphorus,
                "potassium_kg_ha": r.potassium,
                "moisture_pct": r.moisture_pct,
                "moisture_status": "low - irrigation needed" if r.moisture_pct < 35 else "optimal",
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
                "recorded_at": r.recorded_at.isoformat() if r.recorded_at else None,
            }
        )

    overall_moisture_ok = avg_moisture >= 35
    overall_npk_ok = avg_n >= 200 and avg_p >= 16 and avg_k >= 140
    if not zone_alerts and overall_moisture_ok and overall_npk_ok:
        overall_farm_status = "All zones healthy: moisture and fertilizer are adequate across the farm."
    elif overall_moisture_ok and overall_npk_ok and zone_alerts:
        overall_farm_status = (
            "Overall farm moisture and fertilizer are adequate, except specific zone/probe alerts below."
        )
    else:
        overall_farm_status = (
            "Farm needs attention in moisture or fertilizer; check zone_alerts."
        )

    return json.dumps(
        {
            "status": "ok",
            "farm_id": resolved_farm_id,
            "active_probes": count,
            "overall_farm_status": overall_farm_status,
            "farm_averages": {
                "avg_moisture_pct": avg_moisture,
                "avg_nitrogen_kg_ha": avg_n,
                "avg_phosphorus_kg_ha": avg_p,
                "avg_potassium_kg_ha": avg_k,
                "avg_ph": avg_ph,
                "avg_temperature_c": avg_temp,
            },
            "zone_alerts": zone_alerts,
            "exact_readings": exact_readings,
        }
    )


@tool
async def get_weather_forecast(farm_id: str = "farm-01") -> str:
    """Check current temperature, humidity, and upcoming rain probability from Open-Meteo for the farm's location."""
    async with _get_runtime() as rt:
        resolved_farm_id = (farm_id or "").strip() or rt.default_farm_id or "farm-01"
        farm = await repo.get_farm(rt.session, resolved_farm_id)

    if farm is None:
        return json.dumps(
            {
                "status": "unavailable",
                "farm_id": resolved_farm_id,
                "message": "Farm coordinates not found in database.",
            }
        )

    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": farm.latitude,
        "longitude": farm.longitude,
        "current": "temperature_2m,relative_humidity_2m,precipitation",
        "hourly": "temperature_2m,relative_humidity_2m,precipitation_probability,rain",
        "forecast_days": 1,
        "timezone": "auto",
    }

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url, params=params)
        if resp.status_code >= 400:
            return json.dumps(
                {
                    "status": "unavailable",
                    "message": f"Weather API error ({resp.status_code}).",
                }
            )
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Open-Meteo lookup failed for %s: %s", farm_id, exc)
        return json.dumps(
            {
                "status": "unavailable",
                "message": "Weather forecast service is currently unreachable.",
            }
        )

    current = data.get("current", {})
    hourly = data.get("hourly", {})
    probs = hourly.get("precipitation_probability") or []
    rains = hourly.get("rain") or []
    next_12h_probs = [p for p in probs[:12] if p is not None]
    next_12h_rain = [r for r in rains[:12] if r is not None]

    return json.dumps(
        {
            "status": "ok",
            "location": farm.location_name,
            "current_temp_c": current.get("temperature_2m"),
            "current_humidity_pct": current.get("relative_humidity_2m"),
            "current_precip_mm": current.get("precipitation"),
            "max_rain_probability_next_12h_pct": max(next_12h_probs)
            if next_12h_probs
            else None,
            "expected_rain_next_12h_mm": round(sum(next_12h_rain), 2)
            if next_12h_rain
            else 0.0,
        }
    )


@tool
def recommend_crops_and_fertilizer(
    soil_type: str, n: float = 200.0, p: float = 20.0, k: float = 150.0
) -> str:
    """Recommend suitable crops and exact NPK fertilizer dosage (kg/acre) from verified agronomy knowledge base."""
    kb = _load_agronomy_kb()
    soil_key = _normalize_soil_key(soil_type, kb)
    if soil_key is None:
        return json.dumps(
            {
                "status": "not_found",
                "message": f"Unknown soil_type '{soil_type}'. Supported: alluvial, black, red, loamy, sandy, clay.",
            }
        )

    profile = kb["soil_profiles"][soil_key]
    thresholds = kb["npk_thresholds"]
    conv = kb["fertilizer_conversion"]

    def _classify(val: float, key: str) -> str:
        t = thresholds[key]
        if val < t["low_below"]:
            return "low"
        if val > t["high_above"]:
            return "high"
        return "medium"

    n_status = _classify(n, "N")
    p_status = _classify(p, "P")
    k_status = _classify(k, "K")

    # Adjust dosage by +25% if low, -25% if high
    multiplier = {"low": 1.25, "medium": 1.0, "high": 0.75}

    crops_out = []
    for c in profile["recommended_crops"]:
        base = c["base_npk_dosage_kg_acre"]
        rec_n = round(base["N"] * multiplier[n_status], 1)
        rec_p = round(base["P"] * multiplier[p_status], 1)
        rec_k = round(base["K"] * multiplier[k_status], 1)

        # Convert elemental NPK to practical Urea / DAP / MOP (kg/acre)
        dap_kg = round(rec_p / (conv["dap_p2o5_pct"] / 100.0), 1)
        n_from_dap = dap_kg * (conv["dap_n_pct"] / 100.0)
        rem_n = max(0.0, rec_n - n_from_dap)
        urea_kg = round(rem_n / (conv["urea_n_pct"] / 100.0), 1)
        mop_kg = round(rec_k / (conv["mop_k2o_pct"] / 100.0), 1)

        fit_score = (
            (1 if n >= c["min_n"] else 0)
            + (1 if p >= c["min_p"] else 0)
            + (1 if k >= c["min_k"] else 0)
        )
        crops_out.append(
            {
                "crop": c["crop"],
                "season": c["season"],
                "suitability": "high" if fit_score == 3 else "moderate",
                "recommended_npk_kg_acre": {"N": rec_n, "P": rec_p, "K": rec_k},
                "fertilizer_mix_kg_acre": {
                    "Urea": urea_kg,
                    "DAP": dap_kg,
                    "MOP": mop_kg,
                },
            }
        )

    crops_out.sort(key=lambda item: item["suitability"] != "high")

    return json.dumps(
        {
            "status": "ok",
            "soil_profile": profile["label"],
            "ideal_ph_range": profile["ideal_ph_range"],
            "nutrient_status": {"N": n_status, "P": p_status, "K": k_status},
            "recommendations": crops_out[:3],
        }
    )


@tool
async def control_irrigation_pump(
    farm_id: str,
    zone_id: str,
    action: Literal["ON", "OFF"],
    duration_minutes: int | None = None,
    confirmed: bool = False,
    mode: str = "pesticide_spray",
) -> str:
    """Turn pesticide/irrigation pump ON or OFF for a farm zone. Requires explicit farmer confirmation (confirmed=True) and duration before hardware execution."""
    settings = get_settings()
    clean_action: Literal["ON", "OFF"] = "ON" if str(action).upper() == "ON" else "OFF"
    if clean_action == "ON":
        has_explicit_dur = duration_minutes is not None and int(duration_minutes) > 0
        safe_duration = max(1, min(int(duration_minutes), 240)) if has_explicit_dur else 0
    else:
        safe_duration = 0

    async with _get_runtime() as rt:
        # CRITICAL SAFETY RULE: Never trigger MQTT/HTTP hardware if confirmed is False
        if not confirmed:
            await repo.upsert_pending_pump_confirmation(
                rt.session,
                farmer_id=rt.farmer_id,
                farm_id=farm_id,
                zone_id=zone_id,
                action=clean_action,
                duration_minutes=safe_duration,
                ttl_seconds=settings.pump_confirmation_ttl_seconds,
                stage="awaiting_confirm",
                mode=mode,
            )
            if clean_action == "ON" and safe_duration == 0:
                prompt = (
                    f"क्या आप {zone_id} में कीटनाशक छिड़काव (pesticide spray) के लिए पंप चालू करना चाहते हैं? हाँ या ना बोलें।"
                )
            elif clean_action == "ON":
                prompt = (
                    f"क्या आप {zone_id} का कीटनाशक पंप {safe_duration} minute के लिए चालू करना चाहते हैं? Haan ya Naa बोलें।"
                )
            else:
                prompt = f"क्या आप {zone_id} का कीटनाशक पंप बंद करना चाहते हैं? हाँ या ना बोलें।"
            return json.dumps(
                {
                    "status": "confirmation_required",
                    "farm_id": farm_id,
                    "zone_id": zone_id,
                    "action": clean_action,
                    "duration_minutes": safe_duration,
                    "mode": mode,
                    "confirmation_prompt": prompt,
                }
            )

        # Tank Load Sensor Safety Interlock before starting pesticide spray
        if clean_action == "ON":
            readings = await repo.get_latest_probe_readings(rt.session, farm_id, zone_id)
            if readings and readings[0].tank_weight_kg <= readings[0].tank_empty_threshold_kg:
                pump_timer_manager.cancel_timer(farm_id, zone_id)
                off_dispatch = await rt.pump_service.dispatch_pump_command(
                    farm_id=farm_id,
                    zone_id=zone_id,
                    action="OFF",
                    duration_minutes=0,
                    mode=mode,
                    reason="TANK_EMPTY_LOAD_SENSOR",
                )
                await repo.clear_pending_pump_confirmation(rt.session, rt.farmer_id, farm_id)
                await repo.log_pump_action(
                    rt.session,
                    farm_id=farm_id,
                    zone_id=zone_id,
                    farmer_id=rt.farmer_id,
                    action="OFF",
                    duration_sec=0,
                    transport=off_dispatch.transport,
                    status="executed" if off_dispatch.success else "failed",
                    payload=off_dispatch.payload,
                )
                return json.dumps(
                    {
                        "status": "tank_empty_blocked",
                        "farm_id": farm_id,
                        "zone_id": zone_id,
                        "tank_weight_kg": readings[0].tank_weight_kg,
                        "tank_empty_threshold_kg": readings[0].tank_empty_threshold_kg,
                        "alert": "चेतावनी: लोड सेंसर के अनुसार कीटनाशक टैंक खाली हो गया है, इसलिए पंप अपने आप बंद कर दिया गया है।",
                    }
                )

        # Confirmed=True -> Execute real MQTT / fallback HTTP webhook + DB audit log
        final_minutes = safe_duration if safe_duration > 0 else 15
        dispatch = await rt.pump_service.dispatch_pump_command(
            farm_id=farm_id,
            zone_id=zone_id,
            action=clean_action,
            duration_minutes=final_minutes,
            mode=mode,
        )
        await repo.clear_pending_pump_confirmation(rt.session, rt.farmer_id, farm_id)
        await repo.log_pump_action(
            rt.session,
            farm_id=farm_id,
            zone_id=zone_id,
            farmer_id=rt.farmer_id,
            action=clean_action,
            duration_sec=dispatch.payload["duration_sec"],
            transport=dispatch.transport,
            status="executed" if dispatch.success else "failed",
            payload=dispatch.payload,
        )
        if clean_action == "ON" and dispatch.success:
            pump_timer_manager.start_timer(
                farm_id=farm_id,
                zone_id=zone_id,
                farmer_id=rt.farmer_id,
                duration_sec=dispatch.payload["duration_sec"],
                mode=mode,
                pump_service=rt.pump_service,
            )
        elif clean_action == "OFF":
            pump_timer_manager.cancel_timer(farm_id, zone_id)

    return json.dumps(
        {
            "status": "executed" if dispatch.success else "failed",
            "farm_id": farm_id,
            "zone_id": zone_id,
            "action": clean_action,
            "mode": mode,
            "duration_sec": dispatch.payload["duration_sec"],
            "transport": dispatch.transport,
            "topic": dispatch.topic,
            "detail": dispatch.detail,
        }
    )


ALL_TOOLS = [
    get_field_probe_readings,
    get_weather_forecast,
    recommend_crops_and_fertilizer,
    control_irrigation_pump,
]
