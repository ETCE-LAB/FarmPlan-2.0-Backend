"""PostgreSQL integration tests for the import pipeline, versioning and job queue.

Tests in this module share one database and run in file order (each builds on the
catalog state left by the previous one).
"""
import asyncio

import pytest
import pytest_asyncio

from farmplan_catalog import datasets, db, jobs, versioning
from farmplan_catalog.errors import AlreadyExists, NotFound

import support

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env(tmp_path_factory):
    url = await support.fresh_database("farmplan_catalog_test_pipeline")
    root = tmp_path_factory.mktemp("datasets")
    settings = support.settings_for(url, root)
    pool = await db.create_pool(settings, role="worker", min_size=1, max_size=6)
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO data_source (source_id, code, name, kind, priority, license, "
                           "redistribution_allowed) VALUES (gen_random_uuid(), 'synthetic', "
                           "'Authorized synthetic Trefle-format fixtures, not real Trefle data', "
                           "'external_dataset', 50, 'Synthetic test fixture permission only', true)")
    yield {"pool": pool, "settings": settings, "root": root}
    await pool.close()


async def register_and_import(pool, settings, root, label, version=1, corrupt=False, options=None, stop_event=None):
    files = support.write_dataset(root, label, version, corrupt)
    async with pool.acquire() as conn:
        dataset = await datasets.register(conn, source="synthetic", adapter="trefle", name=f"Fixture {label}",
            version_label=label, files=files, redistribution_allowed=True, license="Synthetic test fixture permission only")
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"], options or {})
    return dataset, await support.run_claimed(pool, settings, job["job_id"], stop_event)


async def scalar(pool, sql, *args):
    async with pool.acquire() as conn:
        return await conn.fetchval(sql, *args)


async def test_initial_import_publishes_version_one(env):
    pool = env["pool"]
    dataset, (status, job) = await register_and_import(pool, env["settings"], env["root"], "v1")
    assert status == "succeeded", job["error_message"]
    async with pool.acquire() as conn:
        version = await versioning.latest(conn)
    assert version["label"] == "v1" and version["status"] == "published"
    # 7 detail/summary groups, two of which collapse to the same species; plus one summary-only entry.
    assert version["plant_count"] == 6
    assert await scalar(pool, "SELECT count(*) FROM raw_record WHERE dataset_id = $1", dataset["dataset_id"]) == 13
    assert await scalar(pool, "SELECT count(*) FROM plant WHERE needs_resolution") == 0
    async with pool.acquire() as conn:
        apple = await conn.fetchrow("SELECT * FROM plant_version WHERE name_sort = 'malus domestica' AND valid_to_seq IS NULL")
        onion = await conn.fetchrow("SELECT * FROM plant_version WHERE name_sort = 'allium cepa'")
    assert apple["abs_min_temp_c"] == -30 and float(apple["abs_min_ph"]) == 5.5 and apple["edible"] is True
    assert apple["opt_min_temp_c"] is None  # unknown stays NULL
    assert "GER" in apple["native_region_codes"] and "synthetic" in apple["source_codes"]
    assert onion is not None and onion["avg_height_cm"] is None
    assert job["progress"]["totals"]["normalize"]["records_written"] >= 6


async def test_reimport_is_idempotent_and_creates_no_version(env):
    pool = env["pool"]
    before = await scalar(pool, "SELECT count(*) FROM plant_property_observation")
    async with pool.acquire() as conn:
        dataset = await datasets.find(conn, "synthetic:v1")
        job = await jobs.enqueue(conn, "reprocess", dataset["dataset_id"])
    status, row = await support.run_claimed(pool, env["settings"], job["job_id"])
    assert status == "succeeded" and row["catalog_version_id"] is None
    assert await scalar(pool, "SELECT count(*) FROM plant_property_observation") == before
    assert await scalar(pool, "SELECT count(*) FROM plant_property_observation WHERE superseded_at IS NOT NULL") == 0
    assert await scalar(pool, "SELECT max(seq) FROM catalog_version") == 1


async def test_new_dataset_version_supersedes_and_keeps_history(env):
    pool = env["pool"]
    _, (status, job) = await register_and_import(pool, env["settings"], env["root"], "v2", version=2)
    assert status == "succeeded", job["error_message"]
    async with pool.acquire() as conn:
        latest = await versioning.latest(conn)
        pear_v1 = await conn.fetchval("SELECT avg_height_cm FROM plant_version WHERE name_sort = 'pyrus communis' "
                                      "AND valid_from_seq <= 1 AND (valid_to_seq IS NULL OR valid_to_seq > 1)")
        pear_v2 = await conn.fetchval("SELECT avg_height_cm FROM plant_version WHERE name_sort = 'pyrus communis' "
                                      "AND valid_to_seq IS NULL")
        superseded = await conn.fetchval("SELECT count(*) FROM plant_property_observation o JOIN plant p USING (plant_id) "
                                         "WHERE p.canonical_key = 'pyrus communis' AND o.property_code = 'avg_height_cm' "
                                         "AND o.superseded_at IS NOT NULL")
        revisions = await conn.fetchval("SELECT max(o.revision) FROM plant_property_observation o JOIN plant p USING (plant_id) "
                                        "WHERE p.canonical_key = 'pyrus communis' AND o.property_code = 'avg_height_cm'")
    assert latest["label"] == "v2"
    assert pear_v1 == 1000 and pear_v2 == 1200
    assert superseded == 1 and revisions == 2
    # Robinia is absent from dataset v2 but other datasets may still describe it: the plant
    # keeps its silver identity; its trefle names from v2 are simply not re-supplied.
    assert latest["plant_count"] >= 6 and latest["changed_count"] >= 2


