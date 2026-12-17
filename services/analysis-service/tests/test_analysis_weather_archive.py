"""Weather archive over real loopback gRPC and disposable PostgreSQL (fake provider)."""
import asyncio
import uuid
from datetime import date, datetime

import grpc
import pytest
from analysis.v1 import analysis_pb2, analysis_pb2_grpc

from analysis_support import SECRET, disposable_pool, hourly, settings, source, utc
from farmplan_analysis import repository
from farmplan_analysis.auth import METADATA_KEY, sign_caller
from farmplan_analysis.brightsky import ProviderError
from farmplan_analysis.service import AnalysisService
from farmplan_analysis.worker import process_cell

pytestmark = pytest.mark.asyncio
USER = str(uuid.UUID(int=7))


def caller(subject="farm-service", typ="service", role="service"):
    return ((METADATA_KEY, sign_caller(SECRET.encode(), subject, typ, role, "farm-service")),)


class FakeProvider:
    """Returns synthetic hourly records per requested range; records every call."""

    def __init__(self, failures=(), empty=False):
        self.calls = []
        self.failures = list(failures)
        self.empty = empty

    async def fetch(self, latitude, longitude, start, end):
        self.calls.append((latitude, longitude, start, end))
        if self.failures:
            raise self.failures.pop(0)
        if self.empty:
            return {"weather": [], "sources": []}
        return {"sources": [source()], "weather": hourly(start, end, temperature=lambda ts: float(ts.month))}


async def grpc_client(pool, **overrides):
    server = grpc.aio.server()
    analysis_pb2_grpc.add_AnalysisServiceServicer_to_server(AnalysisService(pool, settings(**overrides)), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    return server, channel, analysis_pb2_grpc.AnalysisServiceStub(channel)


async def claim(pool, worker="w1"):
    async with pool.acquire() as conn:
        return await repository.claim(conn, worker, 300)


async def test_registration_is_deduplicated_per_cell_and_authorized():
    async with disposable_pool() as pool:
        server, channel, stub = await grpc_client(pool)
        try:
            first = await stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=52.0, longitude=7.6),
                                                    metadata=caller(), timeout=5)
            nearby = await stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=52.2, longitude=7.7),
                                                     metadata=caller(), timeout=5)
            other = await stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=48.1, longitude=11.5),
                                                    metadata=caller(), timeout=5)
            assert first.created and not nearby.created and other.created
            assert first.archive.cell_id == nearby.archive.cell_id != other.archive.cell_id
            assert first.archive.status == "pending" and first.archive.first_month == "2010-01-01"
            assert "Deutscher Wetterdienst" in first.archive.attribution
            assert await pool.fetchval("SELECT count(*) FROM weather_cell") == 2
            # No Farm, owner or exact coordinate is stored, only the cell centre.
            assert await pool.fetchval("SELECT count(*) FROM weather_cell WHERE center_lat = 52.0") == 0

            request = analysis_pb2.EnsureWeatherArchiveRequest(latitude=52.0, longitude=7.6)
            for metadata, code in [((), grpc.StatusCode.UNAUTHENTICATED),
                                   (((METADATA_KEY, "v1.forged.signature"),), grpc.StatusCode.UNAUTHENTICATED),
                                   (caller(USER, "user", "user"), grpc.StatusCode.PERMISSION_DENIED),
                                   (caller(USER, "guest", "guest"), grpc.StatusCode.PERMISSION_DENIED),
                                   (caller("catalog-service"), grpc.StatusCode.PERMISSION_DENIED)]:
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await stub.EnsureWeatherArchive(request, metadata=metadata, timeout=5)
                assert error.value.code() == code
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=91, longitude=0),
                                                metadata=caller(), timeout=5)
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
        finally:
            await channel.close()
            await server.stop(0)


async def test_concurrent_registrations_create_exactly_one_archive():
    async with disposable_pool() as pool:
        server, channel, stub = await grpc_client(pool)
        try:
            responses = await asyncio.gather(*[
                stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=52.0 + i / 100, longitude=7.6),
                                          metadata=caller(), timeout=5) for i in range(8)])
            assert sum(r.created for r in responses) == 1
            assert await pool.fetchval("SELECT count(*) FROM weather_cell") == 1
        finally:
            await channel.close()
            await server.stop(0)


