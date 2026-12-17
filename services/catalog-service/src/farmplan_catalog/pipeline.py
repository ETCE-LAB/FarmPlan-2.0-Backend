"""Import and reindex pipelines executed by the worker / admin CLI (never by the API).

Import stages (each persisted in `catalog_job.checkpoint`, so a job resumes where it
stopped after a crash, cancellation or graceful shutdown):

  validate      dataset files exist under the dataset root, checksums (SHA-256) recorded
  bronze:<role> adapter records streamed and stored verbatim (idempotent)
  normalize     associated records mapped and validated into job-local staging
  publish       staged inputs promoted to Silver, resolved and published with job success

Only the final database-only transaction can change shared Silver. Failed, cancelled
and skip-publish jobs keep their staged inputs isolated from all later publications.

`reprocess` jobs skip validate/bronze and rebuild silver/gold from stored raw records.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from dataclasses import asdict
import copy
from contextlib import asynccontextmanager

from . import db, jobs, resolver, silver, versioning
from .adapters import get_adapter
from .adapters.base import (DatasetFormatError, RecordRejected, NormalizedPlant, NameEntry, Reference,
                            ObservationInput, DistributionEntry, Issue)
from .synchronization import lock_catalog
from .observability import (DATASET_BYTES, IMPORT_MISSING, IMPORT_RECORDS, IMPORT_THROUGHPUT, JOB_DURATION, JOBS_ACTIVE,
                            REINDEX_DURATION, Timer, log)
from . import properties
from .errors import CatalogError, FailedPrecondition

logger = logging.getLogger("farmplan_catalog.pipeline")


class ValidationFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ShutdownRequested(Exception):
    pass


UPLOAD_PREFIX = "uploads"


def resolve_dataset_path(root: Path, relative: str, upload_root: Path | None = None) -> Path:
    """Resolve a dataset file strictly inside its root (no traversal/symlink escape).

    With a configured upload root, paths below `uploads/` resolve inside that writable,
    service-owned area instead of the read-only dataset root.
    """
    if not relative or relative.startswith(("/", "\\")) or ".." in Path(relative).parts:
        raise ValidationFailed("invalid_path", "dataset paths must be relative to the dataset root")
    parts = Path(relative).parts
    if upload_root is not None and parts[0] == UPLOAD_PREFIX:
        if len(parts) < 2:
            raise ValidationFailed("invalid_path", "upload paths must name a file")
        root, relative = upload_root, str(Path(*parts[1:]))
    base = root.resolve()
    candidate = (base / relative).resolve()
    if base != candidate and base not in candidate.parents:
        raise ValidationFailed("invalid_path", "dataset path escapes the dataset root")
    if not candidate.is_file():
        raise ValidationFailed("missing_file", f"dataset file not found: {relative}")
    return candidate


def file_digest(path: Path) -> tuple[str, int, bytes]:
    digest, size, first = hashlib.sha256(), 0, b""
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            if not first:
                first = chunk.lstrip()[:1]
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size, first


def validate_file_stream(adapter, role: str, path: Path, first: bytes) -> None:
    """Use the registered adapter's streaming parser, not the filename or JSON assumptions.

    Per-record rejections belong to Bronze accounting, not structural validation.
    The Trefle root check is still necessary: ijson's `item` prefix also accepts
    objects without yielding any records. New formats need an explicit policy here.
    """
    if adapter.name == "trefle":
        if first != b"[":
            raise DatasetFormatError(f"{role} file is not a JSON array")
    elif adapter.name != "treeline":
        raise DatasetFormatError("adapter has no registered file validation policy")
    for _ in adapter.iter_records(role, path):
        pass


class Progress:
    def __init__(self, stage: str, total: int = 0):
        self.stage, self.total = stage, total
        self.read = self.written = self.unchanged = self.failed = self.values_rejected = self.staged = 0
        self.timer = Timer()

    def as_dict(self) -> dict:
        elapsed = max(self.timer.elapsed, 1e-6)
        rate = round(self.read / elapsed, 1)
        IMPORT_THROUGHPUT.labels(self.stage).set(rate)
        return {"stage": self.stage, "records_read": self.read, "records_written": self.written,
                "records_unchanged": self.unchanged, "records_failed": self.failed, "records_total": self.total,
                "records_per_second": rate, "values_rejected": self.values_rejected, "records_staged": self.staged}


class JobContext:
    def __init__(self, pool, settings, job, worker_id: str, stop_event: asyncio.Event | None):
        self.pool, self.settings, self.job, self.worker_id = pool, settings, job, worker_id
        self.stop_event = stop_event
        self.checkpoint = dict(job["checkpoint"] or {})
        self.checkpoint.setdefault("completed", [])
        self.options = dict(job["options"] or {})
        self.totals = dict((job["progress"] or {}).get("totals", {}))

    @property
    def job_id(self):
        return self.job["job_id"]

    def done(self, stage: str) -> bool:
        return stage in self.checkpoint["completed"]

    async def save(self, conn, stage: str, progress: Progress | None = None) -> None:
        payload = None
        if progress is not None:
            payload = progress.as_dict()
            payload["totals"] = self.totals
        async with conn.transaction():
            await jobs.fence(conn, self.job_id, self.worker_id, self.job["attempt"], self.job["claim_token"])
            await jobs.save(conn, self.job_id, self.worker_id, self.settings.job_lease_seconds, stage=stage,
                            checkpoint=self.checkpoint, progress=payload)

    @asynccontextmanager
    async def transaction(self, conn, progress, state):
        """Keep Python counters/cursors consistent with a rolled-back batch."""
        before = (dict(progress.__dict__), copy.deepcopy(state), copy.deepcopy(self.totals))
        try:
            async with conn.transaction():
                yield
        except BaseException:
            progress.__dict__.update(before[0])
            state.clear()
            state.update(before[1])
            self.totals = before[2]
            raise

    def check_stop(self) -> None:
        """Called after a batch committed: a graceful shutdown hands the job back."""
        if self.stop_event is not None and self.stop_event.is_set():
            raise ShutdownRequested()

    async def complete(self, stage: str, progress: Progress | None = None) -> None:
        if stage not in self.checkpoint["completed"]:
            self.checkpoint["completed"].append(stage)
        if progress is not None:
            self.totals[stage] = progress.as_dict()
        async with self.pool.acquire() as conn:
            await self.save(conn, stage, progress)
        self.check_stop()
        log(logger, logging.INFO, "job_stage_completed", job_id=str(self.job_id), stage=stage,
            **({k: v for k, v in progress.as_dict().items() if k != "stage"} if progress else {}))


class ImportPipeline:
    def __init__(self, ctx: JobContext):
        self.ctx = ctx
        self.settings = ctx.settings
        self.validated_files = set()

    async def run(self):
        async with self.ctx.pool.acquire() as conn:
            self.dataset = await db.fetchrow(conn, "dataset_get",
                "SELECT d.*, s.code AS source_code FROM dataset d JOIN data_source s ON s.source_id = d.source_id "
                "WHERE d.dataset_id = $1", self.ctx.job["dataset_id"])
        if self.dataset is None:
            raise ValidationFailed("dataset_missing", "dataset not found")
        self.adapter = get_adapter(self.dataset["adapter"])
        self.files = {f["role"]: f for f in self.dataset["files"]}
        if self.ctx.job["kind"] == "import":
            # Always re-hash on resume, including roles already ingested into Bronze.
            await self.validate()
            for role in self.adapter.roles:
                if not self.ctx.done(f"bronze:{role}"):
                    await self.bronze(role)
            await self.validate()
        elif not await self._has_raw_records():
            raise ValidationFailed("no_raw_records", "dataset has no stored raw records to reprocess")
        if not self.ctx.checkpoint.get("import_staging_v1"):
            # Old checkpoints described in-place Silver writes, not isolated staging.
            self.ctx.checkpoint["completed"] = [s for s in self.ctx.checkpoint["completed"]
                                                if s not in {"normalize", "resolve", "publish"}]
            self.ctx.checkpoint.pop("normalize", None)
            self.ctx.totals.pop("normalize_partial", None)
            self.ctx.checkpoint["import_staging_v1"] = True
        if not self.ctx.done("normalize"):
            await self.normalize()
        if self.ctx.options.get("skip_publish"):
            # Successful dry runs keep only job-local staging, never shared Silver.
            return None
        # Revalidate after ingestion as well: never promote a mixed, modified file.
        if self.ctx.job["kind"] == "import":
            await self.validate()
        return await publish_version(self.ctx, [self.dataset["dataset_id"]],
            f"{self.ctx.job['kind']} of dataset {self.dataset['name']} {self.dataset['version_label']}",
            source_id=self.dataset["source_id"])

    async def _has_raw_records(self) -> bool:
        async with self.ctx.pool.acquire() as conn:
            return await db.fetchval(conn, "raw_exists",
                "SELECT EXISTS (SELECT 1 FROM raw_record WHERE dataset_id = $1)", self.dataset["dataset_id"])

    # -------------------------------------------------------------- validate
    async def validate(self):
        missing = [role for role in self.adapter.roles if role not in self.files]
        if missing:
            raise ValidationFailed("missing_role", f"dataset lacks required files: {', '.join(missing)}")
        updated, total = [], 0
        for role in self.adapter.roles:
            entry = self.files[role]
            path = resolve_dataset_path(self.settings.dataset_root, entry["path"], self.settings.upload_root)
            sha, size, first = await asyncio.to_thread(file_digest, path)
            if entry.get("sha256") and entry["sha256"] != sha:
                raise ValidationFailed("checksum_mismatch",
                    f"{role} file changed since registration; register a new dataset version instead")
            if entry.get("size_bytes") is not None and entry["size_bytes"] != size:
                raise ValidationFailed("size_mismatch", f"{role} file size differs from registered metadata")
            if (role, sha) not in self.validated_files:
                try:
                    await asyncio.to_thread(validate_file_stream, self.adapter, role, path, first)
                except DatasetFormatError as error:
                    raise ValidationFailed("invalid_format", str(error)) from None
                self.validated_files.add((role, sha))
            updated.append({**entry, "sha256": sha, "size_bytes": size})
            total += size
        for role, entry in self.files.items():
            if role not in self.adapter.roles:
                updated.append(entry)
        checksum = hashlib.sha256("\n".join(f"{f['role']}:{f['sha256']}" for f in updated if f.get("sha256")).encode()).hexdigest()
        if self.ctx.checkpoint.get("dataset_checksum") not in (None, checksum):
            raise ValidationFailed("checksum_mismatch", "dataset metadata changed since the job's first validation")
        DATASET_BYTES.set(total)
        async with self.ctx.pool.acquire() as conn:
            async with conn.transaction():
                await lock_catalog(conn)
                await self.ctx.save(conn, "validate")
                await db.execute(conn, "dataset_validated",
                    "UPDATE dataset SET files = $2, checksum = $3, status = CASE WHEN status = 'registered' THEN 'validated' "
                    "ELSE status END, validated_at = now() WHERE dataset_id = $1", self.dataset["dataset_id"], updated, checksum)
        self.files = {f["role"]: f for f in updated}
        self.ctx.checkpoint["dataset_checksum"] = checksum
        await self.ctx.complete("validate")

    # -------------------------------------------------------------- bronze
    async def bronze(self, role: str):
        stage = f"bronze:{role}"
        path = resolve_dataset_path(self.settings.dataset_root, self.files[role]["path"], self.settings.upload_root)
        state = self.ctx.checkpoint.setdefault("bronze", {}).setdefault(role, {"position": 0})
        progress = Progress(stage)
        for key in ("read", "written", "unchanged", "failed"):
            setattr(progress, key, state.get(key, 0))
        progress.read = state["position"]
        batch, failures, next_position = [], [], state["position"]
        iterator = self.adapter.iter_records(role, path, state["position"])
        try:
            for item in iterator:
                if isinstance(item, RecordRejected):
                    failures.append(item)
                    next_position = item.position + 1
                else:
                    batch.append(item)
                    next_position = item.position + 1
                if len(batch) + len(failures) >= self.settings.import_batch_size:
                    await self._flush_bronze(role, stage, batch, failures, next_position, state, progress)
                    batch, failures = [], []
            await self._flush_bronze(role, stage, batch, failures, next_position, state, progress)
        except DatasetFormatError as error:
            raise ValidationFailed("invalid_format", str(error)) from None
        async with self.ctx.pool.acquire() as conn:
            async with conn.transaction():
                await lock_catalog(conn)
                await self.ctx.save(conn, stage, progress)
                count = await db.fetchval(conn, "raw_count",
                    "SELECT count(*) FROM raw_record WHERE dataset_id = $1 AND record_role = $2", self.dataset["dataset_id"], role)
                await db.execute(conn, "dataset_counts",
                    "UPDATE dataset SET record_counts = record_counts || $2::jsonb WHERE dataset_id = $1",
                    self.dataset["dataset_id"], {role: count})
        progress.total = count
        await self.ctx.complete(stage, progress)

    async def _flush_bronze(self, role, stage, batch, failures, next_position, state, progress):
        if not batch and not failures and next_position == state["position"]:
            return
        externals, links, positions, hashes, payloads = [], [], [], [], []
        for record in batch:
            text = json.dumps(record.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            externals.append(record.external_id)
            links.append(record.link_key)
            positions.append(record.position)
            hashes.append(hashlib.sha256(text.encode("utf-8")).hexdigest())
            payloads.append(text)
        async with self.ctx.pool.acquire() as conn:
            async with self.ctx.transaction(conn, progress, state):
                await jobs.fence(conn, self.ctx.job_id, self.ctx.worker_id, self.ctx.job["attempt"],
                                 self.ctx.job["claim_token"])
                inserted = duplicates = 0
                if batch:
                    rows = await db.fetch(conn, "raw_insert",
                        "INSERT INTO raw_record (dataset_id, record_role, external_id, link_key, position, record_hash, "
                        "payload, job_id) SELECT $1, $2, x.e, x.l, x.p, x.h, x.j::jsonb, $3 FROM unnest($4::text[], "
                        "$5::text[], $6::int[], $7::text[], $8::text[]) AS x(e, l, p, h, j) "
                        "ON CONFLICT (dataset_id, record_role, external_id) DO NOTHING RETURNING external_id, position",
                        self.dataset["dataset_id"], role, self.ctx.job_id, externals, links, positions, hashes, payloads)
                    inserted = len(rows)
                    stored = {(r["external_id"], r["position"]) for r in rows}
                    skipped = [(e, p) for e, p in zip(externals, positions) if (e, p) not in stored]
                    if skipped:
                        # Same id at the same position = already stored by an earlier attempt (resume).
                        # A different position means the source file repeats the id.
                        existing = {(r["external_id"], r["position"]): r["record_hash"] for r in await db.fetch(conn, "raw_positions",
                            "SELECT external_id, position, record_hash FROM raw_record WHERE dataset_id = $1 AND record_role = $2 "
                            "AND external_id = ANY($3::text[])", self.dataset["dataset_id"], role, [e for e, _ in skipped])}
                        incoming_hashes = dict(zip(zip(externals, positions), hashes))
                        for external_id, position in skipped:
                            key = (external_id, position)
                            if key in existing and existing[key] != incoming_hashes[key]:
                                raise ValidationFailed("raw_checksum_mismatch", "resumed record differs from stored Bronze")
                            if key not in existing:
                                duplicates += 1
                                await jobs.record_failure(conn, self.ctx.job_id, stage, external_id, "duplicate_external_id",
                                    f"record at position {position} repeats an id already stored; it was not imported")
                for failure in failures:
                    await jobs.record_failure(conn, self.ctx.job_id, stage, failure.external_id, failure.reason,
                                              f"record at position {failure.position}: {failure.message}")
                progress.read = next_position
                progress.written += inserted
                progress.unchanged += len(batch) - inserted - duplicates
                progress.failed += len(failures) + duplicates
                state["position"] = next_position
                state.update({key: getattr(progress, key) for key in ("read", "written", "unchanged", "failed")})
                await self.ctx.save(conn, stage, progress)
        self.ctx.check_stop()
        IMPORT_RECORDS.labels(stage, "written").inc(inserted)
        IMPORT_RECORDS.labels(stage, "unchanged").inc(len(batch) - inserted - duplicates)
        IMPORT_RECORDS.labels(stage, "failed").inc(len(failures) + duplicates)

    # -------------------------------------------------------------- normalize
    async def normalize(self):
        stage = "normalize"
        dataset_id = self.dataset["dataset_id"]
        primary = self.adapter.primary_role
        state = self.ctx.checkpoint.setdefault("normalize", {"last_raw_id": 0, "orphans_last_raw_id": 0})
        async with self.ctx.pool.acquire() as conn:
            total = await db.fetchval(conn, "raw_count",
                "SELECT count(*) FROM raw_record WHERE dataset_id = $1 AND record_role = $2", dataset_id, primary)
            source_id = await db.fetchval(conn, "dataset_source", "SELECT source_id FROM dataset WHERE dataset_id = $1",
                                          dataset_id)
        progress = Progress(stage, total)
        previous = self.ctx.totals.get("normalize_partial", {})
        for key in ("read", "written", "unchanged", "failed", "values_rejected", "staged"):
            setattr(progress, key, previous.get(key, 0))
        secondary = [role for role in self.adapter.roles if role != primary]
        while True:
            async with self.ctx.pool.acquire() as conn:
                rows = await db.fetch(conn, "raw_batch",
                    "SELECT raw_record_id, external_id, payload FROM raw_record WHERE dataset_id = $1 AND record_role = $2 "
                    "AND raw_record_id > $3 ORDER BY raw_record_id LIMIT $4",
                    dataset_id, primary, state["last_raw_id"], self.settings.import_batch_size)
                if not rows:
                    break
                linked = {}
                for role in secondary:
                    keys = sorted({self.adapter.link_keys(r["payload"]).get(role) for r in rows} - {None})
                    linked[role] = {r["link_key"]: r["payload"] for r in await db.fetch(conn, "raw_linked",
                        "SELECT link_key, payload FROM raw_record WHERE dataset_id = $1 AND record_role = $2 "
                        "AND link_key = ANY($3::text[])", dataset_id, role, keys)}
            groups = []
            for row in rows:
                keys = self.adapter.link_keys(row["payload"])
                groups.append((row["external_id"], row["payload"], {role: linked[role].get(keys.get(role)) for role in secondary}))
            await self._normalize_batch(stage, source_id, groups, progress, state, "last_raw_id", rows[-1]["raw_record_id"])
        # Secondary records without a primary record (e.g. summary-only species).
        for role in getattr(self.adapter, "standalone_roles", ()):
            while True:
                async with self.ctx.pool.acquire() as conn:
                    rows = await db.fetch(conn, "raw_orphans",
                        "SELECT s.raw_record_id, s.external_id, s.payload FROM raw_record s WHERE s.dataset_id = $1 "
                        "AND s.record_role = $2 AND s.raw_record_id > $3 AND NOT EXISTS (SELECT 1 FROM raw_record p "
                        "WHERE p.dataset_id = $1 AND p.record_role = $4 AND p.link_key = s.link_key) "
                        "ORDER BY s.raw_record_id LIMIT $5", dataset_id, role, state["orphans_last_raw_id"], primary,
                        self.settings.import_batch_size)
                if not rows:
                    break
                groups = [(r["external_id"], None, {role: r["payload"]}) for r in rows]
                await self._normalize_batch(stage, source_id, groups, progress, state, "orphans_last_raw_id",
                                            rows[-1]["raw_record_id"])
        async with self.ctx.pool.acquire() as conn:
            rejected = await db.fetchval(conn, "bronze_rejected_count",
                "SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 AND stage LIKE 'bronze:%'", self.ctx.job_id)
        # Paired file records are not additional normalized plants; count only Bronze
        # rejections in addition to normalized groups, avoiding denominator dilution.
        failed, processed = progress.failed + rejected, progress.read + rejected
        if failed / max(processed, 1) > self.settings.import_max_failure_ratio:
            raise ValidationFailed("failure_ratio_exceeded",
                f"{failed} of {processed} records failed; limit is {self.settings.import_max_failure_ratio:.2%}")
        await self.ctx.complete(stage, progress)

    async def _normalize_batch(self, stage, source_id, groups, progress, state, cursor_key, cursor_value):
        normalized, failures, issues = [], [], []
        for external_id, primary, linked in groups:
            try:
                plant = self.adapter.normalize(primary, linked)
            except RecordRejected as error:
                failures.append((external_id, error.reason, error.message))
                continue
            except Exception as error:  # isolate unexpected mapping errors per record
                failures.append((external_id, "mapping_error", type(error).__name__))
                continue
            normalized.append(plant)
            issues.extend((plant.record_ref, issue) for issue in plant.issues)
        async with self.ctx.pool.acquire() as conn:
            async with self.ctx.transaction(conn, progress, state):
                await jobs.fence(conn, self.ctx.job_id, self.ctx.worker_id, self.ctx.job["attempt"],
                                 self.ctx.job["claim_token"])
                await db.executemany(conn, "stage_normalized",
                    "INSERT INTO catalog_import_stage (job_id, record_ref, payload) VALUES ($1, $2, $3) "
                    "ON CONFLICT (job_id, record_ref) DO UPDATE SET payload = EXCLUDED.payload",
                    [(self.ctx.job_id, plant.record_ref, asdict(plant)) for plant in normalized])
                stats = {"written": 0, "unchanged": 0}
                progress.staged += len(normalized)
                for external_id, reason, message in failures:
                    await jobs.record_failure(conn, self.ctx.job_id, stage, external_id, reason, message)
                for record_ref, issue in issues:
                    await jobs.record_failure(conn, self.ctx.job_id, stage, record_ref, f"value_{issue.reason}",
                        f"value of {issue.property} dropped{': ' + issue.detail if issue.detail else ''}")
                progress.read += len(groups)
                progress.written += stats["written"]
                progress.unchanged += stats["unchanged"]
                progress.failed += len(failures)
                progress.values_rejected += len(issues)
                state[cursor_key] = cursor_value
                self.ctx.totals["normalize_partial"] = {k: getattr(progress, k) for k in
                    ("read", "written", "unchanged", "failed", "values_rejected", "staged")}
                await self.ctx.save(conn, stage, progress)
        IMPORT_MISSING.inc(sum(len(properties.PROPERTIES) - len({o.code for o in plant.observations})
                               for plant in normalized))
        self.ctx.check_stop()
        IMPORT_RECORDS.labels(stage, "written").inc(stats["written"])
        IMPORT_RECORDS.labels(stage, "unchanged").inc(stats["unchanged"])
        IMPORT_RECORDS.labels(stage, "failed").inc(len(failures))


def staged_plant(payload):
    payload = dict(payload)
    for key, cls in (("names", NameEntry), ("references", Reference), ("observations", ObservationInput),
                     ("distributions", DistributionEntry), ("issues", Issue)):
        payload[key] = [cls(**entry) for entry in payload[key]]
    return NormalizedPlant(**payload)


async def quarantine_upstream_references(conn, ctx, source_id):
    """Retain ambiguous Trefle evidence without allowing it to reconcile identities.

    Run under the publication lock/transaction. SQL groups the whole stage, not
    just a writer batch; Python memory remains bounded by the import batch size.
    """
    adapter = await db.fetchval(conn, "quarantine_adapter",
        "SELECT adapter FROM dataset WHERE dataset_id = $1", ctx.job["dataset_id"])
    if adapter != "trefle":
        return
    await db.execute(conn, "quarantine_pairs", """
        CREATE TEMP TABLE catalog_quarantine_pairs ON COMMIT DROP AS
        WITH refs AS (
            SELECT c.payload->>'canonical_key' AS canonical_key, r->>'id_type' AS id_type,
                r->>'external_id' AS external_id
            FROM catalog_import_stage c
            CROSS JOIN LATERAL jsonb_array_elements(c.payload->'references') r
            WHERE c.job_id = $1
        )
        SELECT id_type, external_id FROM refs
        WHERE id_type = ANY($2::text[])
        GROUP BY id_type, external_id HAVING count(DISTINCT canonical_key) > 1
        UNION
        SELECT substring(e.id_type FROM 13), e.external_id FROM plant_external_id e
        WHERE e.source_id = $3 AND e.id_type = ANY($4::text[])
        """, ctx.job_id, ["gbif", "ipni", "powo", "wfo"], source_id,
        ["quarantined:" + kind for kind in ("gbif", "ipni", "powo", "wfo")])
    existing = await db.fetchval(conn, "quarantine_existing_identity", """
        SELECT EXISTS (SELECT 1 FROM plant_external_id e JOIN catalog_quarantine_pairs q
            USING (id_type, external_id) WHERE e.source_id = $1)
        """, source_id)
    if existing:
        raise FailedPrecondition("ambiguous upstream reference already exists in Silver; reconcile before importing",
                                 reason="identity_collision")
    await db.execute(conn, "quarantine_stage", """
        UPDATE catalog_import_stage c SET payload = jsonb_set(c.payload, '{references}', x.refs)
        FROM (
            SELECT s.record_ref, jsonb_agg(CASE WHEN q.id_type IS NOT NULL
                THEN jsonb_set(r.value, '{id_type}', to_jsonb('quarantined:' || q.id_type))
                ELSE r.value END ORDER BY r.ordinality) AS refs
            FROM catalog_import_stage s
            CROSS JOIN LATERAL jsonb_array_elements(s.payload->'references') WITH ORDINALITY r
            LEFT JOIN catalog_quarantine_pairs q ON q.id_type = r.value->>'id_type'
                AND q.external_id = r.value->>'external_id'
            WHERE s.job_id = $1 GROUP BY s.record_ref
            HAVING bool_or(q.id_type IS NOT NULL)
        ) x WHERE c.job_id = $1 AND c.record_ref = x.record_ref
        """, ctx.job_id)
    # One review marker per record; full reference metadata stays in stage/Silver
    # and original input stays in Bronze. NOT EXISTS makes retries idempotent.
    await db.execute(conn, "quarantine_review", """
        INSERT INTO catalog_job_failure (job_id, stage, external_id, reason_code, message)
        SELECT c.job_id, 'reference_review', c.record_ref, 'ambiguous_upstream_reference',
            'Upstream references retained as quarantined:<type>; human review required; not identity keys'
        FROM catalog_import_stage c WHERE c.job_id = $1
        AND EXISTS (SELECT 1 FROM jsonb_array_elements(c.payload->'references') r
            WHERE r->>'id_type' LIKE 'quarantined:%')
        AND NOT EXISTS (SELECT 1 FROM catalog_job_failure f WHERE f.job_id = c.job_id
            AND f.stage = 'reference_review' AND f.external_id = c.record_ref
            AND f.reason_code = 'ambiguous_upstream_reference')
        """, ctx.job_id)


class PublicationProgress:
    """Independent observations; deliberately cannot renew or replace a job claim."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.progress = Progress("publish:waiting")
        self.lock = asyncio.Lock()

    async def report(self):
        async with self.lock:
            payload = self.progress.as_dict()
            payload["totals"] = self.ctx.totals
            await db.execute(self.conn, "publication_progress", """
                INSERT INTO catalog_job_progress (job_id, claim_token, stage, progress, heartbeat_at)
                SELECT job_id, claim_token, $3, $4, clock_timestamp() FROM catalog_job
                WHERE job_id = $1 AND claim_token = $2 AND status = 'running'
                ON CONFLICT (job_id, claim_token) DO UPDATE SET stage = EXCLUDED.stage,
                    progress = EXCLUDED.progress, heartbeat_at = EXCLUDED.heartbeat_at
                """, self.ctx.job_id, self.ctx.job["claim_token"], self.progress.stage, payload, timeout=5)

    async def heartbeat(self):
        while True:
            await asyncio.sleep(min(5, self.ctx.settings.job_lease_seconds / 3))
            await self.report()

    def check(self):
        if self.task.done():
            self.task.result()

    async def phase(self, stage, total=0):
        self.check()
        self.progress = Progress(stage, total)
        await self.report()

    async def batch(self, count):
        self.check()
        self.progress.read += count
        await self.report()

    async def __aenter__(self):
        # A dedicated, bounded connection avoids starving a size-one worker pool.
        self.conn = await asyncio.wait_for(db.connect(self.ctx.settings, role="progress"), 5)
        try:
            await self.report()
        except BaseException:
            await self.conn.close()
            raise
        self.task = asyncio.create_task(self.heartbeat())
        return self

    async def __aexit__(self, *exc):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        await self.conn.close()


