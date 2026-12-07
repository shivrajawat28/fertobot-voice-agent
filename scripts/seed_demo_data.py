"""Seed realistic Indian farms, multi-zone NPK probe telemetry, and intrusion alerts."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import Farm, ProbeReading
from app.db.session import AsyncSessionLocal, init_db


async def seed_if_empty(session_factory: async_sessionmaker | None = None) -> bool:
    """Seed demo farms and 4-zone probe readings if the database has no farms yet."""
    factory = session_factory or AsyncSessionLocal
    now = datetime.now(timezone.utc)

    async with factory() as session:
        existing_farms = (await session.execute(select(Farm))).scalars().all()
        if existing_farms:
            # Ensure Zone D exists on farm-01 if upgraded from an older 3-zone seed
            has_zone_d = (
                await session.execute(
                    select(ProbeReading).where(
                        ProbeReading.farm_id == "farm-01",
                        ProbeReading.zone_id == "Zone D",
                    )
                )
            ).scalar_one_or_none()
            if has_zone_d is None:
                session.add(
                    ProbeReading(
                        farm_id="farm-01",
                        zone_id="Zone D",
                        radius_meters=30.0,
                        soil_type="Alluvial",
                        nitrogen=250.0,
                        phosphorus=24.0,
                        potassium=185.0,
                        moisture_pct=51.5,
                        ph=7.3,
                        temperature_c=25.5,
                        animal_intrusion_detected=False,
                        animal_type=None,
                        intrusion_alert_at=None,
                        tank_weight_kg=20.0,
                        tank_empty_threshold_kg=2.0,
                        recorded_at=now - timedelta(minutes=1),
                    )
                )
                await session.commit()
            return False

        farms = [
            Farm(
                id="farm-01",
                name="Sharma Krishi Farm",
                farmer_id="farmer-001",
                location_name="Karnal, Haryana",
                latitude=29.6857,
                longitude=76.9905,
            ),
            Farm(
                id="farm-02",
                name="Patil Sheti",
                farmer_id="farmer-002",
                location_name="Nashik, Maharashtra",
                latitude=19.9975,
                longitude=73.7898,
            ),
        ]
        session.add_all(farms)
        await session.commit()

        readings = [
            ProbeReading(
                farm_id="farm-01",
                zone_id="Zone A",
                radius_meters=30.0,
                soil_type="Alluvial",
                nitrogen=245.0,
                phosphorus=22.0,
                potassium=175.0,
                moisture_pct=48.0,
                ph=7.1,
                temperature_c=26.0,
                animal_intrusion_detected=False,
                animal_type=None,
                intrusion_alert_at=None,
                tank_weight_kg=18.5,
                tank_empty_threshold_kg=2.0,
                recorded_at=now - timedelta(minutes=5),
            ),
            ProbeReading(
                farm_id="farm-01",
                zone_id="Zone B",
                radius_meters=30.0,
                soil_type="Alluvial",
                nitrogen=205.0,
                phosphorus=18.0,
                potassium=155.0,
                moisture_pct=24.5,
                ph=7.2,
                temperature_c=26.8,
                animal_intrusion_detected=False,
                animal_type=None,
                intrusion_alert_at=None,
                tank_weight_kg=14.0,
                tank_empty_threshold_kg=2.0,
                recorded_at=now - timedelta(minutes=3),
            ),
            ProbeReading(
                farm_id="farm-01",
                zone_id="Zone C",
                radius_meters=25.0,
                soil_type="Loamy",
                nitrogen=230.0,
                phosphorus=21.0,
                potassium=165.0,
                moisture_pct=46.2,
                ph=6.8,
                temperature_c=24.9,
                animal_intrusion_detected=False,
                animal_type=None,
                intrusion_alert_at=None,
                tank_weight_kg=22.0,
                tank_empty_threshold_kg=2.0,
                recorded_at=now - timedelta(minutes=2),
            ),
            ProbeReading(
                farm_id="farm-01",
                zone_id="Zone D",
                radius_meters=30.0,
                soil_type="Alluvial",
                nitrogen=250.0,
                phosphorus=24.0,
                potassium=185.0,
                moisture_pct=51.5,
                ph=7.3,
                temperature_c=25.5,
                animal_intrusion_detected=False,
                animal_type=None,
                intrusion_alert_at=None,
                tank_weight_kg=20.0,
                tank_empty_threshold_kg=2.0,
                recorded_at=now - timedelta(minutes=1),
            ),
            ProbeReading(
                farm_id="farm-02",
                zone_id="Zone A",
                radius_meters=35.0,
                soil_type="Black",
                nitrogen=175.0,
                phosphorus=19.0,
                potassium=215.0,
                moisture_pct=31.0,
                ph=7.7,
                temperature_c=29.5,
                animal_intrusion_detected=True,
                animal_type="Wild Boar",
                intrusion_alert_at=now - timedelta(minutes=20),
                tank_weight_kg=16.5,
                tank_empty_threshold_kg=2.0,
                recorded_at=now - timedelta(minutes=4),
            ),
            ProbeReading(
                farm_id="farm-02",
                zone_id="Zone B",
                radius_meters=30.0,
                soil_type="Black",
                nitrogen=210.0,
                phosphorus=26.0,
                potassium=230.0,
                moisture_pct=52.0,
                ph=7.3,
                temperature_c=28.1,
                animal_intrusion_detected=False,
                animal_type=None,
                intrusion_alert_at=None,
                tank_weight_kg=19.0,
                tank_empty_threshold_kg=2.0,
                recorded_at=now - timedelta(minutes=1),
            ),
        ]
        session.add_all(readings)
        await session.commit()
        return True


async def seed() -> None:
    await init_db()
    inserted = await seed_if_empty()
    if inserted:
        print("Seeded 2 farms and 6 zone probe readings.")
    else:
        print("Demo farms already exist; ensured 4-zone coverage.")


if __name__ == "__main__":
    asyncio.run(seed())
