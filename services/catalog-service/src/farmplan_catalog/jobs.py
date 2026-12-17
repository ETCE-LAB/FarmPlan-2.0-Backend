"""Persistent job queue for imports and reindexing (state lives in PostgreSQL).

* Duplicate protection: partial unique indexes allow one active job per dataset and one
  active reindex, regardless of how many service or worker replicas exist.
* Claiming uses `FOR UPDATE SKIP LOCKED` plus a lease; a crashed worker's lease expires
  and another worker resumes the job from its persisted checkpoint.
* Every checkpoint write also renews the lease and returns the cancellation flag.
"""
from __future__ import annotations

import uuid

import asyncpg

from . import db
from .errors import AlreadyExists, FailedPrecondition, NotFound

JOB_COLUMNS = ("job_id, kind, dataset_id, status, stage, options, checkpoint, progress, cancel_requested, attempt, "
               "error_code, error_message, requested_by, lease_owner, lease_expires_at, heartbeat_at, "
               "catalog_version_id, created_at, started_at, finished_at, claim_token")

# Correlated scalar reads use the same snapshot as the authoritative job row.
READ_COLUMNS = ", ".join(
    (f"COALESCE((SELECT p.{column} FROM catalog_job_progress p WHERE "
     f"p.job_id = catalog_job.job_id AND p.claim_token = catalog_job.claim_token "
     f"AND catalog_job.status = 'running'), catalog_job.{column}) AS {column}")
    if column in ("stage", "progress", "heartbeat_at") else column
    for column in JOB_COLUMNS.split(", ")
)


class LeaseLost(Exception):
    """Another worker owns the job now; stop without writing further state."""


class JobCancelled(Exception):
    pass


async def enqueue(conn, kind: str, dataset_id=None, options=None, requested_by=None):
    job_id = uuid.uuid4()
    try:
        # Savepoint: a duplicate must not abort the caller's surrounding transaction.
        async with conn.transaction():
            return await db.fetchrow(conn, "job_enqueue",
                f"INSERT INTO catalog_job (job_id, kind, dataset_id, status, options, requested_by) "
                f"VALUES ($1, $2, $3, 'queued', $4, $5) RETURNING {JOB_COLUMNS}",
                job_id, kind, dataset_id, options or {}, requested_by)
    except asyncpg.UniqueViolationError:
        active = await db.fetchval(conn, "job_active",
            "SELECT job_id FROM catalog_job WHERE status IN ('queued', 'running') AND "
            "(($1::uuid IS NOT NULL AND dataset_id = $1) OR ($1::uuid IS NULL AND kind = $2)) LIMIT 1", dataset_id, kind)
        raise AlreadyExists(f"an active job already exists: {active}", reason="active_job_exists") from None


async def get(conn, job_id):
    row = await db.fetchrow(conn, "job_get", f"SELECT {READ_COLUMNS} FROM catalog_job WHERE job_id = $1", job_id)
    if row is None:
        raise NotFound("job not found")
    return row


async def claim(conn, worker_id: str, lease_seconds: int, max_attempts: int, job_id=None):
    """Claim the oldest runnable job (or a specific one). Returns None if none."""
    async with conn.transaction():
        # Jobs whose lease expired too often are failed instead of retried forever.
        await db.execute(conn, "job_exhausted",
            "UPDATE catalog_job SET status = 'failed', error_code = 'attempts_exhausted', "
            "error_message = 'job lease expired too many times', finished_at = now(), updated_at = now(), "
            "lease_owner = NULL, lease_expires_at = NULL "
            "WHERE job_id IN (SELECT job_id FROM catalog_job WHERE status = 'running' "
            "AND lease_expires_at < clock_timestamp() AND attempt >= $1 FOR UPDATE SKIP LOCKED)", max_attempts)
        return await db.fetchrow(conn, "job_claim",
            f"UPDATE catalog_job SET status = 'running', lease_owner = $1, "
            f"lease_expires_at = clock_timestamp() + make_interval(secs => $2), "
            f"heartbeat_at = clock_timestamp(), attempt = attempt + 1, claim_token = gen_random_uuid(), "
            f"started_at = COALESCE(started_at, now()), updated_at = now() WHERE job_id = ("
            f"  SELECT job_id FROM catalog_job WHERE ($3::uuid IS NULL OR job_id = $3) AND "
            f"  (status = 'queued' OR (status = 'running' AND lease_expires_at < clock_timestamp())) "
            f"  ORDER BY created_at, job_id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING {JOB_COLUMNS}",
            worker_id, float(lease_seconds), job_id)


async def fence(conn, job_id, worker_id: str, attempt=None, claim_token=None):
    """Lock and validate a claim before committing domain changes on its behalf."""
    row = await db.fetchrow(conn, "job_fence",
        "SELECT * FROM catalog_job WHERE job_id = $1 FOR UPDATE", job_id)
    if row is None or row["status"] != "running" or row["lease_owner"] != worker_id \
            or (attempt is not None and row["attempt"] != attempt) \
                        or (claim_token is not None and row["claim_token"] != claim_token):
        raise LeaseLost()
    # Evaluate after acquiring the row lock, not before a potentially long lock wait.
    valid = await db.fetchval(conn, "job_lease_valid", "SELECT $1::timestamptz > clock_timestamp()", row["lease_expires_at"])
    if not valid:
        raise LeaseLost()
    if row["cancel_requested"]:
        raise JobCancelled()
    return row