async def publish_version(ctx: JobContext, dataset_ids, notes, *, source_id=None):
    """Observe work separately; catalog changes and terminal success remain atomic."""
    async with PublicationProgress(ctx) as progress:
        return await _publish_version(ctx, dataset_ids, notes, source_id=source_id, progress=progress)



async def _publish_version(ctx, dataset_ids, notes, *, source_id, progress):
    async with ctx.pool.acquire() as conn:
        async with conn.transaction():
            await lock_catalog(conn)
            current = await jobs.get(conn, ctx.job_id)
            if current["status"] == "succeeded":
                return current["catalog_version_id"]
            await ctx.save(conn, "publish")

            await progress.phase("publish:prepare")
            if ctx.job["kind"] == "reindex":
                await db.execute(conn, "reindex_flag", "UPDATE plant SET needs_resolution = true "
                                 "WHERE lifecycle_status = 'active' AND NOT needs_resolution")
            if source_id is not None:
                await quarantine_upstream_references(conn, ctx, source_id)
                ambiguous = await db.fetchval(conn, "stage_identity_conflicts",
                    "SELECT EXISTS (SELECT 1 FROM catalog_import_stage c "
                    "CROSS JOIN LATERAL jsonb_array_elements(c.payload->'references') r "
                    "WHERE c.job_id = $1 AND r->>'id_type' = ANY($2::text[]) "
                    "GROUP BY r->>'id_type', r->>'external_id' "
                    "HAVING count(DISTINCT c.payload->>'canonical_key') > 1)",
                    ctx.job_id, sorted(silver.STABLE_ID_TYPES))
                if ambiguous:
                    raise FailedPrecondition("staged records disagree on a stable external identity", reason="identity_collision")
                last = ""
                counts = {"written": 0, "unchanged": 0}
                total = await db.fetchval(conn, "stage_total", "SELECT count(*) FROM catalog_import_stage WHERE job_id = $1",
                                          ctx.job_id)
                await progress.phase("publish:promote", total)
                while True:
                    rows = await db.fetch(conn, "stage_batch",
                        "SELECT record_ref, payload FROM catalog_import_stage WHERE job_id = $1 AND record_ref > $2 "
                        "ORDER BY record_ref LIMIT $3", ctx.job_id, last, ctx.settings.import_batch_size)
                    if not rows:
                        break
                    stats = await silver.write_plants(conn, source_id, dataset_ids[0], ctx.job_id,
                                                       [staged_plant(r["payload"]) for r in rows])
                    for key in counts:
                        counts[key] += stats[key]
                    last = rows[-1]["record_ref"]
                    await ctx.save(conn, "publish")
                    await progress.batch(len(rows))

            total = await db.fetchval(conn, "resolve_total", "SELECT count(*) FROM plant WHERE needs_resolution")
            await progress.phase("publish:resolve", total)
            # Resolve inside the publication lock, including concurrent service changes
            # committed before we acquired it. No dirty window between resolve/publish.
            while True:
                rows = await db.fetch(conn, "publish_resolve",
                    "SELECT plant_id FROM plant WHERE needs_resolution ORDER BY plant_id LIMIT $1",
                    ctx.settings.import_batch_size)
                if not rows:
                    break
                await resolver.resolve_plants(conn, [r["plant_id"] for r in rows])
                await ctx.save(conn, "publish")
                await progress.batch(len(rows))
            await progress.phase("publish:version")
            result = None
            try:
                result = await versioning.publish(conn, job_id=ctx.job_id, created_by=ctx.job["requested_by"],
                    dataset_ids=dataset_ids, notes=notes, retention=ctx.settings.version_retention_count,
                    worker_id=ctx.worker_id, attempt=ctx.job["attempt"])
            except versioning.NoChanges:
                pass
            if dataset_ids:
                await db.execute(conn, "dataset_imported", "UPDATE dataset SET status = 'imported' WHERE dataset_id = $1",
                                 dataset_ids[0])
            version_id = result["catalog_version_id"] if result else None
            await ctx.save(conn, "publish")
            # The API reads top-level counters, not the per-stage totals. Only expose
            # committed Silver writes; staged inputs alone must continue to report zero.
            committed_totals = copy.deepcopy(ctx.totals)
            if source_id is not None:
                committed_totals["normalize"].update(records_written=counts["written"], records_unchanged=counts["unchanged"])
            final_progress = dict(committed_totals["normalize"]) if source_id is not None else {}
            final_progress.update(totals=committed_totals, stage="done")
            progress.check()
            finished = await jobs.finish(conn, ctx.job_id, ctx.worker_id, "succeeded", catalog_version_id=version_id,
                progress=final_progress, stage="done", attempt=ctx.job["attempt"], claim_token=ctx.job["claim_token"])
            if not finished:
                raise jobs.LeaseLost()
            return version_id


