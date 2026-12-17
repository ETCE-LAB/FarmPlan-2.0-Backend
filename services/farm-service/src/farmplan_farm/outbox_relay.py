"""Farm outbox relay (separate process; any number of replicas).

Delivers `farm_outbox` events at least once. Events are claimed in batches with
SKIP LOCKED leases; a crashed relay's lease expires and another replica retries.
Receivers must be idempotent (Analysis deduplicates weather archives and hardiness
lookups by grid cell).

- `farm.location.changed` -> Analysis `EnsureWeatherArchive`.
- `field.location.changed` -> Analysis `GetHardinessZone`; the result is written back to
  the Field (a Farm-owned table) only if the Field still has the same location, under
  the same Farm-row lock that serializes user Field writes.

Retries use exponential backoff and are bounded; exhausted or rejected events are kept
with status `failed` and a sanitized error code for operators (see README). A provider
quota refusal (RESOURCE_EXHAUSTED) defers the event until the advertised reset without
consuming an attempt.

`python -m farmplan_farm.outbox_relay backfill-hardiness [limit]` queues lookups for
Fields saved before the hardiness zone existed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sys
import uuid

import asyncpg
import grpc
from analysis.v1 import analysis_pb2, analysis_pb2_grpc

from .caller_context import load_secret, service_metadata
from .location import FIELD_LOCATION_CHANGED, LOCATION_CHANGED, field_point

logger = logging.getLogger("farmplan_farm.outbox_relay")
PERMANENT_CODES = {grpc.StatusCode.INVALID_ARGUMENT}
MAX_DEFER_SECONDS = 32 * 86400


def _data(value):
    return json.loads(value) if isinstance(value, str) else value


def retry_after_seconds(error) -> int:
    seconds = 3600
    try:
        # aio.Metadata iterates as (key, value) pairs; dict() on it would misbehave.
        for key, value in error.trailing_metadata() or ():
            if key == "retry-after-seconds":
                seconds = int(value)
    except (TypeError, ValueError):
        seconds = 3600
    return min(max(seconds, 30), MAX_DEFER_SECONDS)


class PermanentFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def relay_identity() -> str:
    return f"{socket.gethostname()[:40]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def retry_delay(attempt: int) -> float:
    return min(30.0 * 2 ** max(attempt - 1, 0), 3600.0)


async def claim_batch(conn, relay_id: str, lease_seconds: int, batch_size: int):
    return await conn.fetch(
        """
        UPDATE farm_outbox AS o SET lease_owner = $1, attempts = o.attempts + 1,
            lease_expires_at = now() + make_interval(secs => $2)
        WHERE o.event_id IN (
            SELECT event_id FROM farm_outbox
            WHERE status = 'pending' AND next_attempt_at <= now()
              AND (lease_expires_at IS NULL OR lease_expires_at < now())
            ORDER BY next_attempt_at, created_at
            LIMIT $3 FOR UPDATE SKIP LOCKED)
        RETURNING o.*
        """,
        relay_id, float(lease_seconds), batch_size,
    )


class Relay:
    def __init__(self, pool, analysis_stub, secret: bytes, *, max_attempts: int = 10,
                 lease_seconds: int = 60, batch_size: int = 20, rpc_timeout: float = 10.0):
        self.pool = pool
        self.analysis = analysis_stub
        self.secret = secret
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.batch_size = batch_size
        self.rpc_timeout = rpc_timeout
        self.relay_id = relay_identity()

    async def deliver(self, event) -> None:
        if event["schema_version"] != 1 or event["event_type"] not in (LOCATION_CHANGED, FIELD_LOCATION_CHANGED):
            raise PermanentFailure("unknown_event_type")
        payload = _data(event["payload"])
        latitude, longitude = float(payload["latitude"]), float(payload["longitude"])
        if event["event_type"] == LOCATION_CHANGED:
            await self.analysis.EnsureWeatherArchive(
                analysis_pb2.EnsureWeatherArchiveRequest(latitude=latitude, longitude=longitude),
                metadata=service_metadata(self.secret), timeout=self.rpc_timeout)
            return
        zone = await self.analysis.GetHardinessZone(
            analysis_pb2.GetHardinessZoneRequest(latitude=latitude, longitude=longitude),
            metadata=service_metadata(self.secret), timeout=self.rpc_timeout)
        usda = zone.usda_zone if zone.HasField("usda_zone") else None
        local = zone.local_zone if zone.HasField("local_zone") else None
        await self.apply_field_hardiness(event["aggregate_id"], (latitude, longitude), {
            "hardinessZone": usda, "localHardinessZone": local,
            "hardinessZoneStatus": "available" if usda else "unavailable"})

    async def apply_field_hardiness(self, field_id, point, values: dict) -> bool:
        """Write the zone into the Field unless it was deleted or moved meanwhile."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                farm_id = await conn.fetchval("SELECT farm_id FROM fields WHERE id=$1", field_id)
                if farm_id is None:
                    return False
                # Same lock order as Field writes (Farm row first) to avoid lost updates.
                await conn.execute("SELECT 1 FROM farms WHERE id=$1 FOR UPDATE", farm_id)
                data = _data(await conn.fetchval("SELECT data FROM fields WHERE id=$1 FOR UPDATE", field_id))
                if data is None or field_point(data["geometry"]) != tuple(point):
                    return False
                data.update(values)
                await conn.execute("UPDATE fields SET data=$2::jsonb WHERE id=$1", field_id, json.dumps(data))
                return True

    async def run_once(self) -> int:
        """Claim and process one batch; returns the number of claimed events."""
        async with self.pool.acquire() as conn:
            events = await claim_batch(conn, self.relay_id, self.lease_seconds, self.batch_size)
        for event in events:
            await self._process(event)
        return len(events)

    async def _process(self, event) -> None:
        try:
            await self.deliver(event)
        except PermanentFailure as error:
            await self._failed(event, error.code, permanent=True)
        except grpc.aio.AioRpcError as error:
            code = f"rpc_{error.code().name.lower()}"
            if error.code() == grpc.StatusCode.RESOURCE_EXHAUSTED:
                await self._defer(event, code, retry_after_seconds(error))
            else:
                await self._failed(event, code, permanent=error.code() in PERMANENT_CODES)
        except (KeyError, TypeError, ValueError):
            await self._failed(event, "invalid_payload", permanent=True)
        else:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """UPDATE farm_outbox SET status = 'dispatched', dispatched_at = now(), last_error = NULL,
                           lease_owner = NULL, lease_expires_at = NULL
                       WHERE event_id = $1 AND lease_owner = $2""",
                    event["event_id"], self.relay_id)

    async def _defer(self, event, code: str, seconds: int) -> None:
        """Provider quota: wait for the reset; this does not count as a failed attempt."""
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE farm_outbox SET status = 'pending', attempts = GREATEST(attempts - 1, 0),
                       last_error = $3, lease_owner = NULL, lease_expires_at = NULL,
                       next_attempt_at = now() + make_interval(secs => $4)
                   WHERE event_id = $1 AND lease_owner = $2""",
                event["event_id"], self.relay_id, code, float(seconds))
        logger.info("farm_outbox_delivery_deferred", extra={"event_type": event["event_type"], "seconds": seconds})

    async def _failed(self, event, code: str, permanent: bool) -> None:
        permanent = permanent or event["attempts"] >= self.max_attempts
        if permanent and event["event_type"] == FIELD_LOCATION_CHANGED:
            try:
                payload = _data(event["payload"])
                await self.apply_field_hardiness(event["aggregate_id"], (payload["latitude"], payload["longitude"]), {
                    "hardinessZone": None, "localHardinessZone": None, "hardinessZoneStatus": "failed"})
            except (KeyError, TypeError, ValueError):
                pass
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE farm_outbox SET status = CASE WHEN $3 THEN 'failed' ELSE 'pending' END,
                       last_error = $4, lease_owner = NULL, lease_expires_at = NULL,
                       next_attempt_at = now() + make_interval(secs => $5)
                   WHERE event_id = $1 AND lease_owner = $2""",
                event["event_id"], self.relay_id, permanent, code, retry_delay(event["attempts"]))
        logger.warning("farm_outbox_delivery_failed",
                       extra={"event_type": event["event_type"], "code": code, "permanent": permanent})


