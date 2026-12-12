"""Catalog versions: resolution, atomic publication and retention (gold layer).

A version is published in ONE transaction that (1) closes `plant_version` rows whose
plant changed or left the catalog, (2) inserts rows for new/changed plants, (3) checks
integrity and (4) marks the version published. A failure rolls everything back, so the
previously published version stays untouched and complete. Unchanged plants are shared
between versions through validity ranges instead of being copied.
"""
from __future__ import annotations

import re
import uuid

from . import db, properties, jobs
from .errors import FailedPrecondition, InvalidArgument, NotFound
from .synchronization import BUILD_LOCK_KEY, lock_catalog
ELIGIBLE = ("p.lifecycle_status = 'active' AND p.visibility = 'public' "
            "AND (p.origin <> 'user' OR p.review_status = 'verified') AND p.profile_hash IS NOT NULL")
_COLUMNS = [p.code for p in properties.COLUMN_PROPERTIES]
INSERT_SQL = (
    "INSERT INTO plant_version (plant_id, valid_from_seq, profile_hash, scientific_name, name_sort, common_name, "
    "family, genus, rank, origin, " + ", ".join(_COLUMNS) + ", available_properties, source_codes, native_region_codes, "
    "search_names, search_vector, profile) "
    "SELECT p.plant_id, $1, p.profile_hash, p.scientific_name, p.canonical_key, p.common_name, p.family, p.genus, "
    "p.rank, p.origin, " + ", ".join("p." + c for c in _COLUMNS) + ", "
    "ARRAY(SELECT jsonb_object_keys(p.profile->'properties') ORDER BY 1), "
    "ARRAY(SELECT DISTINCT s FROM jsonb_array_elements_text(p.profile->'sources') AS s ORDER BY 1), "
    "ARRAY(SELECT DISTINCT d->>'region_code' FROM jsonb_array_elements(p.profile->'distributions') AS d "
    "      WHERE d->>'establishment' = 'native' AND d->>'region_code' <> '' ORDER BY 1), "
    "catalog_search_names(p.profile, p.scientific_name), "
    "catalog_search_vector(p.profile, p.scientific_name, p.family, p.genus), p.profile "
    "FROM catalog_publish_todo t JOIN plant p ON p.plant_id = t.plant_id")
# The plants to insert are determined BEFORE inserting. Selecting them inside the INSERT
# (anti-join against plant_version) lets the planner choose a nested loop that rescans
# the growing plant_version heap per row: quadratic, and hours for 50k plants on the
# first version where the table statistics say "empty".
TODO_SQL = (
    "CREATE TEMP TABLE catalog_publish_todo ON COMMIT DROP AS SELECT p.plant_id FROM plant p "
    f"WHERE {ELIGIBLE} AND NOT EXISTS (SELECT 1 FROM plant_version v "
    "WHERE v.plant_id = p.plant_id AND v.valid_to_seq IS NULL)")
CLOSE_SQL = (
    "UPDATE plant_version v SET valid_to_seq = $1 FROM plant p WHERE v.plant_id = p.plant_id "
    f"AND v.valid_to_seq IS NULL AND NOT ({ELIGIBLE} AND p.profile_hash = v.profile_hash)")
VERSION_COLUMNS = ("catalog_version_id, seq, label, status, snapshot_at, created_at, published_at, dataset_ids, "
                   "plant_count, changed_count, removed_count, notes, stats")
_LABEL = re.compile(r"^v?(\d{1,12})$")


class NoChanges(Exception):
    """Nothing differs from the latest published version; no version is created."""


async def latest(conn):
    return await db.fetchrow(conn, "version_latest",
        f"SELECT {VERSION_COLUMNS} FROM catalog_version WHERE status = 'published' ORDER BY seq DESC LIMIT 1")


async def resolve_version(conn, value: str | None, allow_unpublished: bool = False):
    """Resolve "", "latest", "v12", "12" or a version UUID to a catalog_version row."""
    text = (value or "").strip()
    if text in ("", "latest"):
        row = await latest(conn)
        if row is None:
            raise NotFound("no published catalog version")
        return row
    match = _LABEL.fullmatch(text)
    if match:
        row = await db.fetchrow(conn, "version_by_seq", f"SELECT {VERSION_COLUMNS} FROM catalog_version WHERE seq = $1",
                                int(match.group(1)))
    else:
        try:
            version_id = uuid.UUID(text)
        except ValueError:
            raise InvalidArgument("catalog_version", "invalid_catalog_version") from None
        row = await db.fetchrow(conn, "version_by_id",
                                f"SELECT {VERSION_COLUMNS} FROM catalog_version WHERE catalog_version_id = $1", version_id)
    if row is None:
        raise NotFound("catalog version not found")
    if row["status"] == "retired":
        raise NotFound("catalog version has been retired by the retention policy")
    if row["status"] != "published" and not allow_unpublished:
        raise NotFound("catalog version is not published")
    return row