class ReindexPipeline:
    def __init__(self, ctx: JobContext):
        self.ctx = ctx

    async def run(self):
        mode = self.ctx.options.get("mode", "search")
        timer = Timer()
        try:
            if mode == "full":
                return await self._full()
            await self._search()
            return None
        finally:
            REINDEX_DURATION.labels(mode).observe(timer.elapsed)

    async def _full(self):
        if self.ctx.options.get("skip_publish"):
            return None
        return await publish_version(self.ctx, [], "full reindex")

    async def _search(self):
        state = self.ctx.checkpoint.setdefault("search", {"plant_id": None, "seq": 0})
        progress = Progress("search")
        while True:
            async with self.ctx.pool.acquire() as conn:
                async with conn.transaction():
                    await lock_catalog(conn)
                    await self.ctx.save(conn, "search")
                    rows = await db.fetch(conn, "reindex_batch",
                        "SELECT plant_id, valid_from_seq FROM plant_version WHERE ($1::uuid IS NULL OR "
                        "(plant_id, valid_from_seq) > ($1::uuid, $2::bigint)) ORDER BY plant_id, valid_from_seq LIMIT $3",
                        state["plant_id"], state["seq"], self.ctx.settings.import_batch_size)
                    if not rows:
                        break
                    result = await db.execute(conn, "reindex_update",
                        "UPDATE plant_version v SET search_names = catalog_search_names(v.profile, v.scientific_name), "
                        "search_vector = catalog_search_vector(v.profile, v.scientific_name, v.family, v.genus) "
                        "FROM unnest($1::uuid[], $2::bigint[]) AS x(plant_id, seq) WHERE v.plant_id = x.plant_id "
                        "AND v.valid_from_seq = x.seq AND (v.search_names IS DISTINCT FROM catalog_search_names(v.profile, "
                        "v.scientific_name) OR v.search_vector IS DISTINCT FROM catalog_search_vector(v.profile, "
                        "v.scientific_name, v.family, v.genus))",
                        [r["plant_id"] for r in rows], [r["valid_from_seq"] for r in rows])
                    progress.read += len(rows)
                    progress.written += int(result.split()[-1])
                    progress.unchanged = progress.read - progress.written
                    state["plant_id"], state["seq"] = str(rows[-1]["plant_id"]), rows[-1]["valid_from_seq"]
                    await self.ctx.save(conn, "search", progress)
            self.ctx.check_stop()
        async with self.ctx.pool.acquire() as conn:
            # Maintenance outside a transaction block; PostgreSQL keeps B-tree/GIN/GiST
            # indexes current automatically, this refreshes planner statistics.
            for table in ("plant_version", "plant", "plant_name", "plant_property_observation"):
                await db.execute(conn, "reindex_analyze", f"VACUUM (ANALYZE) {table}", timeout=None)
            if self.ctx.options.get("rebuild_indexes"):
                await db.execute(conn, "reindex_rebuild", "REINDEX TABLE CONCURRENTLY plant_version", timeout=None)
        await self.ctx.complete("search", progress)


