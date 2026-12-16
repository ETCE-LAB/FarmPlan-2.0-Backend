"""Catalog Service gRPC server (stateless; all state lives in PostgreSQL).

Health: the standard gRPC health service reports liveness under "" and readiness under
"farmplan.catalog.v1.CatalogService" (database reachable and schema present). SIGTERM
marks the service NOT_SERVING, stops accepting new RPCs and drains in-flight RPCs for
CATALOG_SHUTDOWN_GRACE_SECONDS before the pool is closed.
"""
from __future__ import annotations

import asyncio
import logging
import signal

from grpc import aio
from catalog.v1 import catalog_pb2_grpc

from . import db
from .config import Settings
from .health import SCHEMA_VERSION, SERVICE_NAME, create_health
from .observability import ACTIVE_VERSION, CATALOG_PLANTS, INDEX_BYTES, READY, configure_logging, log, start_metrics
from .service import CatalogService

logger = logging.getLogger("farmplan_catalog.main")


async def check_ready(pool) -> bool:
    try:
        async with pool.acquire(timeout=2) as conn:
            row = await conn.fetchrow(
                "SELECT (SELECT value FROM catalog_schema_info WHERE key = 'schema_version') AS schema_version, "
                "(SELECT max(seq) FROM catalog_version WHERE status = 'published') AS seq, "
                "(SELECT plant_count FROM catalog_version WHERE status = 'published' ORDER BY seq DESC LIMIT 1) AS plants, "
                "pg_total_relation_size('plant_version') AS gold_bytes", timeout=2)
        if row["schema_version"] != SCHEMA_VERSION:
            return False
        ACTIVE_VERSION.set(row["seq"] or 0)
        CATALOG_PLANTS.set(row["plants"] or 0)
        INDEX_BYTES.set(row["gold_bytes"] or 0)
        db.record_pool_metrics(pool)
        return True
    except Exception:  # noqa: BLE001 - any failure means "not ready"
        return False


async def readiness_loop(pool, diagnostics, settings, stop: asyncio.Event) -> None:
    current = None
    while not stop.is_set():
        metrics_ready = await check_ready(pool)
        report = await diagnostics.report()
        if stop.is_set():
            break
        ready = metrics_ready and report.status == "ok"
        if ready != current:
            READY.set(1 if ready else 0)
            log(logger, logging.INFO if ready else logging.WARNING, "readiness_changed", ready=ready)
            current = ready
        try:
            await asyncio.wait_for(stop.wait(), settings.readiness_interval_seconds)
        except asyncio.TimeoutError:
            pass


async def serve(settings: Settings) -> None:
    start_metrics(settings.metrics_port)
    pool = await db.create_pool(settings, role="service")
    server = aio.server(
        maximum_concurrent_rpcs=settings.max_concurrent_rpcs,
        options=[("grpc.max_receive_message_length", settings.max_receive_message_bytes),
                 ("grpc.max_send_message_length", settings.max_send_message_bytes),
                 ("grpc.keepalive_permit_without_calls", 0)])
    catalog_pb2_grpc.add_CatalogServiceServicer_to_server(CatalogService(pool, settings), server)
    diagnostics = create_health(pool)
    diagnostics.register(server)
    server.add_insecure_port(f"[::]:{settings.grpc_port}")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    readiness = None
    try:
        await server.start()
        log(logger, logging.INFO, "server_started", port=settings.grpc_port, env=settings.app_env)
        readiness = asyncio.create_task(readiness_loop(pool, diagnostics, settings, stop))
        await stop.wait()
    finally:
        stop.set()
        await diagnostics.shutdown()
        READY.set(0)
        if readiness is not None:
            readiness.cancel()
            await asyncio.gather(readiness, return_exceptions=True)
        log(logger, logging.INFO, "server_stopping", grace_seconds=settings.shutdown_grace_seconds)
        try:
            await server.stop(grace=settings.shutdown_grace_seconds)
        finally:
            await pool.close()
        log(logger, logging.INFO, "server_stopped")


def main() -> None:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
