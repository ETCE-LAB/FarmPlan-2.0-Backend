"""Diagnostic readiness is live, bounded, and independent of private metrics."""

import asyncio
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc
from health.v1 import health_pb2 as diagnostics_pb2, health_pb2_grpc as diagnostics_grpc

from farmplan_catalog import main
from farmplan_catalog.health import PROBE_TIMEOUT, SCHEMA_QUERIES, SERVICE_NAME, create_health

pytestmark = pytest.mark.asyncio


def pool_double(version="4"):
    async def fetchval(query, **kwargs):
        return 1 if query == "SELECT 1" else version

    connection = MagicMock(fetchval=AsyncMock(side_effect=fetchval), execute=AsyncMock())
    context = MagicMock(__aenter__=AsyncMock(return_value=connection), __aexit__=AsyncMock(return_value=False))
    return MagicMock(acquire=MagicMock(return_value=context)), connection, context


async def test_catalog_health_is_bounded_and_exposes_no_counts():
    pool, connection, _ = pool_double()
    report = await create_health(pool).report()
    assert report.status == "ok"
    assert dict(report.details) == {"storageBackend": "postgres", "persistent": "true"}
    assert set(report.checks) == {"database", "schema"}
    assert [call.args[0] for call in connection.execute.await_args_list] == list(SCHEMA_QUERIES)
    queries = [call.args[0] for call in connection.fetchval.await_args_list]
    assert "SELECT 1" in queries
    assert all("count(" not in query.lower() and "pg_total_relation_size" not in query for query in queries)
    assert all(query.endswith("LIMIT 0") for query in SCHEMA_QUERIES)
    assert all(call.kwargs == {"timeout": PROBE_TIMEOUT} for call in pool.acquire.call_args_list)
    assert "plants" not in str(report) and "users" not in str(report)


@pytest.mark.parametrize("version", [None, "1", "2", "3", "5"])
async def test_catalog_diagnostics_require_exact_schema_marker(version):
    pool, _, _ = pool_double(version)
    report = await create_health(pool).report()
    assert report.status == "error" and report.checks["database"].status == "ok"
    assert report.checks["schema"].reason == "check_failed"


@pytest.mark.parametrize("query", SCHEMA_QUERIES)
async def test_catalog_marker_alone_does_not_hide_missing_tables_or_columns(query):
    pool, connection, _ = pool_double()

    async def execute(sql, **kwargs):
        if sql == query:
            raise asyncpg.UndefinedColumnError("private plant password=secret")

    connection.execute.side_effect = execute
    report = await create_health(pool).report()
    assert report.status == "error" and report.checks["database"].status == "ok"
    assert report.checks["schema"].reason == "check_failed"
    assert "secret" not in str(report) and "private plant" not in str(report)


async def test_catalog_database_outage_is_sanitized():
    pool, _, context = pool_double()
    context.__aenter__.side_effect = OSError("postgres://private:secret@host/database")
    report = await create_health(pool).report()
    assert report.status == "error"
    assert all(result.reason == "check_failed" for result in report.checks.values())
    assert "secret" not in str(report)


@pytest.mark.parametrize("stage", ["acquire", "query"])
async def test_catalog_deadline_includes_acquisition_and_releases_connections(stage):
    pool, connection, context = pool_double()

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    if stage == "acquire":
        context.__aenter__.side_effect = stalled
    else:
        connection.fetchval.side_effect = stalled
    report = await asyncio.wait_for(create_health(pool).report(), 1)
    assert all(result.reason == "timeout" for result in report.checks.values())
    if stage == "query":
        assert context.__aexit__.await_count == 2