async def run_job(pool, settings, job, worker_id: str, stop_event: asyncio.Event | None = None) -> str:
    """Execute one claimed job to completion. Returns the final job status."""
    async with pool.acquire() as conn:
        persisted = await jobs.get(conn, job["job_id"])
        if persisted["status"] == "succeeded":
            return "succeeded"  # crash after atomic publication/finish
    ctx = JobContext(pool, settings, job, worker_id, stop_event)
    timer = Timer()
    JOBS_ACTIVE.inc()
    log(logger, logging.INFO, "job_started", job_id=str(ctx.job_id), kind=job["kind"], attempt=job["attempt"])
    status, error_code, message, version_id = "succeeded", None, None, None
    try:
        if job["kind"] in ("import", "reprocess"):
            version_id = await ImportPipeline(ctx).run()
        elif job["kind"] == "reindex":
            version_id = await ReindexPipeline(ctx).run()
        else:
            raise ValidationFailed("unknown_kind", "unsupported job kind")
    except jobs.JobCancelled:
        status, error_code, message = "cancelled", "cancelled", "cancelled on request"
    except jobs.LeaseLost:
        log(logger, logging.WARNING, "job_lease_lost", job_id=str(ctx.job_id))
        JOBS_ACTIVE.dec()
        return "lease_lost"
    except ShutdownRequested:
        async with pool.acquire() as conn:
            await jobs.release(conn, ctx.job_id, worker_id, claim_token=job["claim_token"])
        log(logger, logging.INFO, "job_released", job_id=str(ctx.job_id), reason="shutdown")
        JOBS_ACTIVE.dec()
        return "released"
    except ValidationFailed as error:
        status, error_code, message = "failed", error.code, str(error)
    except CatalogError as error:
        status, error_code, message = "failed", error.reason, str(error)
    except Exception as error:
        logger.exception("job_failed", extra={"fields": {"job_id": str(ctx.job_id)}})
        status, error_code, message = "failed", "internal_error", type(error).__name__
    async with pool.acquire() as conn:
        persisted = await jobs.get(conn, ctx.job_id)
        if persisted["status"] == "succeeded":
            status, error_code = "succeeded", None
        else:
            finished = await jobs.finish(conn, ctx.job_id, worker_id, status, error_code=error_code, error_message=message,
                catalog_version_id=version_id, attempt=job["attempt"], claim_token=job["claim_token"],
                                allow_expired_failure=status in ("failed", "cancelled"),
                progress={**(persisted["progress"] or {}),
                          "totals": (persisted["progress"] or {}).get("totals", ctx.totals),
                          "stage": "done" if status == "succeeded" else status},
                stage="done" if status == "succeeded" else persisted["stage"])
            if not finished:
                status = "lease_lost"
    JOB_DURATION.labels(job["kind"], status).observe(timer.elapsed)
    JOBS_ACTIVE.dec()
    log(logger, logging.INFO if status == "succeeded" else logging.WARNING, "job_finished", job_id=str(ctx.job_id),
        status=status, error_code=error_code, seconds=round(timer.elapsed, 2))
    return status