async def backfill_hardiness(pool, limit: int = 1000) -> int:
    """Queue hardiness lookups for Fields that have no hardiness status yet."""
    queued = 0
    ids = await pool.fetch(
        "SELECT id, farm_id FROM fields WHERE NOT (data ? 'hardinessZoneStatus') ORDER BY id LIMIT $1", limit)
    for row in ids:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT 1 FROM farms WHERE id=$1 FOR UPDATE", row["farm_id"])
                data = _data(await conn.fetchval("SELECT data FROM fields WHERE id=$1 FOR UPDATE", row["id"]))
                if data is None or data.get("hardinessZoneStatus"):
                    continue
                point = field_point(data["geometry"])
                data.update(hardinessZone=None, localHardinessZone=None, hardinessZoneStatus="pending")
                await conn.execute("UPDATE fields SET data=$2::jsonb WHERE id=$1", row["id"], json.dumps(data))
                await conn.execute(
                    "INSERT INTO farm_outbox(event_id, aggregate_id, event_type, schema_version, payload) "
                    "VALUES($1,$2,$3,1,$4::jsonb)", uuid.uuid4(), row["id"], FIELD_LOCATION_CHANGED,
                    json.dumps({"latitude": point[0], "longitude": point[1]}))
                queued += 1
    return queued


async def run(stop_event: asyncio.Event | None = None) -> None:
    stop_event = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    secret = load_secret(os.getenv("APP_ENV", "development"))
    poll = float(os.getenv("FARM_OUTBOX_POLL_SECONDS", "2"))
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=2,
                                     server_settings={"application_name": "farm-outbox-relay"})
    channel = grpc.aio.insecure_channel(os.environ.get("ANALYSIS_SERVICE_ADDRESS", "analysis-service:50051"))
    relay = Relay(pool, analysis_pb2_grpc.AnalysisServiceStub(channel), secret,
                  max_attempts=int(os.getenv("FARM_OUTBOX_MAX_ATTEMPTS", "10")))
    logger.info("farm_outbox_relay_started")
    try:
        while not stop_event.is_set():
            if await relay.run_once():
                continue
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll)
            except asyncio.TimeoutError:
                pass
    finally:
        await channel.close()
        await pool.close()


async def _backfill_main(limit: int) -> None:
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=1)
    try:
        print(f"queued {await backfill_hardiness(pool, limit)} hardiness lookups")
    finally:
        await pool.close()


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if argv and argv[0] == "backfill-hardiness":
        asyncio.run(_backfill_main(int(argv[1]) if len(argv) > 1 else 1000))
        return
    if argv:
        raise SystemExit("usage: python -m farmplan_farm.outbox_relay [backfill-hardiness [limit]]")
    asyncio.run(run())


if __name__ == "__main__":
    main()
