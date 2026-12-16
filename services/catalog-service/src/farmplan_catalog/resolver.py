"""Canonical profile resolution for flagged plants (silver -> resolved plant head)."""
from __future__ import annotations

from decimal import Decimal

from . import db, properties
from .resolution import Observation, build_profile, column_values, resolve
from .synchronization import lock_catalog
from .errors import NotFound

CATALOG_STATUSES = frozenset({"active"})
OWNER_STATUSES = frozenset({"active", "private", "pending"})
IDENTITY_FIELDS = ("scientific_name", "common_name", "family", "family_common_name", "genus", "rank", "author",
                   "publication_year", "bibliography", "origin")
_UPDATE_SQL = ("UPDATE plant SET " + ", ".join(f"{p.code} = ${i}" for i, p in enumerate(properties.COLUMN_PROPERTIES, start=2))
               + f", profile = ${len(properties.COLUMN_PROPERTIES) + 2}, profile_hash = ${len(properties.COLUMN_PROPERTIES) + 3}, "
               "needs_resolution = false WHERE plant_id = $1")


def _column_param(definition, value):
    if value is None:
        return None
    if definition.value_type == "number":
        return Decimal(str(value))
    if definition.value_type == "integer":
        return int(value)
    if definition.value_type in ("text_list", "month_list"):
        return [int(v) for v in value] if definition.value_type == "month_list" else [str(v) for v in value]
    return value


def observation_from_row(row) -> Observation:
    return Observation(observation_id=row["observation_id"], property_code=row["property_code"], value=row["value"],
                       unit=row["unit"], source=row["source"], source_priority=row["priority"],
                       source_kind=row["kind"], quality=row["quality"], recorded_at=row["recorded_at"],
                       status=row["status"])


OBSERVATIONS_SQL = (
    "SELECT o.observation_id, o.plant_id, o.property_code, o.value, o.unit, o.quality, o.recorded_at, o.status, "
    "o.owner_id, s.code AS source, s.priority, s.kind FROM plant_property_observation o "
    "JOIN data_source s ON s.source_id = o.source_id "
    "WHERE o.plant_id = ANY($1::uuid[]) AND o.superseded_at IS NULL AND o.status = ANY($2::text[])")


async def load_context(conn, plant_ids):
    """Names, references and distributions for profile building."""
    names, refs, dists = {}, {}, {}
    for row in await db.fetch(conn, "resolve_names",
            "SELECT DISTINCT n.plant_id, n.name, n.kind, n.language, s.code AS source FROM plant_name n "
            "JOIN data_source s ON s.source_id = n.source_id WHERE n.plant_id = ANY($1::uuid[]) AND n.status = 'active'",
            plant_ids):
        names.setdefault(row["plant_id"], []).append(
            {"name": row["name"], "kind": row["kind"], "language": row["language"], "source": row["source"]})
    for row in await db.fetch(conn, "resolve_refs",
            "SELECT e.plant_id, s.code AS source, e.id_type, e.external_id, e.url, e.citation, e.license, e.license_url "
            "FROM plant_external_id e JOIN data_source s ON s.source_id = e.source_id WHERE e.plant_id = ANY($1::uuid[])",
            plant_ids):
        refs.setdefault(row["plant_id"], []).append({k: row[k] for k in (
            "source", "id_type", "external_id", "url", "citation", "license", "license_url")})
    for row in await db.fetch(conn, "resolve_dists",
            "SELECT DISTINCT d.plant_id, d.region, d.region_code, d.establishment, s.code AS source "
            "FROM plant_distribution d JOIN data_source s ON s.source_id = d.source_id WHERE d.plant_id = ANY($1::uuid[])",
            plant_ids):
        dists.setdefault(row["plant_id"], []).append({k: row[k] for k in ("region", "region_code", "establishment", "source")})
    return names, refs, dists


