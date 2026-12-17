"""Field hardiness zone: outbox events, relay write-back, staleness, quota and backfill."""
import asyncio
import json
import uuid

import grpc
import pytest
from analysis.v1 import analysis_pb2
from farm.v1 import farm_pb2

from farmplan_farm.location import FIELD_LOCATION_CHANGED, prepare_field_hardiness
from farmplan_farm.main import FarmService
from farmplan_farm.outbox_relay import Relay, backfill_hardiness, retry_after_seconds
from test_farm_location_outbox import FIELD, OWNER, SECRET, SQUARE, Context, disposable_pool

MOVED = {"type": "Polygon", "coordinates": [[[7.612, 52.012], [7.615, 52.012], [7.615, 52.015], [7.612, 52.015], [7.612, 52.012]]]}


def test_prepare_keeps_zone_only_for_unchanged_location():
    existing = {"geometry": FIELD, "hardinessZone": "8b", "localHardinessZone": "Z8b", "hardinessZoneStatus": "available"}
    renamed = {"geometry": FIELD, "name": "x"}
    assert prepare_field_hardiness(renamed, existing) is None and renamed["hardinessZone"] == "8b"
    moved = {"geometry": MOVED}
    assert prepare_field_hardiness(moved, existing) == (52.0135, 7.6135)
    assert (moved["hardinessZone"], moved["hardinessZoneStatus"]) == (None, "pending")
    legacy = {"geometry": FIELD}
    assert prepare_field_hardiness(legacy, {"geometry": FIELD}) == (52.0075, 7.6075)


def rpc_error(code, trailing=()):
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(*trailing), "details")


def test_retry_after_is_bounded():
    assert retry_after_seconds(rpc_error(grpc.StatusCode.RESOURCE_EXHAUSTED, [("retry-after-seconds", "120")])) == 120
    assert retry_after_seconds(rpc_error(grpc.StatusCode.RESOURCE_EXHAUSTED, [("retry-after-seconds", "1")])) == 30
    assert retry_after_seconds(rpc_error(grpc.StatusCode.RESOURCE_EXHAUSTED, [("retry-after-seconds", "9999999999")])) == 32 * 86400
    assert retry_after_seconds(rpc_error(grpc.StatusCode.RESOURCE_EXHAUSTED)) == 3600


class Analysis:
    def __init__(self):
        self.zone_calls, self.errors = [], []

    async def EnsureWeatherArchive(self, request, metadata, timeout):
        return analysis_pb2.EnsureWeatherArchiveResponse()

    async def GetHardinessZone(self, request, metadata, timeout):
        self.zone_calls.append((request.latitude, request.longitude))
        if self.errors:
            raise self.errors.pop(0)
        if request.latitude > 60:
            return analysis_pb2.GetHardinessZoneResponse(status="no_coverage")
        zone = "7a" if request.latitude > 52.01 else "8b"
        return analysis_pb2.GetHardinessZoneResponse(status="available", usda_zone=zone, local_zone="Z" + zone)


async def field_events(pool, status=None):
    return await pool.fetch(
        "SELECT * FROM farm_outbox WHERE event_type = $1 AND ($2::text IS NULL OR status = $2) ORDER BY created_at",
        FIELD_LOCATION_CHANGED, status)


async def field(pool, field_id):
    return json.loads(await pool.fetchval("SELECT data FROM fields WHERE id = $1", uuid.UUID(field_id)))


