"""Analysis-owned weather archive persistence (asyncpg). No other service's tables."""
from __future__ import annotations

import json
from datetime import date

from .aggregate import add_months
from .grid import Cell

MONTH_COLUMNS = (
    "hours_in_month", "coverage", "temperature_mean_c", "temperature_min_c", "temperature_max_c",
    "daily_min_mean_c", "daily_max_mean_c", "temperature_days", "frost_days", "ice_days",
    "summer_days", "hot_days", "growing_degree_days_base5", "growing_degree_days_base10",
    "precipitation_mm", "precipitation_days", "precipitation_max_day_mm", "sunshine_hours",
    "solar_kwh_m2", "relative_humidity_mean_pct", "dew_point_mean_c", "pressure_msl_mean_hpa",
    "cloud_cover_mean_pct", "wind_speed_mean_kmh", "wind_gust_max_kmh",
    "wind_direction_prevailing_deg", "dwd_station_ids", "max_station_distance_m",
)


async def ensure_cell(conn, cell: Cell, archive_start: date, failed_cooldown_seconds: int):
    """Idempotent registration. A failed archive is re-queued after a cooldown."""
    return await conn.fetchrow(
        """
        INSERT INTO weather_cell (cell_id, grid_degrees, lat_index, lon_index, center_lat, center_lon, archive_start)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (cell_id) DO UPDATE SET
            last_requested_at = now(),
            status = CASE WHEN weather_cell.status = 'failed'
                           AND weather_cell.updated_at < now() - make_interval(secs => $8)
                          THEN 'pending' ELSE weather_cell.status END,
            attempts = CASE WHEN weather_cell.status = 'failed'
                             AND weather_cell.updated_at < now() - make_interval(secs => $8)
                            THEN 0 ELSE weather_cell.attempts END,
            next_attempt_at = CASE WHEN weather_cell.status = 'failed'
                                    AND weather_cell.updated_at < now() - make_interval(secs => $8)
                                   THEN now() ELSE weather_cell.next_attempt_at END
        RETURNING *, (xmax = 0) AS created
        """,
        cell.cell_id, cell.grid_degrees, cell.lat_index, cell.lon_index, cell.center_lat,
        cell.center_lon, archive_start, float(failed_cooldown_seconds),
    )


async def get_cell(conn, cell_id: str):
    return await conn.fetchrow("SELECT * FROM weather_cell WHERE cell_id = $1", cell_id)


async def list_months(conn, cell_id: str, first: date | None, last: date | None):
    return await conn.fetch(
        """SELECT * FROM weather_month WHERE cell_id = $1
           AND ($2::date IS NULL OR month >= $2) AND ($3::date IS NULL OR month <= $3)
           ORDER BY month""",
        cell_id, first, last,
    )


async def claim(conn, worker_id: str, lease_seconds: int):
    """Claim one due archive (new, retry, monthly refresh, or expired lease)."""
    return await conn.fetchrow(
        """
        UPDATE weather_cell AS c SET
            status = 'running', lease_owner = $1,
            lease_expires_at = now() + make_interval(secs => $2),
            attempts = c.attempts + 1, updated_at = now()
        WHERE c.cell_id = (
            SELECT cell_id FROM weather_cell
            WHERE (status IN ('pending', 'complete') AND next_attempt_at <= now())
               OR (status = 'running' AND lease_expires_at < now())
            ORDER BY next_attempt_at, cell_id
            LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING c.*
        """,
        worker_id, float(lease_seconds),
    )


async def store_chunk(conn, cell_id: str, worker_id: str, lease_seconds: int, months: list[dict],
                      fetched_through: date) -> bool:
    """Upsert months and advance the checkpoint atomically; False if the lease was lost."""
    async with conn.transaction():
        owned = await conn.fetchval(
            """UPDATE weather_cell SET fetched_through = $3, provider_requests = provider_requests + 1,
                   lease_expires_at = now() + make_interval(secs => $4), updated_at = now()
               WHERE cell_id = $1 AND lease_owner = $2 AND status = 'running'
               RETURNING true""",
            cell_id, worker_id, fetched_through, float(lease_seconds),
        )
        if not owned:
            return False
        if months:
            columns = ", ".join(MONTH_COLUMNS)
            placeholders = ", ".join(f"${i + 3}" for i in range(len(MONTH_COLUMNS)))
            updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in MONTH_COLUMNS)
            await conn.executemany(
                f"""INSERT INTO weather_month (cell_id, month, {columns}) VALUES ($1, $2, {placeholders})
                    ON CONFLICT (cell_id, month) DO UPDATE SET {updates}, fetched_at = now()""",
                [(cell_id, m["month"], *[json.dumps(m[c]) if c == "coverage" else m[c] for c in MONTH_COLUMNS])
                 for m in months],
            )
        return True


