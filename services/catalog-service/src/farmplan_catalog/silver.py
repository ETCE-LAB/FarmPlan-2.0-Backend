"""Silver layer writer: idempotent batch upserts of normalized plants.

All writes for one batch run in the caller's transaction. Re-processing identical input
produces no changes (no new revisions, no churn). Changed source values supersede the
previous observation revision instead of overwriting it, and every touched plant is
flagged for canonical re-resolution in the same transaction.
"""
from __future__ import annotations

import uuid
from collections import OrderedDict

from . import db
from .adapters.base import NormalizedPlant
from .normalize import canonical_key, to_json_value
from .resolution import canonical_json
from .synchronization import lock_catalog
from .errors import FailedPrecondition

# Taxon-level references and mutable slugs are not species identities.
STABLE_ID_TYPES = frozenset({"trefle_species", "trefle_plant", "treeline_source_id", "powo", "ipni", "gbif", "wfo"})


def _identity(plant: NormalizedPlant, family_id, genus_id):
    return (plant.scientific_name, plant.common_name, plant.family, plant.family_common_name, plant.genus,
            family_id, genus_id, plant.rank, plant.author, plant.publication_year, plant.bibliography)


IDENTITY_COLUMNS = ("scientific_name", "common_name", "family", "family_common_name", "genus", "family_id",
                    "genus_id", "rank", "author", "publication_year", "bibliography")


async def _taxa(conn, plants):
    families = OrderedDict()
    for plant in plants:
        if plant.family and plant.family not in families:
            families[plant.family] = plant.family_common_name
    if families:
        await db.executemany(conn, "taxon_insert",
            "INSERT INTO taxon (taxon_id, rank, name, common_name) VALUES ($1, 'family', $2, $3) "
            "ON CONFLICT (rank, name) DO NOTHING", [(uuid.uuid4(), name, common) for name, common in families.items()])
    family_ids = {r["name"]: r["taxon_id"] for r in await db.fetch(conn, "taxon_select",
        "SELECT taxon_id, name FROM taxon WHERE rank = 'family' AND name = ANY($1::text[])", list(families))}
    genera = OrderedDict()
    for plant in plants:
        if plant.genus and plant.genus not in genera:
            genera[plant.genus] = family_ids.get(plant.family)
    if genera:
        await db.executemany(conn, "taxon_insert",
            "INSERT INTO taxon (taxon_id, rank, name, parent_id) VALUES ($1, 'genus', $2, $3) "
            "ON CONFLICT (rank, name) DO NOTHING", [(uuid.uuid4(), name, parent) for name, parent in genera.items()])
    genus_ids = {r["name"]: r["taxon_id"] for r in await db.fetch(conn, "taxon_select",
        "SELECT taxon_id, name FROM taxon WHERE rank = 'genus' AND name = ANY($1::text[])", list(genera))}
    return family_ids, genus_ids