async def test_catalog_loopback_live_readiness_and_terminal_shutdown():
    pool, connection, _ = pool_double()
    diagnostics = create_health(pool)
    server = grpc.aio.server()
    diagnostics.register(server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            standard = health_pb2_grpc.HealthStub(channel)
            detailed = diagnostics_grpc.DiagnosticsServiceStub(channel)
            request = health_pb2.HealthCheckRequest(service=SERVICE_NAME)
            assert (await standard.Check(request)).status == health_pb2.HealthCheckResponse.SERVING
            connection.execute.side_effect = asyncpg.UndefinedTableError("password=secret")
            assert (await standard.Check(request)).status == health_pb2.HealthCheckResponse.NOT_SERVING
            assert (await standard.Check(health_pb2.HealthCheckRequest())).status == health_pb2.HealthCheckResponse.SERVING
            report = await detailed.Check(diagnostics_pb2.HealthRequest())
            assert report.status == "error" and "secret" not in str(report)
            connection.execute.side_effect = None
            await diagnostics.shutdown()
            assert (await detailed.Check(diagnostics_pb2.HealthRequest())).status == "error"
            assert (await standard.Check(request)).status == health_pb2.HealthCheckResponse.NOT_SERVING
            assert (await standard.Check(health_pb2.HealthCheckRequest())).status == health_pb2.HealthCheckResponse.NOT_SERVING
    finally:
        await diagnostics.shutdown()
        await server.stop(0)


async def test_catalog_metrics_loop_preserved_without_health_setter(monkeypatch):
    pool, _, _ = pool_double()
    diagnostics = create_health(pool)
    stop = asyncio.Event()
    settings = SimpleNamespace(readiness_interval_seconds=0.01)
    observed = asyncio.Event()
    gauge = MagicMock()
    gauge.set.side_effect = lambda value: observed.set()
    monkeypatch.setattr(main, "READY", gauge)
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "check_ready", check)
    task = asyncio.create_task(main.readiness_loop(pool, diagnostics, settings, stop))
    try:
        await asyncio.wait_for(observed.wait(), 1)
        gauge.set.assert_called_with(1)
        check.assert_awaited()
        stop.set()
        await diagnostics.shutdown()
        await asyncio.wait_for(task, 1)
        assert (await diagnostics.report()).status == "error"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_catalog_stop_during_poll_cannot_revive_readiness_metric(monkeypatch):
    pool, _, _ = pool_double()
    diagnostics = create_health(pool)
    stop = asyncio.Event()
    gauge = MagicMock()
    monkeypatch.setattr(main, "READY", gauge)

    async def stopping_poll(_):
        stop.set()
        await diagnostics.shutdown()
        return True

    monkeypatch.setattr(main, "check_ready", stopping_poll)
    await main.readiness_loop(pool, diagnostics, SimpleNamespace(readiness_interval_seconds=0.01), stop)
    gauge.set.assert_not_called()
    assert (await diagnostics.report()).status == "error"


async def test_catalog_serve_cancellation_shuts_down_before_cleanup(monkeypatch):
    pool, _, _ = pool_double()
    pool.close = AsyncMock()
    diagnostics = create_health(pool)
    started = asyncio.Event()
    server = MagicMock(start=AsyncMock(side_effect=started.set), stop=AsyncMock())
    monkeypatch.setattr(main, "start_metrics", lambda _: None)
    monkeypatch.setattr(main.db, "create_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(main.aio, "server", lambda **kwargs: server)
    monkeypatch.setattr(main, "CatalogService", MagicMock())
    monkeypatch.setattr(main, "create_health", lambda _: diagnostics)
    monkeypatch.setattr(main.asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)
    settings = SimpleNamespace(metrics_port=0, max_concurrent_rpcs=10, max_receive_message_bytes=1000,
                               max_send_message_bytes=1000, grpc_port=0, app_env="test",
                               shutdown_grace_seconds=0, readiness_interval_seconds=1)

    async def cleanup(*args, **kwargs):
        assert (await diagnostics.report()).status == "error"

    server.stop.side_effect = cleanup
    pool.close.side_effect = cleanup
    task = asyncio.create_task(main.serve(settings))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    server.stop.assert_awaited_once()
    pool.close.assert_awaited_once()


async def test_catalog_real_postgres_schema_version_and_current_tables():
    admin_url = os.getenv("CATALOG_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("CATALOG_TEST_DATABASE_URL is required")
    name = f"catalog_health_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(admin_url)
    pool = None
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        url = urlunsplit(urlsplit(admin_url)._replace(path=f"/{name}"))
        pool = await asyncpg.create_pool(url, min_size=1, max_size=3)
        diagnostics = create_health(pool)
        migrations = sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql"))
        for index, migration in enumerate(migrations):
            await pool.execute(migration.read_text())
            report = await diagnostics.report()
            assert report.checks["database"].status == "ok"
            assert report.status == ("ok" if index == len(migrations) - 1 else "error")
        await pool.execute("ALTER TABLE catalog_import_stage RENAME COLUMN payload TO missing_payload")
        report = await diagnostics.report()
        assert report.checks["database"].status == "ok"
        assert report.checks["schema"].reason == "check_failed"
        assert "missing_payload" not in str(report)
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
