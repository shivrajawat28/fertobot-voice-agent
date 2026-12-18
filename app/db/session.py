"""Async SQLAlchemy engine and session management."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.db.models import Base


def normalize_database_url(raw_url: str | None) -> str:
    """Normalize Render/Postgres URLs to asyncpg and fall back to local SQLite if empty."""
    url = (raw_url or "").strip()
    if not url:
        return "sqlite+aiosqlite:///./fertobot.db"
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    return url


def build_engine(database_url: str | None = None) -> AsyncEngine:
    """Create an async SQLAlchemy engine for PostgreSQL (asyncpg) or SQLite (tests)."""
    url = normalize_database_url(database_url or get_settings().database_url)
    kwargs: dict = {"echo": False, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs = {"echo": False}
    return create_async_engine(url, **kwargs)


engine: AsyncEngine = build_engine()
AsyncSessionLocal = async_sessionmaker(
    bind=engine, class_=AsyncSession, expire_on_commit=False
)


async def _ensure_sqlite_columns(conn) -> None:
    """Safely add newly introduced columns when upgrading an existing SQLite DB."""
    migrations = {
        "probe_readings": [
            ("tank_weight_kg", "FLOAT NOT NULL DEFAULT 18.5"),
            ("tank_empty_threshold_kg", "FLOAT NOT NULL DEFAULT 2.0"),
        ],
        "pending_pump_confirmations": [
            ("stage", "VARCHAR(32) NOT NULL DEFAULT 'awaiting_confirm'"),
            ("mode", "VARCHAR(32) NOT NULL DEFAULT 'pesticide_spray'"),
        ],
    }
    for table, cols in migrations.items():
        res = await conn.execute(text(f"PRAGMA table_info({table})"))
        existing = {row[1] for row in res.fetchall()}
        for col_name, col_def in cols:
            if col_name not in existing:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}"))


async def init_db(target_engine: AsyncEngine | None = None) -> None:
    """Create tables if they do not yet exist and apply lightweight column migrations."""
    eng = target_engine or engine
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if str(eng.url).startswith("sqlite"):
            await _ensure_sqlite_columns(conn)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an AsyncSession."""
    async with AsyncSessionLocal() as session:
        yield session
