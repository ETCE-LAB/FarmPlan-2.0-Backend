"""Read-only probes for the Identity-owned schema (migrations 001–004)."""

from farmplan_observability import CheckResult, DiagnosticHealth
from identity.v1 import identity_pb2

SERVICE_NAME = identity_pb2.DESCRIPTOR.services_by_name["IdentityService"].full_name
PROBE_TIMEOUT = 0.3
SCHEMA_QUERIES = (
    "SELECT id, email, display_name, password_hash, created_at, updated_at, token_version, role FROM users LIMIT 0",
    "SELECT token_hash, user_id, expires_at, created_at FROM identity_refresh_tokens LIMIT 0",
    "SELECT id, setup_completed_at, public_registration_enabled, updated_at FROM identity_instance LIMIT 0",
)


def create_health(pool) -> DiagnosticHealth:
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
