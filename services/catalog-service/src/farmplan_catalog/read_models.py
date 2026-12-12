"""Bounded public read models over immutable published Gold only.

CatalogService supplies _rpc, _read, _page_size, _decode and tokens. Put this mixin
before the generated servicer in its bases so the generated UNIMPLEMENTED handlers
do not shadow these methods. No live plants, observations or overlays are read.
"""
from __future__ import annotations

from catalog.v1 import catalog_pb2

from . import convert, db, properties, queries, versioning
from .errors import InvalidArgument
from .tokens import InvalidPageToken

SUMMARY_LIMIT = 14
METADATA_LIMIT = 200
PLANNING_GROUPS = {
    "temperature_bounds": ("abs_min_temp_c", "abs_max_temp_c"),
    "rainfall_bounds": ("abs_min_rainfall_mm", "abs_max_rainfall_mm"),
    "ph_bounds": ("abs_min_ph", "abs_max_ph"),
    "placement_dimensions": ("avg_height_cm", "area_m2"),
    "syntropic_structure": ("stratum", "succession_stage"),
    "production_energy": ("edible", "calories_per_kg", "expected_yield_kg"),
}
COMPLETENESS_DEFINITION = (
    "Known means a selected non-null canonical value in this published Gold version; "
    "zero, false and empty lists count as known. A planning group is usable only in "
    "the data-availability sense: all listed properties are known. This is not "
    "verification, scientific suitability, site compatibility or a safe planting recommendation."
)


def _summary(row):
    identity = row["profile"].get("identity") or {}
    result = catalog_pb2.CatalogPlantSummary(
        id=str(row["plant_id"]), scientific_name=row["scientific_name"],
        common_name=identity.get("common_name") or "", stratum=row["stratum"] or "")
    for code in ("avg_height_cm", "calories_per_kg"):
        if row[code] is not None:
            setattr(result, code, float(row[code]))
    return result


def _lookup_text(value, path, maximum):
    text = value.strip()
    if not text or len(text) > maximum or any(ord(char) < 32 for char in text):
        raise InvalidArgument(path, "invalid_value")
    return text


def _facet_sql(facet):
    """Return a whitelisted expression and lateral clause; never interpolate input."""
    columns = {"family": "family", "genus": "genus", "rank": "rank", "origin": "origin"}
    arrays = {"source": "source_codes", "native_region": "native_region_codes"}
    if facet in columns:
        return f"v.{columns[facet]}", ""
    if facet in arrays:
        return "option_value", f"CROSS JOIN LATERAL unnest(v.{arrays[facet]}) AS option_value"
    definition = properties.FILTERABLE.get(facet)
    if definition is None or definition.value_type not in ("text", "boolean", "text_list"):
        raise InvalidArgument("facet", "invalid_facet")
    # The code is taken from the registry, not from an unchecked SQL identifier.
    if definition.value_type == "text_list":
        return "option_value", f"CROSS JOIN LATERAL unnest(v.{definition.code}) AS option_value"
    return f"v.{definition.code}::text", ""


def _known_sql(code):
    if code not in properties.PROPERTIES:
        raise ValueError("Unknown registry code")
    value = f"v.profile->'properties'->'{code}'->'value'"
    return f"({value} IS NOT NULL AND {value} <> 'null'::jsonb)"


DIFF_IDENTITY_KEYS = (
    "scientific_name", "common_name", "family", "family_common_name", "genus", "rank", "author",
    "publication_year", "bibliography", "origin",
)
# Compare the two frozen validity ranges, never live heads or version-header
# changed_count (which describes publication work rather than a pairwise diff).
DIFF_CTE = """
    WITH before_version AS (
        SELECT v.plant_id, v.profile_hash, v.profile FROM plant_version v
        WHERE v.valid_from_seq <= $1 AND (v.valid_to_seq IS NULL OR v.valid_to_seq > $1)
    ), after_version AS (
        SELECT v.plant_id, v.profile_hash, v.profile FROM plant_version v
        WHERE v.valid_from_seq <= $2 AND (v.valid_to_seq IS NULL OR v.valid_to_seq > $2)
    ), paired AS (
        SELECT COALESCE(b.plant_id, a.plant_id) AS plant_id,
            b.plant_id IS NULL AS is_added, a.plant_id IS NULL AS is_removed,
            b.profile AS before_profile, a.profile AS after_profile
        FROM before_version b FULL OUTER JOIN after_version a USING (plant_id)
        WHERE b.plant_id IS NULL OR a.plant_id IS NULL OR b.profile_hash IS DISTINCT FROM a.profile_hash
    ), diff AS (
        SELECT *, (NOT is_added AND NOT is_removed AND
            (before_profile - ARRAY['properties', 'sources', 'references', 'unknown']) IS NOT DISTINCT FROM
            (after_profile - ARRAY['properties', 'sources', 'references', 'unknown']) AND
            (SELECT jsonb_object_agg(p.key, jsonb_build_array(p.value->'value', p.value->'unit'))
             FROM jsonb_each(before_profile->'properties') p) IS NOT DISTINCT FROM
            (SELECT jsonb_object_agg(p.key, jsonb_build_array(p.value->'value', p.value->'unit'))
             FROM jsonb_each(after_profile->'properties') p)) AS provenance_only
        FROM paired
    )
"""


