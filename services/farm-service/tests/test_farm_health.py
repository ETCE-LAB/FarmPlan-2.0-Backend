"""Farm diagnostics for PostgreSQL and explicitly ephemeral JSON storage."""

import asyncio
import os
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc
from health.v1 import health_pb2 as diagnostics_pb2, health_pb2_grpc as diagnostics_grpc

from farmplan_farm.health import PROBE_TIMEOUT, SCHEMA_QUERIES, SERVICE_NAME, create_health
from farmplan_farm.main import JsonStore

pytestmark = pytest.mark.asyncio


def pool_double():
    connection = MagicMock(fetchval=AsyncMock(return_value=1), execute=AsyncMock())
    context = MagicMock(__aenter__=AsyncMock(return_value=connection), __aexit__=AsyncMock(return_value=False))
    return MagicMock(acquire=MagicMock(return_value=context)), connection, context


async def test_farm_postgres_probes_are_read_only_and_bounded():
    pool, connection, _ = pool_double()
    report = await create_health(pool).report()
    assert report.status == "ok"
    assert dict(report.details) == {"storageBackend": "postgres", "persistent": "true"}
    connection.fetchval.assert_awaited_once_with("SELECT 1", timeout=PROBE_TIMEOUT)
    assert [call.args[0] for call in connection.execute.await_args_list] == list(SCHEMA_QUERIES)
    assert all(query.endswith("LIMIT 0") for query in SCHEMA_QUERIES)
    assert all(call.kwargs == {"timeout": PROBE_TIMEOUT} for call in pool.acquire.call_args_list)


@pytest.mark.parametrize("query", SCHEMA_QUERIES)
async def test_farm_missing_migration_is_distinct_from_database_outage(query):
    pool, connection, _ = pool_double()

    async def execute(sql, **kwargs):
        if sql == query:
            raise asyncpg.UndefinedColumnError("private farm password=secret")

    connection.execute.side_effect = execute
    report = await create_health(pool).report()
    assert report.status == "error" and report.checks["database"].status == "ok"
    assert report.checks["schema"].reason == "check_failed"
    assert "secret" not in str(report) and "private farm" not in str(report)


async def test_farm_database_outage_is_sanitized():
    pool, _, context = pool_double()
    context.__aenter__.side_effect = OSError("postgres://private:secret@host/database")
    report = await create_health(pool).report()
    assert report.status == "error"
    assert all(result.reason == "check_failed" for result in report.checks.values())
    assert "secret" not in str(report)


@pytest.mark.parametrize("stage", ["acquire", "query"])
async def test_farm_probe_timeout_includes_acquisition(stage):
    pool, connection, context = pool_double()

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    if stage == "acquire":
        context.__aenter__.side_effect = stalled
    else:
        connection.fetchval.side_effect = stalled
    report = await asyncio.wait_for(create_health(pool).report(), 1)
    assert report.checks["database"].reason == "timeout"
    if stage == "query":
        assert context.__aexit__.await_count == 2


async def test_farm_json_has_no_database_claim_or_data_scan():
    store = JsonStore()
    store.rows = MagicMock(spec=dict)
    store.fields = MagicMock(spec=dict)
    report = await create_health(store, backend="json").report()
    assert report.status == "ok"
    assert dict(report.details) == {"storageBackend": "json", "persistent": "false"}
    assert set(report.checks) == {"storage", "schema"}
    assert report.checks["storage"].status == "ok" and report.checks["schema"].status == "skipped"
    assert not store.rows.mock_calls and not store.fields.mock_calls
    store.fields = None
    assert (await create_health(store, backend="json").report()).status == "error"


async def test_farm_json_lock_is_bounded_and_cancellation_safe():
    store = JsonStore()
    diagnostics = create_health(store, backend="json")
    async with store.lock:
        report = await asyncio.wait_for(diagnostics.report(), 1)
        assert report.checks["storage"].reason == "timeout"
        task = asyncio.create_task(diagnostics.report())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (await diagnostics.report()).status == "ok"
    assert not store.lock.locked()


@pytest.mark.parametrize("backend", ["postgres", "json"])
async def test_farm_loopback_liveness_live_readiness_and_terminal_shutdown(backend):
    pool, connection, _ = pool_double()
    store = JsonStore() if backend == "json" else pool
    diagnostics = create_health(store, backend=backend)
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
            if backend == "postgres":
                connection.execute.side_effect = asyncpg.UndefinedTableError("password=secret")
            else:
                store.fields = None
            assert (await standard.Check(request)).status == health_pb2.HealthCheckResponse.NOT_SERVING
            assert (await standard.Check(health_pb2.HealthCheckRequest())).status == health_pb2.HealthCheckResponse.SERVING
            report = await detailed.Check(diagnostics_pb2.HealthRequest())
            assert report.status == "error" and "secret" not in str(report)
            connection.execute.side_effect = None
            if backend == "json":
                store.fields = {}
            await diagnostics.shutdown()
            assert (await detailed.Check(diagnostics_pb2.HealthRequest())).status == "error"
            assert (await standard.Check(request)).status == health_pb2.HealthCheckResponse.NOT_SERVING
            assert (await standard.Check(health_pb2.HealthCheckRequest())).status == health_pb2.HealthCheckResponse.NOT_SERVING
    finally:
        await diagnostics.shutdown()
        await server.stop(0)


@pytest.mark.parametrize("backend", ["postgres", "json"])
async def test_farm_serve_shutdown_precedes_cleanup(monkeypatch, backend):
    from farmplan_farm import main

    pool, _, _ = pool_double()
    pool.close = AsyncMock()
    server = MagicMock(start=AsyncMock(), stop=AsyncMock(), wait_for_termination=AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(main, "storage_backend", lambda: backend)
    monkeypatch.setattr(main.asyncpg, "create_pool", AsyncMock(return_value=pool))
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(main.aio, "server", lambda: server)
    diagnostics = None

    def health(store, **kwargs):
        nonlocal diagnostics
        diagnostics = create_health(store, **kwargs)
        return diagnostics

    monkeypatch.setattr(main, "create_health", health)

    async def cleanup(*args, **kwargs):
        assert (await diagnostics.report()).status == "error"

    server.stop.side_effect = cleanup
    pool.close.side_effect = cleanup
    with pytest.raises(asyncio.CancelledError):
        await main.serve()
    server.stop.assert_awaited_once()
    assert pool.close.await_count == (1 if backend == "postgres" else 0)


async def test_farm_real_postgres_requires_all_migrations_and_current_columns():
    admin_url = os.getenv("FARM_TEST_DATABASE_URL") or os.getenv("IDENTITY_TEST_DATABASE_URL") or os.getenv("CATALOG_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("A disposable FARM_TEST_DATABASE_URL or Identity/Catalog test server is required")
    name = f"farm_health_{uuid.uuid4().hex}"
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
        await pool.execute("ALTER TABLE farms RENAME COLUMN owner_id TO missing_owner")
        report = await diagnostics.report()
        assert report.checks["database"].status == "ok"
        assert report.checks["schema"].reason == "check_failed"
        assert "missing_owner" not in str(report)
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
