"""Computed Farm location, transactional outbox and relay delivery."""
import asyncio
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import grpc
import pytest
from farm.v1 import farm_pb2, farm_pb2_grpc

from farmplan_farm.caller_context import METADATA_KEY, service_metadata
from farmplan_farm.geometry import location
from farmplan_farm.location import LOCATION_CHANGED
from farmplan_farm.main import FarmService, JsonStore
from farmplan_farm.outbox_relay import Relay

OWNER = "9a62eedd-7c33-4c4b-b9dc-99b4c7b7e8d4"
SECRET = b"test-internal-auth-secret-0123456789abcdef"
SQUARE = {"type": "Polygon", "coordinates": [[[7.6, 52.0], [7.62, 52.0], [7.62, 52.02], [7.6, 52.02], [7.6, 52.0]]]}
FIELD = {"type": "Polygon", "coordinates": [[[7.605, 52.005], [7.61, 52.005], [7.61, 52.01], [7.605, 52.01], [7.605, 52.005]]]}
# U shape: the centroid lies in the notch, outside the polygon.
U_SHAPE = {"type": "Polygon", "coordinates": [[[0, 0], [3, 0], [3, 3], [2, 3], [2, 1], [1, 1], [1, 3], [0, 3], [0, 0]]]}


def test_location_is_lat_lon_from_boundary_or_fields_and_always_inside():
    assert location(SQUARE) == (52.01, 7.61)
    assert location(None, [FIELD]) == (52.0075, 7.6075)
    assert location(SQUARE, [FIELD]) == (52.01, 7.61)  # boundary wins
    lat, lon = location(U_SHAPE)
    from shapely.geometry import Point, shape
    assert shape(U_SHAPE).covers(Point(lon, lat))
    assert location(None, []) is None and location(None) is None


def test_service_metadata_is_a_short_lived_service_context():
    import base64
    key, token = service_metadata(SECRET, now=1000)[0]
    assert key == METADATA_KEY
    body = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert claims == {"sub": "farm-service", "typ": "service", "role": "service", "svc": "farm-service",
                      "aud": "farmplan-internal", "iat": 1000, "exp": 1060}