async def test_failed_import_does_not_replace_published_version(env):
    pool = env["pool"]
    _, (status, job) = await register_and_import(pool, env["settings"], env["root"], "broken", corrupt=True)
    assert status == "failed" and job["error_code"] == "invalid_format"
    async with pool.acquire() as conn:
        assert (await versioning.latest(conn))["label"] == "v2"
        assert await conn.fetchval("SELECT count(*) FROM plant_version WHERE valid_to_seq IS NULL") == \
            (await versioning.latest(conn))["plant_count"]


async def test_concurrent_duplicate_import_is_rejected(env):
    pool = env["pool"]
    files = support.write_dataset(env["root"], "dup", 2)
    async with pool.acquire() as conn:
        dataset = await datasets.register(conn, source="trefle", adapter="trefle", name="dup", version_label="dup",
                                          files=files)
        first = await jobs.enqueue(conn, "import", dataset["dataset_id"])
        with pytest.raises(AlreadyExists):
            await jobs.enqueue(conn, "import", dataset["dataset_id"])
        await jobs.enqueue(conn, "reindex", None, {"mode": "search"})
        with pytest.raises(AlreadyExists):
            await jobs.enqueue(conn, "reindex", None, {"mode": "full"})
        await conn.execute("UPDATE catalog_job SET status = 'cancelled' WHERE kind = 'reindex' AND status = 'queued'")
        cancelled = await jobs.request_cancel(conn, first["job_id"])
    assert cancelled["status"] == "cancelled"


async def test_cancellation_of_running_job(env):
    pool = env["pool"]
    files = support.write_dataset(env["root"], "cancel", 2)
    async with pool.acquire() as conn:
        dataset = await datasets.register(conn, source="trefle", adapter="trefle", name="c", version_label="cancel",
                                          files=files)
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"])
        claimed = await jobs.claim(conn, "w", 60, 3, job_id=job["job_id"])
        await jobs.request_cancel(conn, job["job_id"])
    from farmplan_catalog.pipeline import run_job
    assert await run_job(pool, env["settings"], claimed, "w") == "cancelled"
    async with pool.acquire() as conn:
        assert (await jobs.get(conn, job["job_id"]))["status"] == "cancelled"
        assert (await versioning.latest(conn))["label"] == "v2"


async def test_graceful_shutdown_releases_and_resume_continues_from_checkpoint(env):
    pool = env["pool"]
    stop = asyncio.Event()
    stop.set()  # stop after the first committed batch
    _, (status, job) = await register_and_import(pool, env["settings"], env["root"], "resume", version=2,
                                                         stop_event=stop)
    assert status == "released" and job["status"] == "queued"
    assert job["checkpoint"]["completed"], "checkpoint must record completed stages"
    status, job = await support.run_claimed(pool, env["settings"], job["job_id"])
    assert status == "succeeded", job["error_message"]


async def test_full_reindex_without_changes_publishes_nothing_and_search_reindex_works(env):
    pool = env["pool"]
    async with pool.acquire() as conn:
        latest = (await versioning.latest(conn))["seq"]
        job = await jobs.enqueue(conn, "reindex", None, {"mode": "full"})
    status, _ = await support.run_claimed(pool, env["settings"], job["job_id"])
    assert status == "succeeded"
    async with pool.acquire() as conn:
        assert (await versioning.latest(conn))["seq"] == latest
        await conn.execute("UPDATE plant_version SET search_names = 'stale'")
        job = await jobs.enqueue(conn, "reindex", None, {"mode": "search"})
    status, _ = await support.run_claimed(pool, env["settings"], job["job_id"])
    assert status == "succeeded"
    assert await scalar(pool, "SELECT count(*) FROM plant_version WHERE search_names = 'stale'") == 0


async def test_version_resolution_and_retention(env):
    pool = env["pool"]
    async with pool.acquire() as conn:
        assert (await versioning.resolve_version(conn, "v1"))["seq"] == 1
        assert (await versioning.resolve_version(conn, "1"))["seq"] == 1
        assert (await versioning.resolve_version(conn, "latest"))["label"] == "v2"
        async with conn.transaction():
            retired = await versioning.apply_retention(conn, 1)
        assert retired == 1
        with pytest.raises(NotFound):
            await versioning.resolve_version(conn, "v1")
        # Rows only reachable from retired versions are purged; the latest stays complete.
        assert await conn.fetchval("SELECT count(*) FROM plant_version WHERE valid_to_seq IS NOT NULL AND valid_to_seq <= 2") == 0
        latest = await versioning.latest(conn)
        assert await conn.fetchval("SELECT count(*) FROM plant_version WHERE valid_to_seq IS NULL") == latest["plant_count"]
        assert await conn.fetchval("SELECT count(*) FROM catalog_outbox WHERE event_type = 'catalog.version.published'") == 2


async def test_duplicate_ids_in_a_source_file_are_reported_not_silently_dropped(env):
    import json
    pool = env["pool"]
    files = support.write_dataset(env["root"], "dupids", 2)
    path = env["root"] / "dupids" / "plant_details.json"
    details = json.loads(path.read_text())
    path.write_text(json.dumps(details + [dict(details[0], _list_id=999)]))
    async with pool.acquire() as conn:
        dataset = await datasets.register(conn, source="trefle", adapter="trefle", name="d", version_label="dupids",
                                          files=files)
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"], {"skip_publish": True})
    status, row = await support.run_claimed(pool, env["settings"], job["job_id"])
    assert status == "failed" and row["error_code"] == "failure_ratio_exceeded"
    async with pool.acquire() as conn:
        reasons = [r["reason_code"] for r in await conn.fetch(
            "SELECT reason_code FROM catalog_job_failure WHERE job_id = $1", job["job_id"])]
    assert reasons.count("duplicate_external_id") == 1
