"""Weather archive worker (separate process; any number of replicas).

Claims one grid cell at a time with a SKIP LOCKED lease, fetches the missing months from
Bright Sky in calendar-year chunks (one request per year), aggregates them to UTC months
and stores each chunk together with its checkpoint in one transaction. A crash resumes
at the last checkpoint; repeated delivery upserts identical months (idempotent).
Completed archives are re-claimed after each month ends to append the new month.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid
from datetime import UTC, date, datetime

import asyncpg

from . import repository
from .aggregate import add_months, aggregate_months
from .brightsky import BrightSkyClient, ProviderError
from .config import Settings

logger = logging.getLogger("farmplan_analysis.worker")


def worker_identity() -> str:
    return f"{socket.gethostname()[:40]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def last_complete_month_end(now: datetime | None = None) -> date:
    """Exclusive end: the first day of the current UTC month."""
    now = now or datetime.now(UTC)
    return date(now.year, now.month, 1)


def year_chunks(start: date, end: date):
    """Yield [chunk_start, chunk_end) month ranges, split at calendar years."""
    current = start
    while current < end:
        chunk_end = min(date(current.year + 1, 1, 1), end)
        yield current, chunk_end
        current = chunk_end


def retry_delay(attempt: int) -> float:
    return min(60.0 * 4 ** max(attempt - 1, 0), 6 * 3600.0)


def _utc(value: date) -> datetime:
    return datetime(value.year, value.month, value.day, tzinfo=UTC)


async def process_cell(pool, client: BrightSkyClient, settings: Settings, cell, worker_id: str,
                       stop_event: asyncio.Event, now: datetime | None = None, sleep=asyncio.sleep) -> str:
    cell_id = cell["cell_id"]
    if cell["attempts"] > settings.job_max_attempts:
        async with pool.acquire() as conn:
            await repository.fail(conn, cell_id, worker_id, "attempts_exhausted", True, 0)
        return "failed"
    end = last_complete_month_end(now)
    start = add_months(cell["fetched_through"], 1) if cell["fetched_through"] else cell["archive_start"]
    try:
        first_request = True
        for chunk_start, chunk_end in year_chunks(start, end):
            if stop_event.is_set():
                async with pool.acquire() as conn:
                    await repository.release(conn, cell_id, worker_id)
                return "released"
            if not first_request and settings.request_interval_seconds:
                await sleep(settings.request_interval_seconds)
            first_request = False
            payload = await client.fetch(cell["center_lat"], cell["center_lon"], _utc(chunk_start), _utc(chunk_end))
            months = list(aggregate_months(payload, chunk_start, chunk_end).values())
            async with pool.acquire() as conn:
                stored = await repository.store_chunk(
                    conn, cell_id, worker_id, settings.job_lease_seconds, months, add_months(chunk_end, -1))
            if not stored:
                logger.warning("weather_lease_lost", extra={"cell": cell_id})
                return "lease_lost"
        async with pool.acquire() as conn:
            status = await repository.finish(conn, cell_id, worker_id, end, settings.refresh_delay_days)
        logger.info("weather_archive_finished", extra={"cell": cell_id, "status": status})
        return status or "lease_lost"
    except ProviderError as error:
        permanent = not error.retryable or cell["attempts"] >= settings.job_max_attempts
        code = error.code
    except (asyncpg.PostgresError, OSError):
        permanent, code = cell["attempts"] >= settings.job_max_attempts, "storage_error"
    except Exception:  # noqa: BLE001 - never leave a leased archive without a recorded outcome
        logger.exception("weather_archive_internal_error", extra={"cell": cell_id})
        permanent, code = cell["attempts"] >= settings.job_max_attempts, "internal_error"
    async with pool.acquire() as conn:
        status = await repository.fail(conn, cell_id, worker_id, code, permanent, retry_delay(cell["attempts"]))
    logger.warning("weather_archive_attempt_failed", extra={"cell": cell_id, "code": code, "status": status})
    return status or "lease_lost"


async def run_worker(settings: Settings, once: bool = False, stop_event: asyncio.Event | None = None,
                     client: BrightSkyClient | None = None) -> None:
    stop_event = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    client = client or BrightSkyClient(
        settings.provider_base_url, timeout=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries, max_distance_m=settings.max_distance_m)
    worker_id = worker_identity()
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=2,
                                     server_settings={"application_name": "analysis-weather-worker"})
    logger.info("weather_worker_started", extra={"worker": worker_id})
    try:
        while not stop_event.is_set():
            async with pool.acquire() as conn:
                cell = await repository.claim(conn, worker_id, settings.job_lease_seconds)
            if cell is None:
                if once:
                    return
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=settings.worker_poll_seconds)
                except asyncio.TimeoutError:
                    pass
                continue
            await process_cell(pool, client, settings, cell, worker_id, stop_event)
    finally:
        await pool.close()
        logger.info("weather_worker_stopped", extra={"worker": worker_id})


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run_worker(settings))


if __name__ == "__main__":
    main()