def _diff_version(row):
    return catalog_pb2.CatalogDiffVersion(id=str(row["catalog_version_id"]), label=row["label"],
                                          sequence=row["seq"], snapshot_at=convert.ts(row["snapshot_at"]))


class CatalogReadMixin:
    async def GetCatalogVersionDiff(self, request, context):
        return await self._rpc("GetCatalogVersionDiff", context, self._get_catalog_version_diff, request)

    async def _get_catalog_version_diff(self, request, caller):
        size = self._page_size(request.page_size)
        for path in ("from_version", "to_version"):
            value = getattr(request, path).strip()
            if not value or len(value) > 64:
                raise InvalidArgument(path, "invalid_catalog_version")
        async with self._read() as conn:
            before = await versioning.resolve_version(conn, request.from_version)
            after = await versioning.resolve_version(conn, request.to_version)
            binding = {"from": str(before["catalog_version_id"]), "to": str(after["catalog_version_id"]),
                       "scope": caller.scope()}
            position = self._decode(request.page_token, "catalog.diff", binding)
            if position is not None and (len(position) != 1 or not isinstance(position[0], str)):
                raise InvalidPageToken("position")
            try:
                after_id = queries.parse_uuid(position[0], "page_token") if position else None
            except InvalidArgument:
                raise InvalidPageToken("position") from None
            counts = await db.fetchrow(conn, "read_diff_counts", DIFF_CTE + """
                SELECT count(*) FILTER (WHERE is_added) AS added_count,
                    count(*) FILTER (WHERE is_removed) AS removed_count,
                    count(*) FILTER (WHERE NOT is_added AND NOT is_removed) AS changed_count,
                    count(*) FILTER (WHERE provenance_only) AS provenance_only_count FROM diff""",
                before["seq"], after["seq"])
            rows = await db.fetch(conn, "read_diff_entries", DIFF_CTE + """
                SELECT plant_id, is_added, is_removed, provenance_only,
                    ARRAY(SELECT k FROM unnest($5::text[]) k
                          WHERE before_profile->'identity'->k IS DISTINCT FROM after_profile->'identity'->k
                          ORDER BY k COLLATE "C") AS changed_identity_keys,
                    ARRAY(SELECT k FROM unnest($6::text[]) k
                          WHERE before_profile->'properties'->k IS DISTINCT FROM after_profile->'properties'->k
                          ORDER BY k COLLATE "C") AS changed_property_keys,
                    (before_profile - ARRAY['identity', 'properties', 'sources', 'references', 'unknown'])
                        IS DISTINCT FROM
                    (after_profile - ARRAY['identity', 'properties', 'sources', 'references', 'unknown'])
                        AS other_fields_changed
                FROM (SELECT * FROM diff WHERE ($3::uuid IS NULL OR plant_id > $3)
                      ORDER BY plant_id LIMIT $4) page ORDER BY plant_id""",
                before["seq"], after["seq"], after_id, size + 1, list(DIFF_IDENTITY_KEYS), list(properties.PROPERTIES))
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.GetCatalogVersionDiffResponse(
            from_version=_diff_version(before), to_version=_diff_version(after), **dict(counts),
            page_size=size, has_more=more,
            entries=[catalog_pb2.CatalogVersionDiffEntry(
                plant_id=str(row["plant_id"]),
                change_type="added" if row["is_added"] else "removed" if row["is_removed"] else "changed",
                changed_identity_keys=row["changed_identity_keys"], changed_property_keys=row["changed_property_keys"],
                provenance_only=row["provenance_only"], other_fields_changed=row["other_fields_changed"])
                for row in page])
        if more:
            response.next_page_token = self.tokens.encode("catalog.diff", binding, [str(page[-1]["plant_id"])])
        return response

    async def GetCatalogOverview(self, request, context):
        return await self._rpc("GetCatalogOverview", context, self._get_catalog_overview, request)

    async def _get_catalog_overview(self, request, caller):
        async with self._read() as conn:
            snap = await queries.snapshot(conn, request.catalog_version)
            where = snap.predicate()
            stats = await db.fetchrow(conn, "read_overview_stats", f"""
                SELECT count(*) AS plant_count, count(DISTINCT NULLIF(v.stratum, '')) AS stratum_count,
                    count(DISTINCT NULLIF(v.hardiness_zone, '')) AS hardiness_zone_count,
                    round(avg(v.avg_height_cm), 2) AS mean_height_cm,
                    round(avg(v.calories_per_kg), 2) AS mean_calories_per_kg,
                    count(v.avg_height_cm) AS height_known_count,
                    count(v.calories_per_kg) AS calories_known_count
                FROM plant_version v WHERE {where}""")
            columns = "v.plant_id, v.scientific_name, v.profile, v.stratum, v.avg_height_cm, v.calories_per_kg"
            first = await db.fetch(conn, "read_overview_first",
                f"SELECT {columns} FROM plant_version v WHERE {where} "
                "ORDER BY v.name_sort, v.plant_id LIMIT $1", SUMMARY_LIMIT)
            top = await db.fetch(conn, "read_overview_calories",
                f"SELECT {columns} FROM plant_version v WHERE {where} AND v.calories_per_kg > 0 "
                "ORDER BY v.calories_per_kg DESC, v.name_sort, v.plant_id LIMIT 10")
            strata = await db.fetch(conn, "read_overview_strata", f"""
                SELECT v.stratum COLLATE "C" AS value, count(*) AS plant_count
                FROM plant_version v WHERE {where} AND NULLIF(v.stratum, '') IS NOT NULL
                GROUP BY v.stratum COLLATE "C" ORDER BY value LIMIT $1""", METADATA_LIMIT + 1)
            # Both source codes and reference metadata are frozen in Gold. In
            # particular, do not join mutable data_source/dataset registrations.
            sources = await db.fetch(conn, "read_overview_sources", f"""
                WITH gold AS (SELECT v.plant_id, v.profile, v.source_codes FROM plant_version v WHERE {where}),
                metadata AS (
                    SELECT g.plant_id, r->>'source' AS source, COALESCE(r->>'license', '') AS license,
                        COALESCE(r->>'license_url', '') AS license_url, COALESCE(r->>'citation', '') AS citation
                    FROM gold g CROSS JOIN LATERAL jsonb_array_elements(g.profile->'references') r
                    UNION ALL
                    SELECT g.plant_id, s, '', '', '' FROM gold g CROSS JOIN LATERAL unnest(g.source_codes) s
                    WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(g.profile->'references') r
                                      WHERE r->>'source' = s)
                )
                SELECT source COLLATE "C" AS source, license COLLATE "C" AS license,
                    license_url COLLATE "C" AS license_url, citation COLLATE "C" AS citation,
                    count(DISTINCT plant_id) AS plant_count
                FROM metadata WHERE NULLIF(source, '') IS NOT NULL
                GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4 LIMIT $1""", METADATA_LIMIT + 1)
        response = catalog_pb2.GetCatalogOverviewResponse(
            catalog_version=snap.label, snapshot_at=convert.ts(snap.snapshot_at),
            **{code: stats[code] for code in ("plant_count", "stratum_count", "hardiness_zone_count",
                                            "height_known_count", "calories_known_count")},
            first_plants=[_summary(row) for row in first], top_calorie_plants=[_summary(row) for row in top],
            strata=[catalog_pb2.CatalogCount(**dict(row)) for row in strata[:METADATA_LIMIT]],
            strata_truncated=len(strata) > METADATA_LIMIT,
            sources=[catalog_pb2.CatalogSourceMetadata(**dict(row)) for row in sources[:METADATA_LIMIT]],
            sources_truncated=len(sources) > METADATA_LIMIT)
        for code in ("mean_height_cm", "mean_calories_per_kg"):
            if stats[code] is not None:
                setattr(response, code, float(stats[code]))
        return response

    async def GetCatalogFilterOptions(self, request, context):
        return await self._rpc("GetCatalogFilterOptions", context, self._get_catalog_filter_options, request)

    async def _get_catalog_filter_options(self, request, caller):
        facet = request.facet.strip() or "family"
        expression, lateral = _facet_sql(facet)
        size = self._page_size(request.page_size)
        async with self._read() as conn:
            snap = await queries.snapshot(conn, request.catalog_version)
            binding = {"v": snap.seq, "facet": facet, "scope": caller.scope()}
            after = self._decode(request.page_token, "catalog.options", binding)
            if after is not None and (len(after) != 1 or not isinstance(after[0], str)):
                raise InvalidPageToken("position")
            rows = await db.fetch(conn, "read_filter_options", f"""
                SELECT ({expression}) COLLATE "C" AS value, count(DISTINCT v.plant_id) AS plant_count
                FROM plant_version v {lateral}
                WHERE {snap.predicate()} AND NULLIF({expression}, '') IS NOT NULL
                    AND ($1::text IS NULL OR ({expression}) COLLATE "C" > $1 COLLATE "C")
                GROUP BY 1 ORDER BY value LIMIT $2""", after[0] if after else None, size + 1)
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.GetCatalogFilterOptionsResponse(
            catalog_version=snap.label, facet=facet, page_size=size, has_more=more,
            options=[catalog_pb2.CatalogCount(**dict(row)) for row in page])
        if more:
            response.next_page_token = self.tokens.encode("catalog.options", binding, [page[-1]["value"]])
        return response

    async def GetCatalogCompleteness(self, request, context):
        return await self._rpc("GetCatalogCompleteness", context, self._get_catalog_completeness, request)

    async def _get_catalog_completeness(self, request, caller):
        group_counts = ", ".join(
            f"count(*) FILTER (WHERE {' AND '.join(_known_sql(c) for c in codes)}) AS {group}"
            for group, codes in PLANNING_GROUPS.items())
        async with self._read() as conn:
            snap = await queries.snapshot(conn, request.catalog_version)
            totals = await db.fetchrow(conn, "read_completeness_totals",
                f"SELECT count(*) AS plant_count, {group_counts} FROM plant_version v WHERE {snap.predicate()}")
            counts = await db.fetch(conn, "read_completeness_properties", f"""
                SELECT p.key AS code, count(*) AS known_count
                FROM plant_version v CROSS JOIN LATERAL jsonb_each(v.profile->'properties') p
                WHERE {snap.predicate()} AND p.value->'value' IS NOT NULL AND p.value->'value' <> 'null'::jsonb
                GROUP BY p.key""")
        total = totals["plant_count"]
        known = {row["code"]: row["known_count"] for row in counts}
        return catalog_pb2.GetCatalogCompletenessResponse(
            catalog_version=snap.label, plant_count=total, definition=COMPLETENESS_DEFINITION,
            properties=[catalog_pb2.CatalogPropertyCompleteness(
                code=p.code, category=p.category, known_count=known.get(p.code, 0),
                unknown_count=total - known.get(p.code, 0)) for p in properties.PROPERTIES.values()],
            planning_groups=[catalog_pb2.CatalogPlanningDataGroup(
                code=group, required_properties=codes, usable_count=totals[group],
                incomplete_count=total - totals[group]) for group, codes in PLANNING_GROUPS.items()])

    async def LookupPlantsByExternalId(self, request, context):
        return await self._rpc("LookupPlantsByExternalId", context, self._lookup_plants_by_external_id, request)

    async def _lookup_plants_by_external_id(self, request, caller):
        source = _lookup_text(request.source, "source", 200)
        id_type = _lookup_text(request.id_type, "id_type", 80)
        external_id = _lookup_text(request.external_id, "external_id", 500)
        size = self._page_size(request.page_size)
        if request.view not in (catalog_pb2.PLANT_VIEW_UNSPECIFIED, catalog_pb2.PLANT_VIEW_BASIC,
                                catalog_pb2.PLANT_VIEW_FULL):
            raise InvalidArgument("view", "invalid_view")
        async with self._read() as conn:
            snap = await queries.snapshot(conn, request.catalog_version)
            binding = {"v": snap.seq, "source": source, "type": id_type, "id": external_id, "scope": caller.scope()}
            after = self._decode(request.page_token, "catalog.external_id", binding)
            if after is not None and (len(after) != 1 or not isinstance(after[0], str)):
                raise InvalidPageToken("position")
            after_id = queries.parse_uuid(after[0], "page_token") if after else None
            # JSON containment matches the triple in ONE reference. Looking at
            # live plant_external_id would leak unpublished imports and corrections.
            reference = [{"source": source, "id_type": id_type, "external_id": external_id}]
            where = f"{snap.predicate()} AND v.profile->'references' @> $1::jsonb"
            total = await db.fetchval(conn, "read_external_id_count",
                f"SELECT count(*) FROM plant_version v WHERE {where}", reference)
            rows = await db.fetch(conn, "read_external_id_lookup",
                f"SELECT {queries.GOLD_COLUMNS} FROM plant_version v WHERE {where} "
                "AND ($2::uuid IS NULL OR v.plant_id > $2) ORDER BY v.plant_id LIMIT $3", reference, after_id, size + 1)
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.LookupPlantsByExternalIdResponse(
            plants=[convert.plant(row, full=request.view == catalog_pb2.PLANT_VIEW_FULL, version_label=snap.label)
                    for row in page], catalog_version=snap.label, total_count=total, page_size=size, has_more=more)
        if more:
            response.next_page_token = self.tokens.encode("catalog.external_id", binding, [str(page[-1]["plant_id"])])
        return response