async def resolve_plants(conn, plant_ids) -> int:
    """Re-resolve the given plants inside the caller's transaction (rows are locked)."""
    if not plant_ids:
        return 0
    await lock_catalog(conn)
    plants = await db.fetch(conn, "resolve_lock",
        "SELECT plant_id, owner_id, visibility, review_status, " + ", ".join(IDENTITY_FIELDS) + " FROM plant WHERE plant_id = ANY($1::uuid[]) "
        "ORDER BY plant_id FOR UPDATE", list(plant_ids))
    ids = [row["plant_id"] for row in plants]
    observations = {}
    for row in await db.fetch(conn, "resolve_observations", OBSERVATIONS_SQL, ids, list(OWNER_STATUSES)):
        observations.setdefault(row["plant_id"], []).append(row)
    names, refs, dists = await load_context(conn, ids)
    updates = []
    for plant in plants:
        is_user_plant = plant["origin"] == "user"
        shared = not is_user_plant or (plant["visibility"] == "public" and plant["review_status"] == "verified")
        statuses = CATALOG_STATUSES if shared else OWNER_STATUSES
        rows = eligible_observations(observations.get(plant["plant_id"], []), plant["owner_id"], shared=shared)
        resolved = resolve([observation_from_row(r) for r in rows], statuses)
        identity = {k: plant[k] for k in IDENTITY_FIELDS}
        profile, digest = build_profile(identity, resolved, names.get(plant["plant_id"], []),
                                        refs.get(plant["plant_id"], []), dists.get(plant["plant_id"], []))
        columns = column_values(resolved)
        updates.append((plant["plant_id"], *[_column_param(p, columns[p.code]) for p in properties.COLUMN_PROPERTIES],
                        profile, digest))
    if updates:
        await db.executemany(conn, "resolve_update", _UPDATE_SQL, updates)
    return len(updates)


def eligible_observations(rows, owner_id, *, shared):
    """Never include another owner's pending/private values, even on a user plant."""
    return [r for r in rows if r["status"] == "active" or
            (not shared and owner_id is not None and r["owner_id"] == owner_id
             and r["status"] in {"private", "pending"})]


async def load_owner_profile(conn, plant_id, owner_id):
    """Read-only overlay for an authenticated plant owner; never persisted as Gold.

    Callers must still authorize the transport identity. A moderator is not the owner.
    """
    plant = await db.fetchrow(conn, "owner_profile_plant",
        "SELECT plant_id, owner_id, " + ", ".join(IDENTITY_FIELDS) +
        " FROM plant WHERE plant_id = $1 AND owner_id = $2 AND lifecycle_status = 'active'", plant_id, owner_id)
    if plant is None:
        raise NotFound("plant not found")
    rows = await db.fetch(conn, "owner_profile_observations", OBSERVATIONS_SQL, [plant_id], list(OWNER_STATUSES))
    rows = eligible_observations(rows, plant["owner_id"], shared=False)
    resolved = resolve([observation_from_row(r) for r in rows], OWNER_STATUSES)
    names, refs, dists = await load_context(conn, [plant_id])
    profile, _ = build_profile({k: plant[k] for k in IDENTITY_FIELDS}, resolved,
        names.get(plant_id, []), refs.get(plant_id, []), dists.get(plant_id, []))
    return profile


async def resolve_pending(pool, batch_size: int = 500, on_batch=None) -> int:
    """Resolve all flagged plants in keyset batches (one transaction per batch)."""
    total, last = 0, None
    while True:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await lock_catalog(conn)
                ids = await db.fetch(conn, "resolve_pending",
                    "SELECT plant_id FROM plant WHERE needs_resolution AND ($1::uuid IS NULL OR plant_id > $1) "
                    "ORDER BY plant_id LIMIT $2", last, batch_size)
                if not ids:
                    return total
                plant_ids = [r["plant_id"] for r in ids]
                total += await resolve_plants(conn, plant_ids)
                last = plant_ids[-1]
        if on_batch is not None:
            await on_batch(total)
