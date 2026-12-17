"""Readiness must fail closed until the import-safety schema is installed."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from farmplan_catalog.main import check_ready


@pytest.mark.asyncio
@pytest.mark.parametrize("version,expected", [(None, False), ("1", False), ("3", False), ("4", True), ("5", False)])
async def test_readiness_requires_the_expected_schema(version, expected):
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={"schema_version": version, "seq": 1, "plants": 10, "gold_bytes": 100})
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=conn)
    context.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = context
    pool.get_size.return_value = 1
    pool.get_idle_size.return_value = 1
    assert await check_ready(pool) is expected


@pytest.mark.asyncio
async def test_readiness_handles_an_unavailable_database():
    pool = MagicMock()
    pool.acquire.side_effect = OSError("synthetic database outage")
    assert not await check_ready(pool)