async def _check_reviewed_identities(conn, plants):
    """Fail closed before source writes can undo a review or create its old identity anew."""
    references = [(index, ref.id_type, ref.external_id) for index, plant in enumerate(plants, start=1)
                  for ref in plant.references if ref.id_type in STABLE_ID_TYPES]
    ref_columns = list(zip(*references)) if references else ([], [], [])
    rows = await db.fetch(conn, "reviewed_identity_preflight", """
        WITH incoming AS (
            SELECT * FROM unnest($1::text[]) WITH ORDINALITY AS i(canonical_key, ordinal)
        ), source_refs AS (
            SELECT * FROM unnest($2::integer[], $3::text[], $4::text[]) AS r(ordinal, id_type, external_id)
        ), targets AS (
            SELECT i.ordinal, p.plant_id FROM incoming i JOIN plant p USING (canonical_key)
                WHERE p.origin <> 'user'
            UNION
            SELECT r.ordinal, e.plant_id FROM source_refs r JOIN plant_external_id e
                ON e.id_type = r.id_type AND e.external_id = r.external_id
            UNION
            SELECT i.ordinal, n.plant_id FROM incoming i JOIN plant_name n ON n.name_key = i.canonical_key
                WHERE n.status = 'active' AND n.kind IN ('scientific', 'synonym')
        )
        SELECT DISTINCT ON (t.ordinal, c.plant_id, f.key)
            t.ordinal, f.key AS field, f.value #>> '{}' AS reviewed_value,
            p.scientific_name, p.common_name, p.family, p.genus
        FROM targets t JOIN plant p USING (plant_id)
        JOIN plant_contribution c USING (plant_id)
        CROSS JOIN LATERAL jsonb_each(c.payload) f
        WHERE c.kind = 'correction' AND c.status = 'approved'
            AND f.key = ANY($5::text[]) AND jsonb_typeof(f.value) = 'string'
            AND btrim(f.value #>> '{}') <> ''
        ORDER BY t.ordinal, c.plant_id, f.key, c.reviewed_at DESC NULLS LAST,
            c.updated_at DESC, c.contribution_id DESC
        """, [plant.canonical_key for plant in plants], *[list(c) for c in ref_columns],
        ["scientific_name", "common_name", "family", "genus"])
    # References can be reused by another source; ambiguity involving a reviewed
    # identity is a reconciliation case, not permission to insert a second UUID.
    for row in rows:
        field, reviewed = row["field"], row["reviewed_value"]
        if row[field] != reviewed or getattr(plants[row["ordinal"] - 1], field) != reviewed:
            raise FailedPrecondition(
                f"source {field} conflicts with an approved identity correction; "
                "reconcile the approved identity and source before importing",
                reason="reviewed_identity_conflict", path=f"identity.{field}")


async def _reconcile_identities(conn, source_id, plants):
    """Keep UUIDs on renames; ambiguous references require explicit human reconciliation."""
    incoming = {}
    for plant in plants:
        for ref in plant.references:
            if ref.id_type not in STABLE_ID_TYPES:
                continue
            pair = (ref.id_type, ref.external_id)
            if pair in incoming and incoming[pair] != plant.canonical_key:
                raise FailedPrecondition("one stable identity has conflicting names", reason="identity_collision")
            incoming[pair] = plant.canonical_key
    pairs = set(incoming)
    if not pairs:
        return set()
    columns = list(zip(*sorted(pairs)))
    rows = await db.fetch(conn, "identity_references",
        "SELECT e.id_type, e.external_id, p.plant_id, p.canonical_key, p.origin FROM plant_external_id e "
        "JOIN plant p USING (plant_id) JOIN unnest($2::text[], $3::text[]) x(id_type, external_id) "
        "ON e.id_type = x.id_type AND e.external_id = x.external_id WHERE e.source_id = $1",
        source_id, list(columns[0]), list(columns[1]))
    lookup = {}
    for row in rows:
        lookup.setdefault((row["id_type"], row["external_id"]), {})[row["plant_id"]] = row
    by_key, by_id = {}, {}
    for plant in plants:
        candidates = {}
        for ref in plant.references:
            if ref.id_type in STABLE_ID_TYPES:
                candidates.update(lookup.get((ref.id_type, ref.external_id), {}))
        if len(candidates) > 1:
            raise FailedPrecondition("stable external identifiers map to multiple plants", reason="identity_collision")
        if not candidates:
            continue
        plant_id, row = next(iter(candidates.items()))
        if (plant.canonical_key in by_key and by_key[plant.canonical_key]["plant_id"] != plant_id) or \
                (plant_id in by_id and by_id[plant_id] != plant.canonical_key):
            raise FailedPrecondition("conflicting scientific names for a stable identity", reason="identity_collision")
        by_key[plant.canonical_key] = row
        by_id[plant_id] = plant.canonical_key
    targets = {r["canonical_key"]: r["plant_id"] for r in await db.fetch(conn, "identity_targets",
        "SELECT canonical_key, plant_id FROM plant WHERE origin <> 'user' AND canonical_key = ANY($1::text[])",
        list(by_key))}
    renamed = set()
    for key, row in by_key.items():
        if key in targets and targets[key] != row["plant_id"]:
            raise FailedPrecondition("renamed identity collides with an existing plant", reason="identity_collision")
        if key != row["canonical_key"]:
            if row["origin"] != "imported":
                raise FailedPrecondition("an import cannot rename a curated identity", reason="identity_collision")
            await db.execute(conn, "identity_rename",
                "UPDATE plant SET canonical_key = $2, needs_resolution = true, revision = revision + 1, updated_at = now() "
                "WHERE plant_id = $1", row["plant_id"], key)
            renamed.add(row["plant_id"])
    return renamed


