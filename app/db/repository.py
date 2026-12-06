"""Async database repository helpers for quotas, probes, farms, and pump logs."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    DailyUsage,
    Farm,
    PendingPumpConfirmation,
    ProbeReading,
    PumpActionLog,
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def get_farm(session: AsyncSession, farm_id: str) -> Farm | None:
    """Fetch a farm by ID."""
    result = await session.execute(select(Farm).where(Farm.id == farm_id))
    return result.scalar_one_or_none()


async def get_latest_probe_readings(
    session: AsyncSession, farm_id: str, zone_id: str | None = None
) -> list[ProbeReading]:
    """Fetch the latest probe reading per zone for a farm (or a specific zone)."""
    stmt = (
        select(ProbeReading)
        .where(ProbeReading.farm_id == farm_id)
        .order_by(desc(ProbeReading.recorded_at), desc(ProbeReading.id))
    )
    if zone_id:
        # Case-insensitive zone matching (e.g., "zone a" or "Zone A")
        all_rows = (await session.execute(stmt)).scalars().all()
        target = zone_id.strip().lower()
        for row in all_rows:
            if row.zone_id.strip().lower() == target:
                return [row]
        return []

    rows = (await session.execute(stmt)).scalars().all()
    latest_by_zone: dict[str, ProbeReading] = {}
    for row in rows:
        key = row.zone_id.strip().lower()
        if key not in latest_by_zone:
            latest_by_zone[key] = row
    return list(latest_by_zone.values())


async def get_daily_usage(
    session: AsyncSession, farmer_id: str, usage_date: date | None = None
) -> DailyUsage | None:
    """Return DailyUsage row for (farmer_id, today) if present."""
    day = usage_date or date.today()
    stmt = select(DailyUsage).where(
        DailyUsage.farmer_id == farmer_id, DailyUsage.usage_date == day
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def is_quota_exceeded(
    session: AsyncSession,
    farmer_id: str,
    daily_limit: int,
    usage_date: date | None = None,
) -> tuple[bool, int]:
    """Check if farmer has reached or exceeded the daily character quota."""
    record = await get_daily_usage(session, farmer_id, usage_date)
    used = record.total_chars if record else 0
    return (used >= daily_limit, used)


async def record_character_usage(
    session: AsyncSession,
    farmer_id: str,
    input_chars: int,
    output_chars: int,
    usage_date: date | None = None,
) -> DailyUsage:
    """Atomically increment daily input_chars, output_chars, and total_chars."""
    day = usage_date or date.today()
    record = await get_daily_usage(session, farmer_id, day)
    if record is None:
        record = DailyUsage(
            farmer_id=farmer_id,
            usage_date=day,
            input_chars=max(0, input_chars),
            output_chars=max(0, output_chars),
            total_chars=max(0, input_chars) + max(0, output_chars),
        )
        session.add(record)
    else:
        record.input_chars += max(0, input_chars)
        record.output_chars += max(0, output_chars)
        record.total_chars = record.input_chars + record.output_chars
    await session.commit()
    await session.refresh(record)
    return record


async def upsert_pending_pump_confirmation(
    session: AsyncSession,
    farmer_id: str,
    farm_id: str,
    zone_id: str,
    action: str,
    duration_minutes: int = 0,
    ttl_seconds: int = 300,
    stage: str = "awaiting_confirm",
    mode: str = "pesticide_spray",
) -> PendingPumpConfirmation:
    """Store or replace a short-lived pending pump confirmation flag."""
    await session.execute(
        delete(PendingPumpConfirmation).where(
            PendingPumpConfirmation.farmer_id == farmer_id,
            PendingPumpConfirmation.farm_id == farm_id,
        )
    )
    now = datetime.now(timezone.utc)
    pending = PendingPumpConfirmation(
        farmer_id=farmer_id,
        farm_id=farm_id,
        zone_id=zone_id,
        action=action,
        duration_minutes=duration_minutes,
        stage=stage,
        mode=mode,
        expires_at=now + timedelta(seconds=ttl_seconds),
    )
    session.add(pending)
    await session.commit()
    await session.refresh(pending)
    return pending


async def advance_pending_pump_to_duration(
    session: AsyncSession,
    farmer_id: str,
    farm_id: str,
    ttl_seconds: int = 300,
) -> PendingPumpConfirmation | None:
    """Transition an active pending pump confirmation from awaiting_confirm -> awaiting_duration."""
    pending = await get_active_pending_pump_confirmation(session, farmer_id, farm_id)
    if pending is None:
        return None
    pending.stage = "awaiting_duration"
    pending.expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
    await session.commit()
    await session.refresh(pending)
    return pending


async def record_load_sensor_reading(
    session: AsyncSession,
    farm_id: str,
    zone_id: str,
    tank_weight_kg: float,
    tank_empty_threshold_kg: float | None = None,
) -> ProbeReading | None:
    """Persist an updated tank weight reading for a zone while keeping latest soil telemetry."""
    readings = await get_latest_probe_readings(session, farm_id, zone_id)
    if not readings:
        return None
    latest = readings[0]
    threshold = (
        float(tank_empty_threshold_kg)
        if tank_empty_threshold_kg is not None
        else float(latest.tank_empty_threshold_kg)
    )
    new_reading = ProbeReading(
        farm_id=latest.farm_id,
        zone_id=latest.zone_id,
        radius_meters=latest.radius_meters,
        soil_type=latest.soil_type,
        nitrogen=latest.nitrogen,
        phosphorus=latest.phosphorus,
        potassium=latest.potassium,
        moisture_pct=latest.moisture_pct,
        ph=latest.ph,
        temperature_c=latest.temperature_c,
        animal_intrusion_detected=latest.animal_intrusion_detected,
        animal_type=latest.animal_type,
        intrusion_alert_at=latest.intrusion_alert_at,
        tank_weight_kg=round(float(tank_weight_kg), 2),
        tank_empty_threshold_kg=round(threshold, 2),
        recorded_at=datetime.now(timezone.utc),
    )
    session.add(new_reading)
    await session.commit()
    await session.refresh(new_reading)
    return new_reading


async def get_active_pending_pump_confirmation(
    session: AsyncSession, farmer_id: str, farm_id: str
) -> PendingPumpConfirmation | None:
    """Retrieve non-expired pending pump confirmation for (farmer_id, farm_id)."""
    stmt = select(PendingPumpConfirmation).where(
        PendingPumpConfirmation.farmer_id == farmer_id,
        PendingPumpConfirmation.farm_id == farm_id,
    )
    pending = (await session.execute(stmt)).scalar_one_or_none()
    if pending is None:
        return None
    if _ensure_utc(pending.expires_at) < datetime.now(timezone.utc):
        await session.delete(pending)
        await session.commit()
        return None
    return pending


async def clear_pending_pump_confirmation(
    session: AsyncSession, farmer_id: str, farm_id: str
) -> None:
    """Delete pending pump confirmation after execution or cancellation."""
    await session.execute(
        delete(PendingPumpConfirmation).where(
            PendingPumpConfirmation.farmer_id == farmer_id,
            PendingPumpConfirmation.farm_id == farm_id,
        )
    )
    await session.commit()


async def log_pump_action(
    session: AsyncSession,
    farm_id: str,
    zone_id: str,
    farmer_id: str,
    action: str,
    duration_sec: int,
    transport: str,
    status: str,
    payload: dict,
) -> PumpActionLog:
    """Persist an audit log entry for every physical pump command."""
    entry = PumpActionLog(
        farm_id=farm_id,
        zone_id=zone_id,
        farmer_id=farmer_id,
        action=action,
        duration_sec=duration_sec,
        transport=transport,
        status=status,
        payload_json=json.dumps(payload),
    )
    session.add(entry)
    await session.commit()
    await session.refresh(entry)
    return entry
