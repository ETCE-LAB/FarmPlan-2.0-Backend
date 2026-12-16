"""Read queries against the gold layer (`plant_version`).

All versioned reads run inside one REPEATABLE READ, read-only transaction: the version
is resolved and the data read from the same snapshot, so a version published
concurrently can never mix into a response. For the latest version the predicate is
`valid_to_seq IS NULL`, which uses the partial "current" indexes; historical versions
use the validity range.

Filters only ever interpolate whitelisted registry codes into SQL; every value is a
bind parameter.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

from . import db, properties, versioning
from .errors import InvalidArgument, NotFound
from .normalize import canonical_key

MAX_FILTER_ITEMS = 50
MAX_TEXT = 200
_REGION = re.compile(r"^[A-Za-z0-9]{2,8}$")
_WORD = re.compile(r"\w+", re.UNICODE)
GOLD_COLUMNS = "v.plant_id, v.valid_from_seq, v.profile_hash, v.scientific_name, v.name_sort, v.origin, v.profile"


@dataclass
class Snapshot:
    seq: int
    label: str
    is_latest: bool
    snapshot_at: object

    def predicate(self, alias: str = "v") -> str:
        if self.is_latest:
            return f"{alias}.valid_to_seq IS NULL"
        return (f"{alias}.valid_from_seq <= {int(self.seq)} AND "
                f"({alias}.valid_to_seq IS NULL OR {alias}.valid_to_seq > {int(self.seq)})")


async def snapshot(conn, requested: str) -> Snapshot:
    row = await versioning.resolve_version(conn, requested)
    latest = await versioning.latest(conn)
    return Snapshot(seq=row["seq"], label=row["label"], is_latest=latest is not None and latest["seq"] == row["seq"],
                    snapshot_at=row["snapshot_at"])


def parse_uuid(value: str, path: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise InvalidArgument(path, "invalid_uuid", "Invalid identifier.") from None


def _texts(values, path: str, lower=True, pattern=None) -> list[str]:
    items = list(values)
    if len(items) > MAX_FILTER_ITEMS:
        raise InvalidArgument(path, "too_many_items")
    result = []
    for index, item in enumerate(items):
        text = item.strip()
        if not text or len(text) > MAX_TEXT or (pattern is not None and not pattern.fullmatch(text)):
            raise InvalidArgument(f"{path}[{index}]", "invalid_value")
        result.append(text.lower() if lower else text)
    return sorted(set(result))


def _codes(values, path: str, filterable_only=False) -> list[str]:
    codes = _texts(values, path, lower=False)
    for index, code in enumerate(codes):
        registry = properties.FILTERABLE if filterable_only else properties.PROPERTIES
        if code not in registry:
            raise InvalidArgument(f"{path}[{index}]", "unknown_property" if code not in properties.PROPERTIES
                                  else "property_not_filterable")
    return codes


@dataclass
class Filter:
    """Validated, canonical filter; `canonical` is bound into pagination tokens."""
    clauses: list[str] = field(default_factory=list)
    args: list = field(default_factory=list)
    canonical: dict = field(default_factory=dict)

    def add(self, clause: str, *values) -> None:
        # Placeholders are written as {0}, {1}, ... and numbered on render.
        self.clauses.append((clause, len(values)))
        self.args.extend(values)

    def render(self, first_index: int) -> tuple[str, list]:
        parts, index = [], first_index
        for clause, count in self.clauses:
            parts.append(clause.format(*[f"${index + i}" for i in range(count)]))
            index += count
        return (" AND ".join(parts) if parts else "TRUE"), list(self.args)


def build_filter(message, alias: str = "v") -> Filter:
    f = Filter()
    if message is None:
        return f
    a = alias
    families = _texts(message.families, "filter.families")
    if families:
        f.add(f"lower({a}.family) = ANY({{0}}::text[])", families)
    genera = _texts(message.genera, "filter.genera")
    if genera:
        f.add(f"lower({a}.genus) = ANY({{0}}::text[])", genera)
    ranks = _texts(message.ranks, "filter.ranks")
    if ranks:
        f.add(f"lower({a}.rank) = ANY({{0}}::text[])", ranks)
    ranges = []
    if len(message.ranges) > MAX_FILTER_ITEMS:
        raise InvalidArgument("filter.ranges", "too_many_items")
    for index, item in enumerate(message.ranges):
        definition = properties.FILTERABLE.get(item.property)
        if definition is None or definition.value_type not in ("number", "integer"):
            raise InvalidArgument(f"filter.ranges[{index}].property", "property_not_range_filterable")
        low = item.min if item.HasField("min") else None
        high = item.max if item.HasField("max") else None
        if low is None and high is None:
            raise InvalidArgument(f"filter.ranges[{index}]", "empty_range")
        if low is not None and high is not None and low > high:
            raise InvalidArgument(f"filter.ranges[{index}]", "min_greater_than_max")
        for bound in (low, high):
            if bound is not None and not (-1e12 < bound < 1e12):
                raise InvalidArgument(f"filter.ranges[{index}]", "out_of_range")
        if low is not None:
            f.add(f"{a}.{definition.code} >= {{0}}::numeric", str(low))
        if high is not None:
            f.add(f"{a}.{definition.code} <= {{0}}::numeric", str(high))
        ranges.append([definition.code, low, high])
    values = []
    if len(message.values) > MAX_FILTER_ITEMS:
        raise InvalidArgument("filter.values", "too_many_items")
    for index, item in enumerate(message.values):
        definition = properties.FILTERABLE.get(item.property)
        if definition is None or definition.value_type in ("number", "integer", "month_list"):
            raise InvalidArgument(f"filter.values[{index}].property", "property_not_value_filterable")
        options = _texts(item.any_of, f"filter.values[{index}].any_of")
        if not options:
            raise InvalidArgument(f"filter.values[{index}].any_of", "required")
        if definition.value_type == "boolean":
            if any(o not in ("true", "false") for o in options):
                raise InvalidArgument(f"filter.values[{index}].any_of", "invalid_boolean")
            f.add(f"{a}.{definition.code} = ANY({{0}}::boolean[])", [o == "true" for o in options])
        elif definition.value_type == "text_list":
            f.add(f"{a}.{definition.code} && {{0}}::text[]", options)
        else:
            f.add(f"lower({a}.{definition.code}) = ANY({{0}}::text[])", options)
        values.append([definition.code, options])
    has = _codes(message.has_properties, "filter.has_properties")
    if has:
        f.add(f"{a}.available_properties @> {{0}}::text[]", has)
    missing = _codes(message.missing_properties, "filter.missing_properties")
    if missing:
        f.add(f"NOT ({a}.available_properties && {{0}}::text[])", missing)
    sources = _texts(message.sources, "filter.sources")
    if sources:
        f.add(f"{a}.source_codes && {{0}}::text[]", sources)
    origins = _texts(message.origins, "filter.origins")
    if any(o not in ("imported", "official", "user") for o in origins):
        raise InvalidArgument("filter.origins", "invalid_origin")
    if origins:
        f.add(f"{a}.origin = ANY({{0}}::text[])", origins)
    regions = [r.upper() for r in _texts(message.native_region_codes, "filter.native_region_codes", pattern=_REGION)]
    if regions:
        f.add(f"{a}.native_region_codes && {{0}}::text[]", regions)
    f.canonical = {"families": families, "genera": genera, "ranks": ranks,
                   "ranges": sorted(ranges, key=lambda r: (r[0], str(r[1]), str(r[2]))),
                   "values": sorted(values), "has": has, "missing": missing, "sources": sources, "origins": origins,
                   "regions": sorted(regions)}
    return f


# ----- Plant reads -----

async def get_gold(conn, snap: Snapshot, plant_id: uuid.UUID):
    return await db.fetchrow(conn, "gold_get",
        f"SELECT {GOLD_COLUMNS} FROM plant_version v WHERE v.plant_id = $1 AND {snap.predicate()}", plant_id)


async def batch_gold(conn, snap: Snapshot, plant_ids: list[uuid.UUID]):
    return await db.fetch(conn, "gold_batch",
        f"SELECT {GOLD_COLUMNS} FROM plant_version v WHERE v.plant_id = ANY($1::uuid[]) AND {snap.predicate()}",
        plant_ids)


async def list_gold(conn, snap: Snapshot, flt: Filter, *, descending: bool, after, limit: int):
    where, args = flt.render(1)
    op, direction = ("<", "DESC") if descending else (">", "ASC")
    sql = f"SELECT {GOLD_COLUMNS} FROM plant_version v WHERE {snap.predicate()} AND {where}"
    if after is not None:
        sql += f" AND (v.name_sort, v.plant_id) {op} (${len(args) + 1}, ${len(args) + 2}::uuid)"
        args += [after[0], after[1]]
    sql += f" ORDER BY v.name_sort {direction}, v.plant_id {direction} LIMIT ${len(args) + 1}"
    args.append(limit)
    return await db.fetch(conn, "gold_list", sql, *args)


async def count_gold(conn, snap: Snapshot, flt: Filter, extra: str = "", extra_args=()) -> int:
    where, args = flt.render(1)
    sql = f"SELECT count(*) FROM plant_version v WHERE {snap.predicate()} AND {where}"
    if extra:
        sql += " AND " + extra.format(*[f"${len(args) + i + 1}" for i in range(len(extra_args))])
        args += list(extra_args)
    return await db.fetchval(conn, "gold_count", sql, *args)


@dataclass
class SearchPlan:
    query: str
    mode: str
    tsquery: str | None
    prefix_high: str


def plan_search(raw: str, mode: str) -> SearchPlan:
    text = canonical_key(raw or "")
    if not 2 <= len(text) <= MAX_TEXT:
        raise InvalidArgument("query", "invalid_query_length", "The search query must contain 2 to 200 characters.")
    words = [w for w in _WORD.findall(text) if w][:8]
    tsquery = " & ".join(f"{w}:*" for w in words) if words else None
    high = text[:-1] + chr(ord(text[-1]) + 1)
    return SearchPlan(query=text, mode=mode, tsquery=tsquery, prefix_high=high)


def search_sql(snap: Snapshot, flt: Filter, plan: SearchPlan, *, after, limit: int, count_only=False):
    """Ranked search with keyset pagination over (score DESC, name_sort, plant_id)."""
    where, args = flt.render(1)
    n = len(args)
    q, qhigh, tsq = n + 1, n + 2, n + 3
    args += [plan.query, plan.prefix_high, plan.tsquery or ""]
    exact = f"v.name_sort = ${q}"
    prefix = f"(v.name_sort ~>=~ ${q} AND v.name_sort ~<~ ${qhigh})"
    fulltext = f"(${tsq} <> '' AND v.search_vector @@ to_tsquery('simple', ${tsq}))"
    fuzzy = f"(${q} <% v.search_names)"
    if plan.mode == "fulltext":
        conditions = [exact, prefix, fulltext]
    elif plan.mode == "fuzzy":
        conditions = [exact, fuzzy]
    else:
        conditions = [exact, prefix, fulltext, fuzzy]
    match = "(" + " OR ".join(conditions) + ")"
    base = f"FROM plant_version v WHERE {snap.predicate()} AND {where} AND {match}"
    if count_only:
        return f"SELECT count(*) {base}", args
    rank_ft = (f"CASE WHEN ${tsq} <> '' AND v.search_vector @@ to_tsquery('simple', ${tsq}) "
               f"THEN ts_rank(v.search_vector, to_tsquery('simple', ${tsq})) ELSE 0 END")
    score = (f"round((CASE WHEN {exact} THEN 100 WHEN {prefix} THEN 50 ELSE 0 END + 10 * {rank_ft} "
             f"+ 10 * word_similarity(${q}, v.search_names))::numeric, 6)")
    match_type = (f"CASE WHEN {exact} THEN 'exact' WHEN {prefix} THEN 'prefix' "
                  f"WHEN {fulltext} THEN 'fulltext' ELSE 'fuzzy' END")
    sql = (f"SELECT * FROM (SELECT {GOLD_COLUMNS}, {score} AS score, {match_type} AS match_type {base}) s")
    if after is not None:
        sql += f" WHERE (-s.score, s.name_sort, s.plant_id) > (-${len(args) + 1}::numeric, ${len(args) + 2}, ${len(args) + 3}::uuid)"
        args += [str(after[0]), after[1], after[2]]
    sql += f" ORDER BY s.score DESC, s.name_sort, s.plant_id LIMIT ${len(args) + 1}"
    args.append(limit)
    return sql, args


async def stream_gold(conn, snap: Snapshot, flt: Filter, after, limit: int):
    where, args = flt.render(1)
    sql = f"SELECT {GOLD_COLUMNS} FROM plant_version v WHERE {snap.predicate()} AND {where}"
    if after is not None:
        sql += f" AND v.plant_id > ${len(args) + 1}::uuid"
        args.append(after)
    sql += f" ORDER BY v.plant_id LIMIT ${len(args) + 1}"
    args.append(limit)
    return await db.fetch(conn, "gold_stream", sql, *args, timeout=60)


# ----- Live user plants and private overlays -----

LIVE_COLUMNS = ("p.plant_id, p.scientific_name, p.canonical_key AS name_sort, p.origin, p.profile, p.profile_hash, "
                "p.owner_id, p.visibility, p.review_status, p.lifecycle_status, p.revision, p.created_at, p.updated_at")


async def get_live(conn, plant_id: uuid.UUID, lock: bool = False):
    return await db.fetchrow(conn, "plant_live",
        f"SELECT {LIVE_COLUMNS} FROM plant p WHERE p.plant_id = $1 AND p.lifecycle_status = 'active'"
        + (" FOR UPDATE" if lock else ""), plant_id)


async def list_mine(conn, owner_id, *, descending: bool, after, limit: int):
    op, direction = ("<", "DESC") if descending else (">", "ASC")
    sql = (f"SELECT {LIVE_COLUMNS} FROM plant p WHERE p.owner_id = $1 AND p.origin = 'user' "
           "AND p.lifecycle_status = 'active'")
    args = [owner_id]
    if after is not None:
        sql += f" AND (p.canonical_key, p.plant_id) {op} ($2, $3::uuid)"
        args += [after[0], after[1]]
    sql += f" ORDER BY p.canonical_key {direction}, p.plant_id {direction} LIMIT ${len(args) + 1}"
    args.append(limit)
    return await db.fetch(conn, "plant_mine", sql, *args)


async def overlays(conn, owner_id, plant_ids) -> dict:
    """The owner's current private/pending observations on catalog plants, as profile entries."""
    if owner_id is None or not plant_ids:
        return {}
    rows = await db.fetch(conn, "plant_overlay",
        "SELECT DISTINCT ON (o.plant_id, o.property_code) o.plant_id, o.property_code, o.value, o.observation_id, "
        "s.code AS source FROM plant_property_observation o JOIN data_source s ON s.source_id = o.source_id "
        "JOIN plant p ON p.plant_id = o.plant_id AND p.origin <> 'user' "
        "WHERE o.owner_id = $1 AND o.plant_id = ANY($2::uuid[]) AND o.superseded_at IS NULL "
        "AND o.status IN ('private', 'pending') ORDER BY o.plant_id, o.property_code, o.recorded_at DESC, "
        "o.observation_id DESC", owner_id, list(plant_ids))
    result: dict = {}
    for row in rows:
        result.setdefault(row["plant_id"], {})[row["property_code"]] = {
            "value": row["value"], "source": row["source"], "observation_id": row["observation_id"],
            "alternatives": 0, "verified": False}
    return result


def require_found(row, what: str = "plant"):
    if row is None:
        raise NotFound(f"{what} not found")
    return row