async def save(conn, job_id, worker_id: str, lease_seconds: int, *, stage=None, checkpoint=None, progress=None) -> None:
    """Persist progress/checkpoint, renew the lease, and honour cancellation requests."""
    row = await db.fetchrow(conn, "job_save",
        "UPDATE catalog_job SET stage = COALESCE($3, stage), checkpoint = COALESCE($4, checkpoint), "
        "progress = COALESCE($5, progress), heartbeat_at = clock_timestamp(), "
                "lease_expires_at = clock_timestamp() + make_interval(secs => $6), "
        "updated_at = now() WHERE job_id = $1 AND lease_owner = $2 AND status = 'running' "
                "AND lease_expires_at > clock_timestamp() RETURNING cancel_requested",
        job_id, worker_id, stage, checkpoint, progress, float(lease_seconds))
    if row is None:
        raise LeaseLost()
    if row["cancel_requested"]:
        raise JobCancelled()


async def finish(conn, job_id, worker_id: str, status: str, *, error_code=None, error_message=None,
                 catalog_version_id=None, progress=None, stage=None, attempt=None, claim_token=None,
                 allow_expired_failure=False) -> bool:
    # Rollback can restore an expired lease. Only terminal errors may be recorded
    # without a live lease, and only by the exact, still-current claim. The atomic
    # UPDATE serializes against takeover; this grants no domain-write authority.
    if allow_expired_failure and (status not in ("failed", "cancelled") or attempt is None or claim_token is None):
        raise ValueError("expired failure requires a terminal error and exact claim")
    result = await db.execute(conn, "job_finish",
        "UPDATE catalog_job SET status = $3, error_code = $4, error_message = $5, catalog_version_id = "
        "COALESCE($6, catalog_version_id), progress = progress || COALESCE($7, '{}'::jsonb), stage = COALESCE($8, stage), "
        "finished_at = now(), lease_owner = NULL, lease_expires_at = NULL, updated_at = now() "
        "WHERE job_id = $1 AND lease_owner = $2 AND status = 'running' "
                "AND (lease_expires_at > clock_timestamp() OR $11::boolean) AND ($9::int IS NULL OR attempt = $9) "
                                "AND ($10::uuid IS NULL OR claim_token = $10)",
        job_id, worker_id, status, error_code,
        (error_message or None) and error_message[:1000], catalog_version_id, progress, stage, attempt, claim_token,
                allow_expired_failure)
    return result == "UPDATE 1"


async def release(conn, job_id, worker_id: str, *, claim_token=None) -> None:
    """Graceful shutdown: hand the job back to the queue; its checkpoint is kept."""
    await db.execute(conn, "job_release",
        "UPDATE catalog_job SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL, updated_at = now() "
        "WHERE job_id = $1 AND lease_owner = $2 AND status = 'running' "
                "AND lease_expires_at > clock_timestamp() AND ($3::uuid IS NULL OR claim_token = $3)",
                        job_id, worker_id, claim_token)


async def request_cancel(conn, job_id):
    async with conn.transaction():
        row = await db.fetchrow(conn, "job_lock", "SELECT status FROM catalog_job WHERE job_id = $1 FOR UPDATE", job_id)
        if row is None:
            raise NotFound("job not found")
        if row["status"] == "queued":
            await db.execute(conn, "job_cancel_queued",
                "UPDATE catalog_job SET status = 'cancelled', cancel_requested = true, finished_at = now(), "
                "updated_at = now() WHERE job_id = $1", job_id)
        elif row["status"] == "running":
            await db.execute(conn, "job_cancel_running",
                "UPDATE catalog_job SET cancel_requested = true, updated_at = now() WHERE job_id = $1", job_id)
        else:
            raise FailedPrecondition(f"job is already {row['status']}", reason="job_finished")
    return await get(conn, job_id)


async def resume(conn, job_id):
    """Re-queue a failed or cancelled import job; it continues from its checkpoint."""
    try:
        async with conn.transaction():
            row = await _resume(conn, job_id)
    except asyncpg.UniqueViolationError:
        raise AlreadyExists("another job for this dataset is active", reason="active_job_exists") from None
    if row is None:
        raise FailedPrecondition("only failed or cancelled jobs can be resumed", reason="job_not_resumable")
    return row


async def _resume(conn, job_id):
    return await db.fetchrow(conn, "job_resume",
        f"UPDATE catalog_job SET status = 'queued', cancel_requested = false, error_code = NULL, error_message = NULL, "
        f"finished_at = NULL, attempt = 0, stage = 'queued', progress = jsonb_build_object('totals', "
        f"COALESCE(progress->'totals', '{{}}'::jsonb)), heartbeat_at = NULL, "
        f"claim_token = gen_random_uuid(), updated_at = now() WHERE job_id = $1 AND status IN ('failed', 'cancelled') "
        f"RETURNING {JOB_COLUMNS}", job_id)


async def record_failure(conn, job_id, stage: str, external_id, reason: str, message: str) -> None:
    await db.execute(conn, "job_failure",
        "INSERT INTO catalog_job_failure (job_id, stage, external_id, reason_code, message) VALUES ($1, $2, $3, $4, $5)",
        job_id, stage, external_id, reason[:60], message[:500])
