"""Disposable PostgreSQL databases and synthetic Bright Sky payloads (no live calls)."""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

MIGRATIONS = sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql"))
SECRET = "test-internal-auth-secret-0123456789abcdef"


def admin_url() -> str | None:
    return (os.getenv("ANALYSIS_TEST_DATABASE_URL") or os.getenv("FARM_TEST_DATABASE_URL")
            or os.getenv("CATALOG_TEST_DATABASE_URL"))


@asynccontextmanager
async def disposable_pool():
    url = admin_url()
    if not url:
        pytest.skip("ANALYSIS_TEST_DATABASE_URL (or the Catalog/Farm test server) is required")
    name = f"analysis_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(url)
    pool = None
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        pool = await asyncpg.create_pool(urlunsplit(urlsplit(url)._replace(path=f"/{name}")), min_size=1, max_size=6)
        for _ in range(2):  # migrations are repeatable
            async with pool.acquire() as conn, conn.transaction():
                for migration in MIGRATIONS:
                    await conn.execute(migration.read_text())
        yield pool
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


def settings(**overrides):
    from farmplan_analysis.config import Settings
    env = {"APP_ENV": "test", "ANALYSIS_DATABASE_URL": "postgresql://unused", "INTERNAL_AUTH_SECRET": SECRET,
           "WEATHER_REQUEST_INTERVAL_SECONDS": "0"}
    env.update({k: str(v) for k, v in overrides.items()})
    return Settings.from_env(env)


def source(source_id=7003, station="01766", observation_type="historical", distance=16365.0):
    return {"id": source_id, "dwd_station_id": station, "observation_type": observation_type, "lat": 52.13,
            "lon": 7.69, "height": 47.8, "station_name": "Synthetic", "wmo_station_id": "10315",
            "first_record": "2010-01-01T00:00:00+00:00", "last_record": "2026-12-16T23:00:00+00:00",
            "distance": distance}


def hourly(start: datetime, end: datetime, source_id=7003, **values):
    """Synthetic hourly records; `values` may hold constants or callables(timestamp)."""
    defaults = dict(temperature=10.0, precipitation=0.1, sunshine=30.0, solar=0.1, relative_humidity=80,
                    dew_point=6.0, pressure_msl=1013.0, cloud_cover=50, wind_speed=10.0, wind_gust_speed=20.0,
                    wind_direction=270)
    defaults.update(values)
    records, current = [], start
    while current < end:
        record = {"timestamp": current.isoformat(), "source_id": source_id, "condition": "dry", "icon": "cloudy",
                  "visibility": 40000, "wind_gust_direction": 250, "precipitation_probability": None,
                  "precipitation_probability_6h": None}
        for key, value in defaults.items():
            record[key] = value(current) if callable(value) else value
        records.append(record)
        current += timedelta(hours=1)
    return records


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)