async def write_plants(conn, source_id: str, dataset_id, job_id, plants: list[NormalizedPlant]) -> dict:
    """Persist a batch of normalized plants from one source. Returns change statistics."""
    if not plants:
        return {"written": 0, "unchanged": 0}
    await lock_catalog(conn)
    source_id = uuid.UUID(str(source_id))
    await _check_reviewed_identities(conn, plants)
    renamed = await _reconcile_identities(conn, source_id, plants)
    family_ids, genus_ids = await _taxa(conn, plants)

    # ---- plant identities (duplicate detection by canonical key)
    representatives = OrderedDict()
    for plant in sorted(plants, key=lambda p: (p.canonical_key, p.record_ref)):
        representatives.setdefault(plant.canonical_key, plant)
    keys = list(representatives)
    select_sql = ("SELECT plant_id, canonical_key, origin, " + ", ".join(IDENTITY_COLUMNS) +
                  " FROM plant WHERE origin <> 'user' AND canonical_key = ANY($1::text[])")
    existing = {r["canonical_key"]: r for r in await db.fetch(conn, "plant_by_key", select_sql, keys)}
    new_rows = []
    for key, plant in representatives.items():
        if key not in existing:
            new_rows.append((uuid.uuid4(), key, "imported",
                             *_identity(plant, family_ids.get(plant.family), genus_ids.get(plant.genus))))
    if new_rows:
        await db.executemany(conn, "plant_insert",
            "INSERT INTO plant (plant_id, canonical_key, origin, " + ", ".join(IDENTITY_COLUMNS) + ") VALUES ("
            + ", ".join(f"${i}" for i in range(1, 15)) + ") ON CONFLICT (canonical_key) WHERE origin <> 'user' DO NOTHING",
            new_rows)
        existing = {r["canonical_key"]: r for r in await db.fetch(conn, "plant_by_key", select_sql, keys)}
    updates = []
    for key, plant in representatives.items():
        row = existing[key]
        identity = _identity(plant, family_ids.get(plant.family), genus_ids.get(plant.genus))
        # The source owns unprotected imported fields; approved fields passed preflight.
        # Curated/official plants keep their identity.
        if row["origin"] == "imported" and tuple(row[c] for c in IDENTITY_COLUMNS) != identity:
            updates.append((row["plant_id"], *identity))
    if updates:
        await db.executemany(conn, "plant_identity_update",
            "UPDATE plant SET " + ", ".join(f"{c} = ${i}" for i, c in enumerate(IDENTITY_COLUMNS, start=2))
            + ", needs_resolution = true, revision = revision + 1, updated_at = now() WHERE plant_id = $1", updates)
    plant_of = {plant.record_ref: existing[plant.canonical_key]["plant_id"] for plant in plants}
    refs = [plant.record_ref for plant in plants]
    changed_refs = {plant.record_ref for plant in plants if plant.canonical_key in {r[1] for r in new_rows}}
    changed_refs |= {plant.record_ref for plant in plants
                     if existing[plant.canonical_key]["plant_id"] in {u[0] for u in updates} | renamed}
    touched = set()

    # ---- external references
    ref_rows = []
    for plant in plants:
        for ref in plant.references:
            ref_rows.append((source_id, ref.id_type, ref.external_id, plant_of[plant.record_ref], dataset_id,
                             ref.url, ref.citation, ref.license, ref.license_url, ref.last_update))
    # Duplicate records of one plant may repeat a reference; one row per key.
    ref_rows = list({(r[0], r[1], r[2], r[3]): r for r in ref_rows}.values())
    if ref_rows:
        columns = list(zip(*ref_rows))
        changed = await db.fetch(conn, "external_id_upsert",
            "INSERT INTO plant_external_id (source_id, id_type, external_id, plant_id, dataset_id, url, citation, "
            "license, license_url, last_update) SELECT * FROM unnest($1::uuid[], $2::text[], $3::text[], $4::uuid[], "
            "$5::uuid[], $6::text[], $7::text[], $8::text[], $9::text[], $10::text[]) "
            "ON CONFLICT (source_id, id_type, external_id, plant_id) DO UPDATE SET url = EXCLUDED.url, "
            "citation = EXCLUDED.citation, license = EXCLUDED.license, license_url = EXCLUDED.license_url, "
            "last_update = EXCLUDED.last_update WHERE (plant_external_id.url, plant_external_id.citation, "
            "plant_external_id.license, plant_external_id.license_url, plant_external_id.last_update) IS DISTINCT FROM "
            "(EXCLUDED.url, EXCLUDED.citation, EXCLUDED.license, EXCLUDED.license_url, EXCLUDED.last_update) "
            "RETURNING plant_id", *[list(c) for c in columns])
        # New or changed references are part of the published profile.
        touched.update(row["plant_id"] for row in changed)

    # ---- names (retract names a record no longer supplies)
    desired_names = {}
    for plant in plants:
        plant_id = plant_of[plant.record_ref]
        for entry in plant.names:
            key = (plant_id, entry.kind, canonical_key(entry.name), entry.language or "", plant.record_ref)
            desired_names.setdefault(key, entry)
    existing_names = await db.fetch(conn, "names_by_record",
        "SELECT plant_name_id, plant_id, kind, name_key, language, record_ref, status FROM plant_name "
        "WHERE source_id = $1 AND record_ref = ANY($2::text[])", source_id, refs)
    seen, retract, reactivate = set(), [], []
    for row in existing_names:
        key = (row["plant_id"], row["kind"], row["name_key"], row["language"], row["record_ref"])
        seen.add(key)
        if key not in desired_names and row["status"] == "active":
            retract.append(row["plant_name_id"])
            touched.add(row["plant_id"])
            changed_refs.add(row["record_ref"])
        elif key in desired_names and row["status"] == "retracted":
            reactivate.append(row["plant_name_id"])
            touched.add(row["plant_id"])
            changed_refs.add(row["record_ref"])
    if retract:
        await db.execute(conn, "names_retract", "UPDATE plant_name SET status = 'retracted', retracted_at = now() "
                         "WHERE plant_name_id = ANY($1::bigint[])", retract)
    if reactivate:
        await db.execute(conn, "names_reactivate", "UPDATE plant_name SET status = 'active', retracted_at = NULL "
                         "WHERE plant_name_id = ANY($1::bigint[])", reactivate)
    name_rows = [(key[0], entry.name, key[2], key[1], key[3], entry.author, source_id, key[4], entry.external_id)
                 for key, entry in desired_names.items() if key not in seen]
    if name_rows:
        await db.executemany(conn, "names_insert",
            "INSERT INTO plant_name (plant_id, name, name_key, kind, language, author, source_id, record_ref, external_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT DO NOTHING", name_rows)
        for row in name_rows:
            touched.add(row[0])
            changed_refs.add(row[7])

    # ---- distributions (set semantics per source record)
    desired_dist = set()
    for plant in plants:
        for d in plant.distributions:
            desired_dist.add((plant_of[plant.record_ref], plant.record_ref, d.establishment, d.region_code, d.region))
    existing_dist = {(r["plant_id"], r["record_ref"], r["establishment"], r["region_code"], r["region"])
                     for r in await db.fetch(conn, "dist_by_record",
                        "SELECT plant_id, record_ref, establishment, region_code, region FROM plant_distribution "
                        "WHERE source_id = $1 AND record_ref = ANY($2::text[])", source_id, refs)}
    removed = existing_dist - desired_dist
    added = desired_dist - existing_dist
    if removed:
        columns = list(zip(*removed))
        await db.execute(conn, "dist_delete",
            "DELETE FROM plant_distribution d USING unnest($2::uuid[], $3::text[], $4::text[], $5::text[], $6::text[]) "
            "AS x(plant_id, record_ref, establishment, region_code, region) WHERE d.source_id = $1 "
            "AND d.plant_id = x.plant_id AND d.record_ref = x.record_ref AND d.establishment = x.establishment "
            "AND d.region_code = x.region_code AND d.region = x.region", source_id, *[list(c) for c in columns])
    if added:
        await db.executemany(conn, "dist_insert",
            "INSERT INTO plant_distribution (plant_id, source_id, record_ref, establishment, region_code, region) "
            "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING",
            [(a[0], source_id, a[1], a[2], a[3], a[4]) for a in added])
    for item in removed | added:
        touched.add(item[0])
        changed_refs.add(item[1])

    # ---- observations (revisions; never overwritten)
    desired_obs = {}
    for plant in plants:
        plant_id = plant_of[plant.record_ref]
        for obs in plant.observations:
            desired_obs[(plant_id, obs.code, plant.record_ref)] = obs
    existing_obs = await db.fetch(conn, "obs_by_record",
        "SELECT observation_id, plant_id, property_code, external_id, value, unit, revision "
        "FROM plant_property_observation WHERE source_id = $1 AND external_id = ANY($2::text[]) "
        "AND contribution_id IS NULL AND superseded_at IS NULL", source_id, refs)
    history = await db.fetch(conn, "obs_revisions",
        "SELECT plant_id, property_code, external_id, max(revision) AS revision FROM plant_property_observation "
        "WHERE source_id = $1 AND external_id = ANY($2::text[]) AND contribution_id IS NULL "
        "GROUP BY plant_id, property_code, external_id", source_id, refs)
    previous_revision = {(r["plant_id"], r["property_code"], r["external_id"]): r["revision"] for r in history}
    supersede, unchanged = [], set()
    for row in existing_obs:
        key = (row["plant_id"], row["property_code"], row["external_id"])
        wanted = desired_obs.get(key)
        if wanted is not None and canonical_json(to_json_value(wanted.value)) == canonical_json(row["value"]) \
                and wanted.unit == row["unit"]:
            unchanged.add(key)
            continue
        supersede.append(row["observation_id"])
        previous_revision[key] = max(previous_revision.get(key, 0), row["revision"])
        touched.add(row["plant_id"])
        changed_refs.add(row["external_id"])
    if supersede:
        await db.execute(conn, "obs_supersede", "UPDATE plant_property_observation SET superseded_at = now() "
                         "WHERE observation_id = ANY($1::bigint[])", supersede)
    obs_rows = []
    for key, obs in desired_obs.items():
        if key in unchanged:
            continue
        obs_rows.append((key[0], obs.code, source_id, dataset_id, key[2], to_json_value(obs.value), obs.unit,
                         obs.original, obs.quality, previous_revision.get(key, 0) + 1, job_id))
        touched.add(key[0])
        changed_refs.add(key[2])
    if obs_rows:
        await db.executemany(conn, "obs_insert",
            "INSERT INTO plant_property_observation (plant_id, property_code, source_id, dataset_id, external_id, value, "
            "unit, original, quality, status, revision, job_id) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'active', $10, $11)",
            obs_rows)

    if dataset_id is not None and desired_obs:
        columns = list(zip(*desired_obs))
        await db.execute(conn, "observation_dataset_evidence",
            "INSERT INTO catalog_observation_dataset (observation_id, dataset_id, job_id) "
            "SELECT o.observation_id, $2, $3 FROM plant_property_observation o "
            "JOIN unnest($4::uuid[], $5::text[], $6::text[]) x(plant_id, property_code, external_id) "
            "USING (plant_id, property_code, external_id) "
            "WHERE o.source_id = $1 AND o.contribution_id IS NULL AND o.superseded_at IS NULL "
            "ON CONFLICT (observation_id, dataset_id) DO NOTHING",
            source_id, dataset_id, job_id, *[list(c) for c in columns])

    touched |= {plant_of[ref] for ref in changed_refs if ref in plant_of}
    if touched:
        await db.execute(conn, "plant_flag", "UPDATE plant SET needs_resolution = true, updated_at = now() "
                         "WHERE plant_id = ANY($1::uuid[]) AND NOT needs_resolution", list(touched))
    written = len({ref for ref in refs if ref in changed_refs})
    return {"written": written, "unchanged": len(refs) - written}
