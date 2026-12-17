"""Analysis diagnostics: database and schema only, never archive contents or counts."""

from analysis.v1 import analysis_pb2
from farmplan_observability import CheckResult, DiagnosticHealth

SERVICE_NAME = analysis_pb2.DESCRIPTOR.services_by_name["AnalysisService"].full_name
SCHEMA_VERSION = "2"
PROBE_TIMEOUT = 0.3
SCHEMA_QUERIES = (
    "SELECT cell_id, status, attempts, lease_owner, lease_expires_at, fetched_through FROM weather_cell LIMIT 0",
    "SELECT cell_id, month, coverage, dwd_station_ids FROM weather_month LIMIT 0",
    "SELECT cell_id, status, usda_zone, local_zone, fetched_at FROM hardiness_zone_cell LIMIT 0",
    "SELECT provider, blocked_until FROM provider_quota LIMIT 0",
)


def create_health(pool) -> DiagnosticHealth:
    async def database() -> CheckResult:
        async with pool.acquire(timeout=PROBE_TIMEOUT) as connection:
            value = await connection.fetchval("SELECT 1", timeout=PROBE_TIMEOUT)
        return CheckResult(status="ok" if value == 1 else "error")

    async def schema() -> CheckResult:
        async with pool.acquire(timeout=PROBE_TIMEOUT) as connection:
            version = await connection.fetchval(
                "SELECT value FROM analysis_schema_info WHERE key = 'schema_version'", timeout=PROBE_TIMEOUT)
            if version != SCHEMA_VERSION:
                return CheckResult(status="error", reason="schema_unavailable")
            for query in SCHEMA_QUERIES:
                await connection.execute(query, timeout=PROBE_TIMEOUT)
        return CheckResult(status="ok")

    return DiagnosticHealth(
        SERVICE_NAME, {"database": database, "schema": schema},
        details={"storageBackend": "postgres", "persistent": "true"},
    )
