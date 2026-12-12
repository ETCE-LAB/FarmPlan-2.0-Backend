"""Identity dependency checks, transport, cancellation and migration coverage."""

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

from farmplan_identity.health import PROBE_TIMEOUT, SCHEMA_QUERIES, SERVICE_NAME, create_health

pytestmark = pytest.mark.asyncio


def pool_double():
    connection = MagicMock(fetchval=AsyncMock(return_value=1), execute=AsyncMock())
    context = MagicMock(__aenter__=AsyncMock(return_value=connection), __aexit__=AsyncMock(return_value=False))
    return MagicMock(acquire=MagicMock(return_value=context)), connection, context


async def test_identity_probes_are_read_only_and_do_not_scan_accounts():
    pool, connection, _ = pool_double()
    report = await create_health(pool).report()
    assert report.status == "ok"
    assert dict(report.details) == {"storageBackend": "postgres", "persistent": "true"}
    assert set(report.checks) == {"database", "schema"}
    connection.fetchval.assert_awaited_once_with("SELECT 1", timeout=PROBE_TIMEOUT)
    assert [call.args[0] for call in connection.execute.await_args_list] == list(SCHEMA_QUERIES)
    assert all(query.endswith("LIMIT 0") for query in SCHEMA_QUERIES)
    assert "token_version, role" in SCHEMA_QUERIES[0]
    assert "public_registration_enabled" in SCHEMA_QUERIES[2]
    assert all(call.kwargs == {"timeout": PROBE_TIMEOUT} for call in pool.acquire.call_args_list)


@pytest.mark.parametrize("query", SCHEMA_QUERIES)
async def test_identity_missing_schema_is_not_database_unreachable(query):
    pool, connection, _ = pool_double()

    async def execute(sql, **kwargs):
        if sql == query:
            raise asyncpg.UndefinedColumnError("private-email@example.test password=secret")

    connection.execute.side_effect = execute
    report = await create_health(pool).report()
    assert report.status == "error"
    assert report.checks["database"].status == "ok"
    assert report.checks["schema"].reason == "check_failed"
    assert "secret" not in str(report) and "private-email" not in str(report)


@pytest.mark.parametrize("failure", ["acquire", "query"])
async def test_identity_database_failure_is_sanitized(failure):
    pool, connection, context = pool_double()
    if failure == "acquire":
        context.__aenter__.side_effect = OSError("postgres://private:secret@host/database")
    else:
        connection.fetchval.side_effect = OSError("postgres://private:secret@host/database")
    report = await create_health(pool).report()
    assert report.status == "error" and report.checks["database"].reason == "check_failed"
    assert "secret" not in str(report)


@pytest.mark.parametrize("stage", ["acquire", "query"])
async def test_identity_deadline_includes_pool_acquisition(stage):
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


async def test_identity_report_cancellation_releases_connections():
    pool, connection, context = pool_double()
    entered = asyncio.Event()

    async def stalled(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    connection.fetchval.side_effect = stalled
    report = asyncio.create_task(create_health(pool).report())
    await entered.wait()
    report.cancel()
    with pytest.raises(asyncio.CancelledError):
        await report
    assert context.__aexit__.await_count == 2


async def test_identity_loopback_live_readiness_and_terminal_shutdown():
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


async def test_identity_serve_marks_shutdown_before_cleanup(monkeypatch):
    from farmplan_identity import main

    pool, _, _ = pool_double()
    pool.close = AsyncMock()
    server = MagicMock(start=AsyncMock(), stop=AsyncMock(), wait_for_termination=AsyncMock(side_effect=asyncio.CancelledError))
    diagnostics = create_health(pool)
    monkeypatch.setattr(main.asyncpg, "create_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(main.aio, "server", lambda: server)
    monkeypatch.setattr(main, "create_health", lambda _: diagnostics)

    async def cleanup(*args, **kwargs):
        assert (await diagnostics.report()).status == "error"

    server.stop.side_effect = cleanup
    pool.close.side_effect = cleanup
    with pytest.raises(asyncio.CancelledError):
        await main.serve()
    server.stop.assert_awaited_once()
    pool.close.assert_awaited_once()


async def test_identity_real_postgres_migrations_and_missing_column():
    admin_url = os.getenv("IDENTITY_TEST_DATABASE_URL") or os.getenv("CATALOG_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("IDENTITY_TEST_DATABASE_URL or CATALOG_TEST_DATABASE_URL is required")
    name = f"identity_health_{uuid.uuid4().hex}"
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
            assert report.status == ("ok" if index == 3 else "error")
        # Only the uniquely created disposable database is modified.
        await pool.execute("ALTER TABLE users RENAME COLUMN role TO missing_role")
        report = await diagnostics.report()
        assert report.checks["database"].status == "ok"
        assert report.checks["schema"].reason == "check_failed"
        assert "missing_role" not in str(report)
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
