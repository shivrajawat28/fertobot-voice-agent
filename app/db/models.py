"""SQLAlchemy 2.0 ORM models for Fertobot telemetry, usage quotas, and pump logs."""

from __future__ import annotations

from datetime import date, datetime, timezone
from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Farm(Base):
    """Represents a registered farmer's agricultural field with GPS coordinates."""

    __tablename__ = "farms"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    farmer_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    location_name: Mapped[str] = mapped_column(String(128), nullable=False)
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    readings: Mapped[list[ProbeReading]] = relationship(
        back_populates="farm", cascade="all, delete-orphan"
    )


class ProbeReading(Base):
    """Latest and historical IoT probe measurements per farm zone."""

    __tablename__ = "probe_readings"
    __table_args__ = (
        Index("ix_probe_farm_zone_time", "farm_id", "zone_id", "recorded_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    farm_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("farms.id", ondelete="CASCADE"), nullable=False
    )
    zone_id: Mapped[str] = mapped_column(String(64), nullable=False)
    radius_meters: Mapped[float] = mapped_column(Float, default=25.0)
    soil_type: Mapped[str] = mapped_column(String(64), nullable=False)

    # Soil nutrients (kg/ha) & physical properties
    nitrogen: Mapped[float] = mapped_column(Float, nullable=False)
    phosphorus: Mapped[float] = mapped_column(Float, nullable=False)
    potassium: Mapped[float] = mapped_column(Float, nullable=False)
    moisture_pct: Mapped[float] = mapped_column(Float, nullable=False)
    ph: Mapped[float] = mapped_column(Float, nullable=False)
    temperature_c: Mapped[float] = mapped_column(Float, nullable=False)

    # Camera-based animal intrusion detection
    animal_intrusion_detected: Mapped[bool] = mapped_column(Boolean, default=False)
    animal_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    intrusion_alert_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Pesticide tank load sensor (kg)
    tank_weight_kg: Mapped[float] = mapped_column(Float, default=18.5, nullable=False)
    tank_empty_threshold_kg: Mapped[float] = mapped_column(Float, default=2.0, nullable=False)

    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    farm: Mapped[Farm] = relationship(back_populates="readings")


class PumpActionLog(Base):
    """Immutable audit log of executed irrigation/fertilizer pump commands."""

    __tablename__ = "pump_action_logs"
    __table_args__ = (Index("ix_pump_log_farm_zone", "farm_id", "zone_id", "executed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    farm_id: Mapped[str] = mapped_column(String(64), nullable=False)
    zone_id: Mapped[str] = mapped_column(String(64), nullable=False)
    farmer_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(8), nullable=False)  # ON / OFF
    duration_sec: Mapped[int] = mapped_column(Integer, nullable=False)
    transport: Mapped[str] = mapped_column(String(32), nullable=False)  # mqtt / http_webhook
    status: Mapped[str] = mapped_column(String(32), nullable=False)  # executed / failed
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DailyUsage(Base):
    """Tracks per-farmer daily character quota (input_chars + output_chars <= 1000)."""

    __tablename__ = "daily_usage"
    __table_args__ = (
        UniqueConstraint("farmer_id", "usage_date", name="uq_farmer_usage_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    farmer_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    usage_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    input_chars: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_chars: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_chars: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PendingPumpConfirmation(Base):
    """Lightweight pending confirmation flag for stateless 2-step pump control."""

    __tablename__ = "pending_pump_confirmations"
    __table_args__ = (
        UniqueConstraint("farmer_id", "farm_id", name="uq_pending_farmer_farm"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    farmer_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    farm_id: Mapped[str] = mapped_column(String(64), nullable=False)
    zone_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(8), nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stage: Mapped[str] = mapped_column(String(32), default="awaiting_confirm", nullable=False)
    mode: Mapped[str] = mapped_column(String(32), default="pesticide_spray", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