async def _scenario():
    pool, cleanup = await disposable_pool()
    try:
        service = FarmService(pool)
        farm = (await service.CreateFarm(farm_pb2.FarmRequest(owner_id=OWNER, data_json=json.dumps(
            {"name": "Zones", "boundary": SQUARE})), Context())).farm.id

        async def fields(operation, data=None, field_id=""):
            result = await service.Fields(farm_pb2.FieldRequest(
                owner_id=OWNER, farm_id=farm if not field_id else "", field_id=field_id, operation=operation,
                data_json=json.dumps(data)), Context())
            return json.loads(result.data_json)

        created = await fields("create", {"name": "A", "geometry": FIELD})
        assert created["hardinessZoneStatus"] == "pending"
        bulk = await fields("bulk", {"items": [{"name": "B", "geometry": FIELD}, {"name": "C", "geometry": MOVED}]})
        assert len(await field_events(pool)) == 3
        await fields("patch", {"soilPh": 6.0}, created["id"])  # same location: no new lookup
        assert len(await field_events(pool)) == 3

        analysis = Analysis()
        relay = Relay(pool, analysis, SECRET, max_attempts=2)
        # Quota refusal: deferred until the advertised reset, without consuming an attempt.
        analysis.errors = [rpc_error(grpc.StatusCode.RESOURCE_EXHAUSTED, [("retry-after-seconds", "600")])] * 3
        await relay.run_once()
        deferred = await field_events(pool, "pending")
        assert len(deferred) == 3 and all(e["attempts"] == 0 for e in deferred)
        assert all(e["last_error"] == "rpc_resource_exhausted" for e in deferred)
        assert await pool.fetchval("SELECT bool_and(next_attempt_at > now() + interval '9 minutes') FROM farm_outbox "
                                   "WHERE event_type = $1", FIELD_LOCATION_CHANGED)

        # Move Field A while its lookup is pending: the old result must not be written.
        await fields("patch", {"geometry": MOVED}, created["id"])
        await pool.execute("UPDATE farm_outbox SET next_attempt_at = now()")
        await relay.run_once()
        assert not await field_events(pool, "pending")
        a, b, c = await field(pool, created["id"]), await field(pool, bulk["items"][0]["id"]), await field(pool, bulk["items"][1]["id"])
        assert (b["hardinessZone"], b["localHardinessZone"], b["hardinessZoneStatus"]) == ("8b", "Z8b", "available")
        assert (c["hardinessZone"], a["hardinessZone"], a["hardinessZoneStatus"]) == ("7a", "7a", "available")
        assert a["soilPh"] == 6.0  # the relay write-back did not overwrite user data
        # A result for a location the Field no longer has is never written.
        assert not await relay.apply_field_hardiness(uuid.UUID(created["id"]), (52.0075, 7.6075), {"hardinessZone": "8b"})
        assert (await field(pool, created["id"]))["hardinessZone"] == "7a"

        # Permanent failure marks the Field as failed; deletion before delivery is harmless.
        await fields("patch", {"geometry": FIELD}, created["id"])
        analysis.errors = [rpc_error(grpc.StatusCode.INVALID_ARGUMENT)]
        await relay.run_once()
        assert (await field(pool, created["id"]))["hardinessZoneStatus"] == "failed"
        await fields("patch", {"geometry": MOVED}, created["id"])
        await fields("delete", field_id=created["id"])
        await relay.run_once()
        assert not await field_events(pool, "pending")

        # Backfill Fields stored before the feature (no status): queued once, idempotent.
        legacy_id = uuid.uuid4()
        north = {"type": "Polygon", "coordinates": [[[10, 61], [10.01, 61], [10.01, 61.01], [10, 61.01], [10, 61]]]}
        await pool.execute("INSERT INTO fields(id, farm_id, data) VALUES($1, $2, $3::jsonb)", legacy_id, uuid.UUID(farm),
                           json.dumps({"id": str(legacy_id), "farmId": farm, "name": "legacy", "geometry": north}))
        assert await backfill_hardiness(pool) == 1
        assert await backfill_hardiness(pool) == 0
        await relay.run_once()
        legacy = await field(pool, str(legacy_id))
        assert (legacy["hardinessZone"], legacy["hardinessZoneStatus"]) == (None, "unavailable")
    finally:
        await cleanup()


def test_postgres_field_hardiness_flow():
    asyncio.run(_scenario())