async def finish(conn, cell_id: str, worker_id: str, end_month: date, refresh_delay_days: int) -> str | None:
    """Mark complete (or no_coverage) and schedule the next monthly refresh."""
    return await conn.fetchval(
        """
        UPDATE weather_cell SET
            status = CASE WHEN EXISTS (SELECT 1 FROM weather_month WHERE cell_id = $1)
                          THEN 'complete' ELSE 'no_coverage' END,
            attempts = 0, last_error = NULL, lease_owner = NULL, lease_expires_at = NULL,
            next_attempt_at = ($3::date + make_interval(days => $4)) AT TIME ZONE 'UTC',
            completed_at = now(), updated_at = now()
        WHERE cell_id = $1 AND lease_owner = $2
        RETURNING status
        """,
        cell_id, worker_id, add_months(end_month, 1), refresh_delay_days,
    )


async def fail(conn, cell_id: str, worker_id: str, code: str, permanent: bool, retry_in_seconds: float):
    return await conn.fetchval(
        """
        UPDATE weather_cell SET
            status = CASE WHEN $4 THEN 'failed' ELSE 'pending' END,
            last_error = $3, lease_owner = NULL, lease_expires_at = NULL,
            next_attempt_at = now() + make_interval(secs => $5), updated_at = now()
        WHERE cell_id = $1 AND lease_owner = $2
        RETURNING status
        """,
        cell_id, worker_id, code, permanent, float(retry_in_seconds),
    )


async def release(conn, cell_id: str, worker_id: str) -> None:
    """Graceful shutdown: hand the archive back without counting an attempt."""
    await conn.execute(
        """UPDATE weather_cell SET status = 'pending', attempts = GREATEST(attempts - 1, 0),
               lease_owner = NULL, lease_expires_at = NULL, next_attempt_at = now(), updated_at = now()
           WHERE cell_id = $1 AND lease_owner = $2""",
        cell_id, worker_id,
    )


# ----- hardiness zone cache -----

async def get_hardiness(conn, cell_id: str):
    return await conn.fetchrow("SELECT * FROM hardiness_zone_cell WHERE cell_id = $1", cell_id)


async def store_hardiness(conn, cell: Cell, usda_zone: str | None, local_zone: str | None, provider: str):
    return await conn.fetchrow(
        """
        INSERT INTO hardiness_zone_cell (cell_id, grid_degrees, lat_index, lon_index, center_lat, center_lon,
                                         provider, status, usda_zone, local_zone)
        VALUES ($1, $2, $3, $4, $5, $6, $7, CASE WHEN $8::text IS NULL THEN 'no_coverage' ELSE 'available' END, $8, $9)
        ON CONFLICT (cell_id) DO UPDATE SET cell_id = EXCLUDED.cell_id
        RETURNING *
        """,
        cell.cell_id, cell.grid_degrees, cell.lat_index, cell.lon_index, cell.center_lat, cell.center_lon,
        provider, usda_zone, local_zone,
    )


async def quota_blocked_until(conn, provider: str):
    return await conn.fetchval(
        "SELECT blocked_until FROM provider_quota WHERE provider = $1 AND blocked_until > now()", provider)


async def block_provider(conn, provider: str, until) -> None:
    await conn.execute(
        """INSERT INTO provider_quota (provider, blocked_until) VALUES ($1, $2)
           ON CONFLICT (provider) DO UPDATE SET blocked_until = GREATEST(provider_quota.blocked_until, EXCLUDED.blocked_until),
               updated_at = now()""",
        provider, until)