async def _json_scenario():
    store = JsonStore()
    server = grpc.aio.server()
    farm_pb2_grpc.add_FarmServiceServicer_to_server(FarmService(store), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            client = farm_pb2_grpc.FarmServiceStub(channel)
            created = await client.CreateFarm(farm_pb2.FarmRequest(owner_id=OWNER, data_json=json.dumps(
                {"name": "Weather farm", "boundary": SQUARE})), timeout=5)
            farm_id = created.farm.id

            def farm_events():
                return [e for e in store.outbox if e["event_type"] == LOCATION_CHANGED]
            assert [e["payload"] for e in farm_events()] == [{"latitude": 52.01, "longitude": 7.61}]
            assert store.outbox[0]["event_type"] == LOCATION_CHANGED and str(store.outbox[0]["aggregate_id"]) == farm_id
            # Unrelated or identical changes emit nothing.
            await client.UpdateFarm(farm_pb2.UpdateFarmRequest(owner_id=OWNER, farm_id=farm_id, data_json='{"notes":"x"}'), timeout=5)
            await client.UpdateFarm(farm_pb2.UpdateFarmRequest(owner_id=OWNER, farm_id=farm_id, data_json=json.dumps({"boundary": SQUARE})), timeout=5)
            assert len(farm_events()) == 1
            # Farm without boundary: location follows its independent Fields.
            bare = await client.CreateFarm(farm_pb2.FarmRequest(owner_id=OWNER, data_json='{"name":"No boundary"}'), timeout=5)
            assert len(farm_events()) == 1
            field = json.loads((await client.Fields(farm_pb2.FieldRequest(
                owner_id=OWNER, farm_id=bare.farm.id, operation="create",
                data_json=json.dumps({"name": "F", "geometry": FIELD})), timeout=5)).data_json)
            assert farm_events()[-1]["payload"] == {"latitude": 52.0075, "longitude": 7.6075}
            assert field["hardinessZoneStatus"] == "pending" and field["hardinessZone"] is None
            await client.Fields(farm_pb2.FieldRequest(owner_id=OWNER, field_id=field["id"], operation="delete"), timeout=5)
            assert len(farm_events()) == 2 and store.rows[uuid.UUID(bare.farm.id)]["location"] is None
            # Rejected writes emit nothing.
            with pytest.raises(grpc.aio.AioRpcError):
                await client.CreateFarm(farm_pb2.FarmRequest(owner_id=OWNER, data_json=json.dumps(
                    {"name": "bad", "boundary": {"type": "Polygon", "coordinates": []}})), timeout=5)
            assert len(farm_events()) == 2
    finally:
        await server.stop(0)


def test_json_mode_records_location_events_only_on_change():
    asyncio.run(_json_scenario())


# ----- PostgreSQL: atomicity and relay -----

async def disposable_pool():
    admin_url = os.getenv("FARM_TEST_DATABASE_URL") or os.getenv("IDENTITY_TEST_DATABASE_URL") or os.getenv("CATALOG_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("A disposable FARM_TEST_DATABASE_URL or Identity/Catalog test server is required")
    name = f"farm_outbox_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(admin_url)
    await admin.execute(f'CREATE DATABASE "{name}"')
    pool = await asyncpg.create_pool(urlunsplit(urlsplit(admin_url)._replace(path=f"/{name}")), min_size=1, max_size=4)
    for _ in range(2):  # repeatable migrations
        for migration in sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql")):
            await pool.execute(migration.read_text())

    async def cleanup():
        await pool.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
    return pool, cleanup


class Context:
    async def abort(self, code, message):
        raise RuntimeError(code)


async def _postgres_scenario():
    pool, cleanup = await disposable_pool()
    try:
        service = FarmService(pool)
        created = await service.CreateFarm(farm_pb2.FarmRequest(owner_id=OWNER, data_json=json.dumps(
            {"name": "PG farm", "boundary": SQUARE})), Context())
        farm_id = uuid.UUID(created.farm.id)
        row = await pool.fetchrow("SELECT location_lat, location_lon FROM farms WHERE id=$1", farm_id)
        assert (row["location_lat"], row["location_lon"]) == (52.01, 7.61)
        events = await pool.fetch("SELECT * FROM farm_outbox WHERE event_type = 'farm.location.changed'")
        assert len(events) == 1 and json.loads(events[0]["payload"]) == {"latitude": 52.01, "longitude": 7.61}
        assert events[0]["status"] == "pending" and events[0]["aggregate_id"] == farm_id
        assert "owner" not in events[0]["payload"] and "PG farm" not in events[0]["payload"]

        # A boundary change rejected inside the transaction leaves no event behind.
        await service.Fields(farm_pb2.FieldRequest(owner_id=OWNER, farm_id=str(farm_id), operation="create",
                                                   data_json=json.dumps({"name": "F", "geometry": FIELD})), Context())
        moved = {"type": "Polygon", "coordinates": [[[8, 53], [8.1, 53], [8.1, 53.1], [8, 53.1], [8, 53]]]}
        with pytest.raises(RuntimeError):
            await service.UpdateFarm(farm_pb2.UpdateFarmRequest(owner_id=OWNER, farm_id=str(farm_id),
                                                                data_json=json.dumps({"boundary": moved})), Context())
        # Farm event plus the Field's hardiness lookup; the rejected update added nothing.
        assert await pool.fetchval("SELECT count(*) FROM farm_outbox") == 2

        # A failure after the event insert rolls back Farm and event together.
        original = service.sync_location

        async def failing(connection, farm):
            await original(connection, farm)
            raise asyncpg.PostgresError("simulated")
        service.sync_location = failing
        with pytest.raises(asyncpg.PostgresError):
            await service.CreateFarm(farm_pb2.FarmRequest(owner_id=OWNER, data_json=json.dumps(
                {"name": "Rolled back", "boundary": moved})), Context())
        service.sync_location = original
        assert await pool.fetchval("SELECT count(*) FROM farms") == 1
        assert await pool.fetchval("SELECT count(*) FROM farm_outbox") == 2

        await service.UpdateFarm(farm_pb2.UpdateFarmRequest(owner_id=OWNER, farm_id=str(farm_id), data_json=json.dumps(
            {"boundary": {"type": "Polygon", "coordinates": [[[7.6, 52.0], [7.64, 52.0], [7.64, 52.02], [7.6, 52.02], [7.6, 52.0]]]}})), Context())
        assert await pool.fetchval("SELECT count(*) FROM farm_outbox") == 3

        # Relay: success, transient retry, permanent failure and bounded attempts.
        class Analysis:
            def __init__(self):
                self.calls, self.errors, self.zone_calls = [], [], []

            async def GetHardinessZone(self, request, metadata, timeout):
                self.zone_calls.append((request.latitude, request.longitude))
                from analysis.v1 import analysis_pb2
                return analysis_pb2.GetHardinessZoneResponse(status="available", usda_zone="8b", local_zone="Z8b")

            async def EnsureWeatherArchive(self, request, metadata, timeout):
                self.calls.append((request.latitude, request.longitude, metadata[0][0], timeout))
                if self.errors:
                    raise self.errors.pop(0)
                return SimpleNamespace()

        def rpc_error(code):
            return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(), "detail with secret")

        analysis = Analysis()
        relay = Relay(pool, analysis, SECRET, max_attempts=2)
        other = Relay(pool, analysis, SECRET, max_attempts=2)
        analysis.errors = [rpc_error(grpc.StatusCode.UNAVAILABLE)]
        assert await relay.run_once() == 3
        assert await other.run_once() == 0  # nothing due / leased
        rows = {r["status"]: r for r in await pool.fetch("SELECT * FROM farm_outbox")}
        assert set(rows) == {"pending", "dispatched"}
        assert rows["pending"]["last_error"] == "rpc_unavailable" and rows["pending"]["lease_owner"] is None
        assert {(c[0], c[1]) for c in analysis.calls} == {(52.01, 7.61), (52.01, 7.62)}
        assert analysis.zone_calls == [(52.0075, 7.6075)]
        field_data = json.loads(await pool.fetchval("SELECT data FROM fields"))
        assert (field_data["hardinessZone"], field_data["localHardinessZone"], field_data["hardinessZoneStatus"]) == ("8b", "Z8b", "available")
        assert all(c[2] == METADATA_KEY for c in analysis.calls)

        await pool.execute("UPDATE farm_outbox SET next_attempt_at = now() WHERE status = 'pending'")
        analysis.errors = [rpc_error(grpc.StatusCode.UNAVAILABLE)]
        assert await other.run_once() == 1
        failed = await pool.fetchrow("SELECT * FROM farm_outbox WHERE status = 'failed'")
        assert failed["attempts"] == 2 and failed["last_error"] == "rpc_unavailable"
        assert "secret" not in failed["last_error"]

        # Operator requeue, then a permanent rejection fails immediately.
        await pool.execute("UPDATE farm_outbox SET status = 'pending', attempts = 0, next_attempt_at = now() WHERE status = 'failed'")
        analysis.errors = [rpc_error(grpc.StatusCode.INVALID_ARGUMENT)]
        assert await relay.run_once() == 1
        assert (await pool.fetchrow("SELECT status, attempts FROM farm_outbox WHERE last_error = 'rpc_invalid_argument'"))["attempts"] == 1

        # A crashed relay's lease expires and the event is redelivered (at-least-once).
        await pool.execute("UPDATE farm_outbox SET status = 'pending', next_attempt_at = now(), lease_owner = 'dead', "
                           "lease_expires_at = now() + interval '1 minute' WHERE status = 'failed'")
        assert await relay.run_once() == 0
        await pool.execute("UPDATE farm_outbox SET lease_expires_at = now() - interval '1 second' WHERE lease_owner = 'dead'")
        assert await relay.run_once() == 1
        assert await pool.fetchval("SELECT count(*) FROM farm_outbox WHERE status = 'dispatched'") == 3

        await pool.execute("INSERT INTO farm_outbox(event_id, aggregate_id, event_type, payload) VALUES($1,$2,'unknown','{}')",
                           uuid.uuid4(), farm_id)
        assert await relay.run_once() == 1
        assert await pool.fetchval("SELECT last_error FROM farm_outbox WHERE event_type = 'unknown'") == "unknown_event_type"
    finally:
        await cleanup()


def test_postgres_outbox_is_atomic_and_relay_is_at_least_once_and_bounded():
    asyncio.run(_postgres_scenario())