async def test_worker_fetches_once_per_year_resumes_and_refreshes_monthly():
    async with disposable_pool() as pool:
        server, channel, stub = await grpc_client(pool)
        try:
            await stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=52.0, longitude=7.6),
                                            metadata=caller(), timeout=5)
            provider = FakeProvider()
            cell = await claim(pool)
            status = await process_cell(pool, provider, settings(), cell, "w1", asyncio.Event(),
                                        now=datetime(2012, 3, 15))
            assert status == "complete"
            assert [(c[2], c[3]) for c in provider.calls] == [
                (utc(2010, 1, 1), utc(2011, 1, 1)), (utc(2011, 1, 1), utc(2012, 1, 1)), (utc(2012, 1, 1), utc(2012, 3, 1))]
            assert all((c[0], c[1]) == (52.125, 7.625) for c in provider.calls)
            row = await pool.fetchrow("SELECT * FROM weather_cell")
            assert row["fetched_through"] == date(2012, 2, 1) and row["provider_requests"] == 3
            assert row["next_attempt_at"] == utc(2012, 4, 4) and row["attempts"] == 0
            assert await pool.fetchval("SELECT count(*) FROM weather_month") == 26
            # The test clock is 2012 while PostgreSQL's now() is real time; move the scheduled
            # refresh into the real future. A second Farm in the same cell causes no refetch.
            await pool.execute("UPDATE weather_cell SET next_attempt_at = now() + interval '20 days'")
            again = await stub.EnsureWeatherArchive(analysis_pb2.EnsureWeatherArchiveRequest(latitude=52.05, longitude=7.7),
                                                    metadata=caller(), timeout=5)
            assert not again.created and again.archive.status == "complete"
            assert await claim(pool) is None and len(provider.calls) == 3

            # Monthly refresh appends only the newly completed months.
            await pool.execute("UPDATE weather_cell SET next_attempt_at = now() - interval '1 second'")
            provider.calls.clear()
            cell = await claim(pool)
            assert await process_cell(pool, provider, settings(), cell, "w1", asyncio.Event(),
                                      now=datetime(2012, 5, 10)) == "complete"
            assert [(c[2], c[3]) for c in provider.calls] == [(utc(2012, 3, 1), utc(2012, 5, 1))]
            assert await pool.fetchval("SELECT count(*) FROM weather_month") == 28

            response = await stub.GetMonthlyWeather(
                analysis_pb2.GetMonthlyWeatherRequest(latitude=52.1, longitude=7.7, from_month="2012-03", to_month="2012-04"),
                metadata=caller(USER, "user", "user"), timeout=5)
            assert response.archive.status == "complete" and response.archive.fetched_through == "2012-04-01"
            assert [m.month for m in response.months] == ["2012-03", "2012-04"]
            march = response.months[0]
            assert march.temperature_mean_c == 3.0 and march.coverage["temperature"] == 744
            assert march.hours_in_month == 744 and list(march.dwd_station_ids) == ["01766"]
            assert march.HasField("sunshine_hours") and march.frost_days == 0
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await stub.GetMonthlyWeather(analysis_pb2.GetMonthlyWeatherRequest(latitude=52.1, longitude=7.7),
                                             metadata=caller(USER, "guest", "guest"), timeout=5)
            assert error.value.code() == grpc.StatusCode.PERMISSION_DENIED
            for bounds in (("2012-3", ""), ("2012-05", "2012-04")):
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await stub.GetMonthlyWeather(analysis_pb2.GetMonthlyWeatherRequest(
                        latitude=52.1, longitude=7.7, from_month=bounds[0], to_month=bounds[1]), metadata=caller(), timeout=5)
                assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            empty = await stub.GetMonthlyWeather(analysis_pb2.GetMonthlyWeatherRequest(latitude=10, longitude=10),
                                                 metadata=caller(), timeout=5)
            assert not empty.HasField("archive") and not empty.months
        finally:
            await channel.close()
            await server.stop(0)


