"""Catalog diagnostics deliberately exclude catalog statistics and user data."""

from catalog.v1 import catalog_pb2
from farmplan_observability import CheckResult, DiagnosticHealth

SERVICE_NAME = catalog_pb2.DESCRIPTOR.services_by_name["CatalogService"].full_name
SCHEMA_VERSION = "4"
PROBE_TIMEOUT = 0.3
SCHEMA_QUERIES = (
    "SELECT source_id, code, redistribution_allowed FROM data_source LIMIT 0",
    "SELECT property_code, category, value_type FROM plant_property LIMIT 0",
    "SELECT dataset_id, source_id, files, redistribution_allowed FROM dataset LIMIT 0",
    "SELECT raw_record_id, dataset_id, payload, job_id FROM raw_record LIMIT 0",
    "SELECT job_id, status, checkpoint, lease_owner, lease_expires_at, claim_token FROM catalog_job LIMIT 0",
        "SELECT job_id, claim_token, stage, progress, heartbeat_at FROM catalog_job_progress LIMIT 0",
    "SELECT failure_id, job_id, reason_code FROM catalog_job_failure LIMIT 0",
    "SELECT taxon_id, rank, name FROM taxon LIMIT 0",
    "SELECT plant_id, scientific_name, profile FROM plant LIMIT 0",
    "SELECT plant_name_id, plant_id, record_ref, status FROM plant_name LIMIT 0",
    "SELECT source_id, external_id, plant_id, dataset_id FROM plant_external_id LIMIT 0",
    "SELECT plant_id, source_id, record_ref, region_code FROM plant_distribution LIMIT 0",
    "SELECT observation_id, plant_id, property_code, revision, job_id FROM plant_property_observation LIMIT 0",
    "SELECT catalog_version_id, seq, status, plant_count FROM catalog_version LIMIT 0",
    "SELECT plant_id, valid_from_seq, valid_to_seq, profile, search_vector FROM plant_version LIMIT 0",
    "SELECT contribution_id, owner_id, payload, revision FROM plant_contribution LIMIT 0",
    "SELECT contribution_id, user_id, review_status, revision FROM user_contribution LIMIT 0",
    "SELECT event_id, event_type, payload, dispatched_at FROM catalog_outbox LIMIT 0",
    "SELECT job_id, record_ref, payload FROM catalog_import_stage LIMIT 0",
    "SELECT observation_id, dataset_id, job_id FROM catalog_observation_dataset LIMIT 0",
)


def create_health(pool) -> DiagnosticHealth:
    async def database() -> CheckResult:
        async with pool.acquire(timeout=PROBE_TIMEOUT) as connection:
            value = await connection.fetchval("SELECT 1", timeout=PROBE_TIMEOUT)
        return CheckResult(status="ok" if value == 1 else "error")

    async def schema() -> CheckResult:
        async with pool.acquire(timeout=PROBE_TIMEOUT) as connection:
            version = await connection.fetchval(
                "SELECT value FROM catalog_schema_info WHERE key = 'schema_version'", timeout=PROBE_TIMEOUT,
            )
            if version != SCHEMA_VERSION:
                return CheckResult(status="error", reason="schema_unavailable")
            for query in SCHEMA_QUERIES:
                await connection.execute(query, timeout=PROBE_TIMEOUT)
        return CheckResult(status="ok")

    return DiagnosticHealth(
        SERVICE_NAME, {"database": database, "schema": schema},
        details={"storageBackend": "postgres", "persistent": "true"},
    )
