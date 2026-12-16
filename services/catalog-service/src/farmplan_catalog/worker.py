"""Catalog job worker: executes queued imports and reindex jobs (separate process).

Any number of replicas may run; jobs are claimed with SKIP LOCKED leases. On SIGTERM the
worker finishes the current batch, persists the checkpoint and hands the job back to
the queue so that another replica (or the next start) resumes it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid

from . import db, jobs
from .config import Settings
from .observability import configure_logging, log, start_metrics
from .pipeline import run_job

logger = logging.getLogger("farmplan_catalog.worker")


def worker_identity() -> str:
    return f"{socket.gethostname()[:40]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def run_worker(settings: Settings, once: bool = False, stop_event: asyncio.Event | None = None) -> None:
    stop_event = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    worker_id = worker_identity()
    pool = await db.create_pool(settings, role="worker", min_size=1, max_size=4)
    log(logger, logging.INFO, "worker_started", worker=worker_id)
    try:
        while not stop_event.is_set():
            async with pool.acquire() as conn:
                job = await jobs.claim(conn, worker_id, settings.job_lease_seconds, settings.job_max_attempts)
            if job is None:
                if once:
                    return
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=settings.worker_poll_seconds)
                except asyncio.TimeoutError:
                    pass
                continue
            await run_job(pool, settings, job, worker_id, stop_event)
    finally:
        await pool.close()
        log(logger, logging.INFO, "worker_stopped", worker=worker_id)


def main() -> None:
    settings = Settings.from_env(require_secrets=False)
    configure_logging(settings.log_level)
    start_metrics(int(os.environ.get("CATALOG_WORKER_METRICS_PORT", "9103")))
    asyncio.run(run_worker(settings))


if __name__ == "__main__":
    main()
