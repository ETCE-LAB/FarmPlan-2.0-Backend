"""Catalog query benchmark against a populated catalog database (read-only).

Usage (inside the catalog image or test container):

    CATALOG_DATABASE_URL=postgresql://... python benchmarks/benchmark.py [--runs 20] [--explain]

Times the SQL the service issues for representative requests (latest version) and
prints p50/p95 in milliseconds. `--explain` prints EXPLAIN (ANALYZE, BUFFERS) plans so
index usage can be verified. Nothing is written to the database.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import asyncpg  # noqa: E402

from farmplan_catalog import queries  # noqa: E402
from farmplan_catalog.db import _init_connection  # noqa: E402


class _Filter:
    """Minimal PlantFilter stand-in so the benchmark needs no generated protobuf code."""

    def __init__(self, **fields):
        self.families = fields.get("families", [])
        self.genera = fields.get("genera", [])
        self.ranks = []
        self.ranges = fields.get("ranges", [])
        self.values = fields.get("values", [])
        self.has_properties = fields.get("has", [])
        self.missing_properties = []
        self.sources = []
        self.origins = []
        self.native_region_codes = fields.get("regions", [])


class _Range:
    def __init__(self, prop, low=None, high=None):
        self.property, self.min, self.max = prop, low, high

    def HasField(self, name):
        return getattr(self, name) is not None


class _Value:
    def __init__(self, prop, options):
        self.property, self.any_of = prop, options


async def timed(conn, sql, args, runs):
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        rows = await conn.fetch(sql, *args)
        samples.append((time.perf_counter() - start) * 1000)
    samples.sort()
    return len(rows), statistics.median(samples), samples[max(0, int(len(samples) * 0.95) - 1)]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--explain", action="store_true")
    args = parser.parse_args()
    conn = await asyncpg.connect(os.environ["CATALOG_DATABASE_URL"])
    await _init_connection(conn)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        snap = await queries.snapshot(conn, "")
        plants = await conn.fetchval(f"SELECT count(*) FROM plant_version v WHERE {snap.predicate()}")
        middle = await conn.fetchrow(f"SELECT name_sort, plant_id FROM plant_version v WHERE {snap.predicate()} "
                                     "ORDER BY name_sort, plant_id OFFSET $1 LIMIT 1", plants // 2)
        ids = [r["plant_id"] for r in await conn.fetch(
            f"SELECT plant_id FROM plant_version v WHERE {snap.predicate()} ORDER BY random() LIMIT 1000")]

        def gold_list(flt, after=None, limit=51):
            where, a = flt.render(1)
            sql = f"SELECT {queries.GOLD_COLUMNS} FROM plant_version v WHERE {snap.predicate()} AND {where}"
            if after is not None:
                sql += f" AND (v.name_sort, v.plant_id) > (${len(a) + 1}, ${len(a) + 2}::uuid)"
                a += list(after)
            sql += f" ORDER BY v.name_sort, v.plant_id LIMIT ${len(a) + 1}"
            return sql, a + [limit]

        empty = queries.build_filter(None)
        cases = {
            "list first page (50)": gold_list(empty),
            "list deep keyset page (middle)": gold_list(empty, (middle["name_sort"], middle["plant_id"])),
            "filter family=rosaceae": gold_list(queries.build_filter(_Filter(families=["Rosaceae"]))),
            "filter max_height_cm>=1000": gold_list(queries.build_filter(_Filter(ranges=[_Range("max_height_cm", 1000)]))),
            "filter edible=true": gold_list(queries.build_filter(_Filter(values=[_Value("edible", ["true"])]))),
            "filter has abs_min_ph + region GER": gold_list(queries.build_filter(_Filter(has=["abs_min_ph"],
                                                                                         regions=["GER"]))),
            "batch get 1000 ids": (f"SELECT {queries.GOLD_COLUMNS} FROM plant_version v WHERE v.plant_id = ANY($1::uuid[]) "
                                   f"AND {snap.predicate()}", [ids]),
            "planning stream batch (1000)": (f"SELECT {queries.GOLD_COLUMNS} FROM plant_version v WHERE {snap.predicate()} "
                                             "ORDER BY v.plant_id LIMIT 1000", []),
        }
        for label, query, mode in (("search exact 'quercus robur'", "quercus robur", "auto"),
                                   ("search prefix 'querc'", "querc", "auto"),
                                   ("search common name 'oak'", "oak", "fulltext"),
                                   ("search fuzzy 'quercus robr'", "quercus robr", "fuzzy"),
                                   ("search auto 'tomato'", "tomato", "auto")):
            cases[label] = queries.search_sql(snap, empty, queries.plan_search(query, mode), after=None, limit=51)
        print(f"catalog version {snap.label}: {plants} plants; runs per query: {args.runs}\n")
        print(f"{'query':45} {'rows':>6} {'p50 ms':>9} {'p95 ms':>9}")
        for label, (sql, params) in cases.items():
            rows, p50, p95 = await timed(conn, sql, params, args.runs)
            print(f"{label:45} {rows:6d} {p50:9.2f} {p95:9.2f}")
        if args.explain:
            for label, (sql, params) in cases.items():
                plan = await conn.fetch("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + sql, *params)
                print(f"\n== {label}\n" + "\n".join(r[0] for r in plan))
    sizes = await conn.fetch(
        "SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) AS total FROM pg_class "
        "WHERE relname IN ('plant_version', 'plant', 'plant_property_observation', 'plant_name', 'raw_record') "
        "ORDER BY pg_total_relation_size(oid) DESC")
    print("\n" + "\n".join(f"{r['relname']:30} {r['total']}" for r in sizes))
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
