"""Dependency probes without reading Farm/Field records or JSON seed contents."""

from farm.v1 import farm_pb2
from farmplan_observability import CheckResult, DiagnosticHealth

SERVICE_NAME = farm_pb2.DESCRIPTOR.services_by_name["FarmService"].full_name
PROBE_TIMEOUT = 0.3
SCHEMA_QUERIES = (
    "SELECT id, owner_id, data, created_at, updated_at, location_lat, location_lon FROM farms LIMIT 0",
    "SELECT id, farm_id, data FROM fields LIMIT 0",
    "SELECT event_id, event_type, payload, status, attempts, lease_owner, lease_expires_at FROM farm_outbox LIMIT 0",
)


def create_health(pool, *, backend: str = "postgres") -> DiagnosticHealth:
    if backend == "json":
        async def storage() -> CheckResult:
            async with pool.lock:
                available = isinstance(pool.rows, dict) and isinstance(pool.fields, dict)
            return CheckResult(status="ok" if available else "error")

        async def schema() -> CheckResult:
            return CheckResult(status="skipped")

        return DiagnosticHealth(
            SERVICE_NAME, {"storage": storage, "schema": schema},
            details={"storageBackend": "json", "persistent": "false"},
        )
    if backend != "postgres":
        raise ValueError("Unsupported Farm storage backend")

    async def database() -> CheckResult:
        async with pool.acquire(timeout=PROBE_TIMEOUT) as connection:
            value = await connection.fetchval("SELECT 1", timeout=PROBE_TIMEOUT)
        return CheckResult(status="ok" if value == 1 else "error")

    async def schema() -> CheckResult:
        async with pool.acquire(timeout=PROBE_TIMEOUT) as connection:
            for query in SCHEMA_QUERIES:
                await connection.execute(query, timeout=PROBE_TIMEOUT)
        return CheckResult(status="ok")

    return DiagnosticHealth(
        SERVICE_NAME, {"database": database, "schema": schema},
        details={"storageBackend": "postgres", "persistent": "true"},
    )