async def publish(conn, *, job_id=None, created_by=None, dataset_ids=(), notes=None, retention: int = 10,
                  allow_empty: bool = False, worker_id=None, attempt=None) -> dict:
    """Build and atomically publish the next version from resolved plant heads."""
    async with conn.transaction():
        await lock_catalog(conn)
        if job_id is not None:
            existing = await db.fetchrow(conn, "version_by_job",
                f"SELECT {VERSION_COLUMNS} FROM catalog_version WHERE job_id = $1 "
                "AND status IN ('published', 'retired') ORDER BY seq DESC LIMIT 1", job_id)
            if existing is not None:
                return dict(existing)
            if worker_id is None:
                raise FailedPrecondition("job publication requires a fenced worker claim")
            await jobs.fence(conn, job_id, worker_id, attempt)
        unsafe_legacy = await db.fetchval(conn, "publication_legacy_safety",
            "SELECT EXISTS (SELECT 1 FROM catalog_job WHERE kind IN ('import', 'reprocess') "
            "AND checkpoint ? 'normalize' AND NOT checkpoint ? 'import_staging_v1' "
            "AND (status <> 'succeeded' OR options @> '{\"skip_publish\":true}'::jsonb))")
        if unsafe_legacy:
            raise FailedPrecondition("legacy in-place import changes require reconciliation before publication",
                                     reason="legacy_import_reconciliation_required")
        await check_publication_licenses(conn, dataset_ids)
        dirty = await db.fetchval(conn, "version_dirty",
            f"SELECT count(*) FROM plant p WHERE p.needs_resolution AND {ELIGIBLE.replace(' AND p.profile_hash IS NOT NULL', '')}")
        if dirty:
            raise FailedPrecondition(f"{dirty} catalog plants still need resolution")
        seq = await db.fetchval(conn, "version_next", "SELECT COALESCE(max(seq), 0) + 1 FROM catalog_version")
        version_id = uuid.uuid4()
        await db.execute(conn, "version_insert",
            "INSERT INTO catalog_version (catalog_version_id, seq, label, status, snapshot_at, job_id, created_by, "
            "dataset_ids, notes) VALUES ($1, $2, $3, 'building', now(), $4, $5, $6::uuid[], $7)",
            version_id, seq, f"v{seq}", job_id, created_by, list(dataset_ids), notes)
        closed = int((await db.execute(conn, "version_close", CLOSE_SQL, seq, timeout=None)).split()[-1])
        # Publishing twice inside one outer transaction must not collide (ON COMMIT DROP).
        await db.execute(conn, "version_todo_drop", "DROP TABLE IF EXISTS pg_temp.catalog_publish_todo")
        await db.execute(conn, "version_todo", TODO_SQL, timeout=None)
        await db.execute(conn, "version_todo_analyze", "ANALYZE catalog_publish_todo", timeout=None)
        inserted = int((await db.execute(conn, "version_build", INSERT_SQL, seq, timeout=None)).split()[-1])
        if inserted + closed > 5000:
            # Large builds (especially the first) leave planner statistics describing an
            # empty or much smaller table; refresh them before later queries plan on them.
            await db.execute(conn, "version_analyze", "ANALYZE plant_version", timeout=None)
        has_previous = await db.fetchval(conn, "version_has_previous",
            "SELECT EXISTS (SELECT 1 FROM catalog_version WHERE status = 'published')")
        if closed == 0 and inserted == 0 and has_previous and not allow_empty:
            raise NoChanges()
        current = await db.fetchval(conn, "version_count",
            "SELECT count(*) FROM plant_version WHERE valid_to_seq IS NULL")
        eligible = await db.fetchval(conn, "version_eligible", f"SELECT count(*) FROM plant p WHERE {ELIGIBLE}")
        if current != eligible:
            raise FailedPrecondition(f"integrity check failed: {current} published rows for {eligible} eligible plants")
        invalid = await db.fetchval(conn, "version_invalid",
            "SELECT count(*) FROM plant_version WHERE valid_from_seq = $1 AND (scientific_name = '' OR profile_hash = '')", seq)
        if invalid:
            raise FailedPrecondition("integrity check failed: rows without identity")
        replaced = await db.fetchval(conn, "version_replaced",
            "SELECT count(*) FROM plant_version v WHERE v.valid_to_seq = $1 AND EXISTS (SELECT 1 FROM plant_version n "
            "WHERE n.plant_id = v.plant_id AND n.valid_from_seq = $1)", seq)
        stats = {"inserted": inserted, "closed": closed, "replaced": replaced}
        await db.execute(conn, "version_publish",
            "UPDATE catalog_version SET status = 'published', published_at = now(), plant_count = $2, "
            "changed_count = $3, removed_count = $4, stats = $5 WHERE catalog_version_id = $1",
            version_id, current, inserted, closed - replaced, stats)
        await db.execute(conn, "outbox_insert",
            "INSERT INTO catalog_outbox (event_type, aggregate_type, aggregate_id, payload) "
            "VALUES ('catalog.version.published', 'catalog_version', $1, $2)",
            str(version_id), {"version": f"v{seq}", "sequence": seq, "plant_count": current,
                              "changed_count": inserted, "removed_count": closed - replaced})
        if job_id is not None:
            await jobs.fence(conn, job_id, worker_id, attempt)
            await db.execute(conn, "version_associate_job",
                "UPDATE catalog_job SET catalog_version_id = $2 WHERE job_id = $1", job_id, version_id)
        await apply_retention(conn, retention)
        return {"catalog_version_id": version_id, "seq": seq, "label": f"v{seq}", "plant_count": current,
                "changed_count": inserted, "removed_count": closed - replaced}


