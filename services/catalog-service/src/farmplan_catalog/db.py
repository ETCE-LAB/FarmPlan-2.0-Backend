"""PostgreSQL access helpers (asyncpg pool, JSON codecs, timed queries)."""
from __future__ import annotations

import json
from decimal import Decimal

import asyncpg

from .observability import DB_LATENCY, POOL_SIZE, Timer


def _default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() and abs(value) < 10 ** 15 else float(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    return str(value)


def dumps(value) -> str:
    return json.dumps(value, default=_default, ensure_ascii=False, separators=(",", ":"))


async def _init_connection(connection):
    for name in ("json", "jsonb"):
        await connection.set_type_codec(name, encoder=dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(settings, role: str = "service", min_size=None, max_size=None) -> asyncpg.Pool:
    server_settings = {"application_name": f"catalog-{role}"}
    if role == "service":
        server_settings["statement_timeout"] = str(settings.statement_timeout_ms)
    return await asyncpg.create_pool(
        settings.database_url,
        min_size=settings.db_pool_min if min_size is None else min_size,
        max_size=settings.db_pool_max if max_size is None else max_size,
        init=_init_connection,
        server_settings=server_settings,
    )


async def connect(settings, role: str = "admin") -> asyncpg.Connection:
    connection = await asyncpg.connect(settings.database_url, server_settings={"application_name": f"catalog-{role}"})
    await _init_connection(connection)
    return connection


def record_pool_metrics(pool: asyncpg.Pool) -> None:
    try:
        size, idle = pool.get_size(), pool.get_idle_size()
    except Exception:  # pool closing
        return
    POOL_SIZE.labels("total").set(size)
    POOL_SIZE.labels("idle").set(idle)
    POOL_SIZE.labels("in_use").set(size - idle)


async def fetch(conn, name: str, sql: str, *args, timeout: float | None = None):
    timer = Timer()
    try:
        return await conn.fetch(sql, *args, timeout=timeout)
    finally:
        DB_LATENCY.labels(name).observe(timer.elapsed)


async def fetchrow(conn, name: str, sql: str, *args, timeout: float | None = None):
    timer = Timer()
    try:
        return await conn.fetchrow(sql, *args, timeout=timeout)
    finally:
        DB_LATENCY.labels(name).observe(timer.elapsed)


async def fetchval(conn, name: str, sql: str, *args, timeout: float | None = None):
    timer = Timer()
    try:
        return await conn.fetchval(sql, *args, timeout=timeout)
    finally:
        DB_LATENCY.labels(name).observe(timer.elapsed)


async def execute(conn, name: str, sql: str, *args, timeout: float | None = None):
    timer = Timer()
    try:
        return await conn.execute(sql, *args, timeout=timeout)
    finally:
        DB_LATENCY.labels(name).observe(timer.elapsed)


async def executemany(conn, name: str, sql: str, args, timeout: float | None = None):
    timer = Timer()
    try:
        return await conn.executemany(sql, args, timeout=timeout)
    finally:
        DB_LATENCY.labels(name).observe(timer.elapsed)