async def test_crash_resumes_from_checkpoint_and_lost_lease_stops_writes():
    async with disposable_pool() as pool:
        async with pool.acquire() as conn:
            from farmplan_analysis.grid import cell_for
            await repository.ensure_cell(conn, cell_for(52, 7.6), date(2010, 1, 1), 3600)
        class CrashAfterFirstYear(FakeProvider):
            async def fetch(self, *args):
                if len(self.calls) == 1:
                    self.calls.append(args)
                    raise asyncio.CancelledError  # simulated process death mid-run
                return await super().fetch(*args)

        provider = CrashAfterFirstYear()
        cell = await claim(pool, "dead-worker")
        with pytest.raises(asyncio.CancelledError):
            await process_cell(pool, provider, settings(), cell, "dead-worker", asyncio.Event(), now=datetime(2011, 6, 1))
        assert await pool.fetchval("SELECT fetched_through FROM weather_cell") == date(2010, 12, 1)
        assert await claim(pool, "w2") is None  # lease still held
        await pool.execute("UPDATE weather_cell SET lease_expires_at = now() - interval '1 second'")
        cell = await claim(pool, "w2")
        assert cell["attempts"] == 2
        provider = FakeProvider()
        assert await process_cell(pool, provider, settings(), cell, "w2", asyncio.Event(), now=datetime(2011, 6, 1)) == "complete"
        assert [(c[2], c[3]) for c in provider.calls] == [(utc(2011, 1, 1), utc(2011, 6, 1))]
        assert await pool.fetchval("SELECT count(*) FROM weather_month") == 17
        # A worker whose lease was taken over cannot write or finish.
        async with pool.acquire() as conn:
            assert not await repository.store_chunk(conn, cell["cell_id"], "dead-worker", 300, [], date(2011, 5, 1))
            assert await repository.finish(conn, cell["cell_id"], "dead-worker", date(2011, 6, 1), 3) is None


async def test_failures_are_bounded_visible_and_requeued_by_new_registration():
    async with disposable_pool() as pool:
        from farmplan_analysis.grid import cell_for
        cell_def = cell_for(52, 7.6)
        async with pool.acquire() as conn:
            await repository.ensure_cell(conn, cell_def, date(2010, 1, 1), 3600)
        current = settings(WEATHER_JOB_MAX_ATTEMPTS=2)
        provider = FakeProvider(failures=[ProviderError("provider_unavailable", True)] * 2)
        cell = await claim(pool)
        assert await process_cell(pool, provider, current, cell, "w1", asyncio.Event(), now=datetime(2010, 3, 1)) == "pending"
        row = await pool.fetchrow("SELECT * FROM weather_cell")
        assert row["last_error"] == "provider_unavailable" and row["attempts"] == 1 and row["lease_owner"] is None
        assert row["next_attempt_at"] > datetime.now(row["next_attempt_at"].tzinfo)
        await pool.execute("UPDATE weather_cell SET next_attempt_at = now()")
        cell = await claim(pool)
        assert await process_cell(pool, provider, current, cell, "w1", asyncio.Event(), now=datetime(2010, 3, 1)) == "failed"
        assert await claim(pool) is None
        async with pool.acquire() as conn:
            assert (await repository.ensure_cell(conn, cell_def, date(2010, 1, 1), 3600))["status"] == "failed"  # cooldown
            await conn.execute("UPDATE weather_cell SET updated_at = now() - interval '2 hours'")
            again = await repository.ensure_cell(conn, cell_def, date(2010, 1, 1), 3600)
        assert again["status"] == "pending" and again["attempts"] == 0 and not again["created"]

        provider = FakeProvider(failures=[ProviderError("provider_rejected", False)])
        cell = await claim(pool)
        assert await process_cell(pool, provider, current, cell, "w1", asyncio.Event(), now=datetime(2010, 3, 1)) == "failed"


async def test_no_station_in_range_is_no_coverage_and_shutdown_releases_without_attempt():
    async with disposable_pool() as pool:
        from farmplan_analysis.grid import cell_for
        async with pool.acquire() as conn:
            await repository.ensure_cell(conn, cell_for(0, -30), date(2010, 1, 1), 3600)
            await repository.ensure_cell(conn, cell_for(52, 7.6), date(2010, 1, 1), 3600)
        empty = FakeProvider(empty=True)
        first = await claim(pool, "a")
        second = await claim(pool, "b")
        assert first["cell_id"] != second["cell_id"]  # SKIP LOCKED: no double claim
        ocean = first if first["center_lat"] < 1 else second
        land = second if ocean is first else first
        assert await process_cell(pool, empty, settings(), ocean, ocean["lease_owner"], asyncio.Event(),
                                  now=datetime(2011, 2, 1)) == "no_coverage"
        stop = asyncio.Event()
        stop.set()
        assert await process_cell(pool, FakeProvider(), settings(), land, land["lease_owner"], stop,
                                  now=datetime(2011, 2, 1)) == "released"
        row = await pool.fetchrow("SELECT status, attempts FROM weather_cell WHERE cell_id = $1", land["cell_id"])
        assert (row["status"], row["attempts"]) == ("pending", 0)
        assert await pool.fetchval("SELECT status FROM weather_cell WHERE cell_id = $1", ocean["cell_id"]) == "no_coverage"