async def check_publication_licenses(conn, dataset_ids=()):
    """Fail closed; a registered dataset is not evidence of permission to distribute."""
    blocked_dataset = await db.fetchval(conn, "publication_dataset_license",
        "SELECT EXISTS (SELECT 1 FROM dataset d JOIN data_source s USING (source_id) "
        "WHERE d.dataset_id = ANY($1::uuid[]) AND (NOT d.redistribution_allowed OR NOT s.redistribution_allowed))",
        list(dataset_ids))
    blocked = await db.fetchval(conn, "publication_license",
        "WITH public_plants AS (SELECT p.plant_id FROM plant p WHERE " + ELIGIBLE + "), "
        "provenance AS ("
        "SELECT n.plant_id, n.source_id, NULL::uuid AS dataset_id FROM plant_name n WHERE n.status = 'active' UNION ALL "
        "SELECT e.plant_id, e.source_id, e.dataset_id FROM plant_external_id e UNION ALL "
        "SELECT d.plant_id, d.source_id, NULL::uuid FROM plant_distribution d UNION ALL "
        "SELECT o.plant_id, o.source_id, o.dataset_id FROM plant_property_observation o "
        "WHERE o.superseded_at IS NULL AND o.status = 'active' UNION ALL "
        "SELECT o.plant_id, o.source_id, e.dataset_id FROM plant_property_observation o "
        "JOIN catalog_observation_dataset e USING (observation_id) "
        "WHERE o.superseded_at IS NULL AND o.status = 'active') "
        "SELECT EXISTS (SELECT 1 FROM provenance x JOIN public_plants p USING (plant_id) "
        "JOIN data_source s USING (source_id) LEFT JOIN dataset d USING (dataset_id) "
        "WHERE NOT s.redistribution_allowed OR (d.dataset_id IS NOT NULL AND NOT d.redistribution_allowed))")
    if blocked_dataset or blocked:
        raise FailedPrecondition("public publication requires redistribution permission for every source and dataset",
                                 reason="redistribution_not_allowed")


async def apply_retention(conn, keep: int) -> int:
    """Retire/purge under the same lock as publication, including standalone calls."""
    async with conn.transaction():
        await lock_catalog(conn)
        return await _apply_retention(conn, keep)


async def _apply_retention(conn, keep: int) -> int:
    retired = await db.execute(conn, "version_retire",
        "UPDATE catalog_version SET status = 'retired', retired_at = now() WHERE status = 'published' AND seq < "
        "(SELECT min(seq) FROM (SELECT seq FROM catalog_version WHERE status = 'published' ORDER BY seq DESC LIMIT $1) k)",
        keep)
    oldest = await db.fetchval(conn, "version_oldest",
        "SELECT min(seq) FROM catalog_version WHERE status = 'published'")
    if oldest is not None:
        await db.execute(conn, "version_purge",
            "DELETE FROM plant_version WHERE valid_to_seq IS NOT NULL AND valid_to_seq <= $1", oldest)
    return int(retired.split()[-1])


async def record_failed(conn, job_id, created_by, notes: str) -> None:
    """Keep an auditable record of a failed build without touching published data."""
    async with conn.transaction():
        await db.execute(conn, "version_lock", "SELECT pg_advisory_xact_lock($1)", BUILD_LOCK_KEY)
        seq = await db.fetchval(conn, "version_next", "SELECT COALESCE(max(seq), 0) + 1 FROM catalog_version")
        await db.execute(conn, "version_failed",
            "INSERT INTO catalog_version (catalog_version_id, seq, label, status, snapshot_at, job_id, created_by, notes) "
            "VALUES ($1, $2, $3, 'failed', now(), $4, $5, $6)", uuid.uuid4(), seq, f"v{seq}", job_id, created_by, notes[:500])
