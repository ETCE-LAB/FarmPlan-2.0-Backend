"""Analysis diagnostics are bounded, read-only and sanitized."""
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from analysis_support import disposable_pool
from farmplan_analysis.health import PROBE_TIMEOUT, SCHEMA_QUERIES, SCHEMA_VERSION, create_health

pytestmark = pytest.mark.asyncio


def pool_double(version=SCHEMA_VERSION):
    connection = MagicMock(fetchval=AsyncMock(side_effect=lambda sql, **kw: 1 if sql == "SELECT 1" else version),
                           execute=AsyncMock())
    context = MagicMock(__aenter__=AsyncMock(return_value=connection), __aexit__=AsyncMock(return_value=False))
    return MagicMock(acquire=MagicMock(return_value=context)), connection


async def test_probes_are_read_only_and_bounded():
    pool, connection = pool_double()
    report = await create_health(pool).report()
    assert report.status == "ok"
    assert [call.args[0] for call in connection.execute.await_args_list] == list(SCHEMA_QUERIES)
    assert all(query.endswith("LIMIT 0") for query in SCHEMA_QUERIES)
    assert all(call.kwargs == {"timeout": PROBE_TIMEOUT} for call in pool.acquire.call_args_list)


async def test_missing_schema_is_distinct_and_sanitized():
    pool, connection = pool_double(version=None)
    report = await create_health(pool).report()
    assert report.checks["database"].status == "ok" and report.checks["schema"].reason == "check_failed"
    pool, connection = pool_double()
    connection.execute.side_effect = asyncpg.UndefinedTableError("password=secret")
    report = await create_health(pool).report()
    assert report.checks["schema"].reason == "check_failed" and "secret" not in str(report)


async def test_real_migrations_satisfy_schema_probe():
    async with disposable_pool() as pool:
        assert (await create_health(pool).report()).status == "ok"
