"""Import safety regressions against real PostgreSQL, including blocked interleavings."""
import asyncio
import copy
import csv
import hashlib
import json
import uuid

import pytest
import pytest_asyncio

import support
from farmplan_catalog import datasets, db, jobs, resolver, silver, versioning
from farmplan_catalog.adapters import get_adapter
from farmplan_catalog.adapters.base import NormalizedPlant, ObservationInput, Reference
from farmplan_catalog.errors import FailedPrecondition, InvalidArgument, NotFound
from farmplan_catalog.pipeline import (ImportPipeline, JobContext, Progress, ValidationFailed,
                                      publish_version, run_job)
from farmplan_catalog.synchronization import BUILD_LOCK_KEY, lock_catalog

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def env(tmp_path):
    url = await support.fresh_database("farmplan_catalog_test_pipeline_safety")
    settings = support.settings_for(url, tmp_path)
    pool = await db.create_pool(settings, role="worker", min_size=1, max_size=6)
    source_id = uuid.uuid4()
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO data_source (source_id, code, name, kind, priority, license, "
            "redistribution_allowed) VALUES ($1, 'synthetic', 'Authorized synthetic fixtures only', "
            "'external_dataset', 50, 'Synthetic fixture permission, not verification of Trefle licensing', true)", source_id)
    yield dict(pool=pool, settings=settings, root=tmp_path, source_id=source_id)
    await pool.close()


async def enqueue_import(env, label, version=1, options=None, allowed=True, source="synthetic", mutate=None):
    files = support.write_dataset(env["root"], label, version)
    if mutate:
        path = env["root"] / label / "plant_details.json"
        path.write_text(json.dumps(mutate(json.loads(path.read_text()))))
    async with env["pool"].acquire() as conn:
        dataset = await datasets.register(conn, source=source, adapter="trefle", name="Synthetic fixtures",
            version_label=label, files=files, redistribution_allowed=allowed, license="Synthetic fixtures only")
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"], options or {})
    return dataset, job


async def imported(env, label, version=1):
    dataset, job = await enqueue_import(env, label, version)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded", dict(finished)
    return dataset, finished


async def reindex(env):
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reindex", options={"mode": "full"})
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded", dict(finished)
    return finished


async def current_pear(env):
    async with env["pool"].acquire() as conn:
        return await conn.fetchval("SELECT avg_height_cm FROM plant_version "
                                   "WHERE name_sort = 'pyrus communis' AND valid_to_seq IS NULL")


@pytest.mark.parametrize("mode", ["failed", "cancelled", "skip_publish"])
async def test_uneligible_staging_never_leaks_through_other_jobs(env, monkeypatch, mode):
    await imported(env, "baseline")
    original = ImportPipeline._normalize_batch
    calls = 0

    async def interrupt(self, *args):
        nonlocal calls
        await original(self, *args)
        calls += 1
        if calls == 1 and mode == "failed":
            raise ValidationFailed("injected_failure", "after a committed staging batch")
        if calls == 1 and mode == "cancelled":
            async with self.ctx.pool.acquire() as conn:
                await jobs.request_cancel(conn, self.ctx.job_id)

    monkeypatch.setattr(ImportPipeline, "_normalize_batch", interrupt)
    _, job = await enqueue_import(env, "unsafe", 2, {"skip_publish": mode == "skip_publish"})
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == ("succeeded" if mode == "skip_publish" else mode)
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_import_stage WHERE job_id = $1", job["job_id"]) > 0
        assert await conn.fetchval("SELECT count(*) FROM plant_property_observation WHERE job_id = $1", job["job_id"]) == 0
        assert await conn.fetchval("SELECT avg_height_cm FROM plant WHERE canonical_key = 'pyrus communis'") == 1000
    assert await current_pear(env) == 1000
    monkeypatch.setattr(ImportPipeline, "_normalize_batch", original)
    await reindex(env)
    await imported(env, "later", 1)
    assert await current_pear(env) == 1000
    if mode != "skip_publish":
        async with env["pool"].acquire() as conn:
            await jobs.resume(conn, finished["job_id"])
        status, _ = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
        assert status == "succeeded"
        assert await current_pear(env) == 1200


async def test_failure_after_gold_write_rolls_back_silver_gold_and_job_association(env, monkeypatch):
    await imported(env, "baseline")
    original = versioning.publish

    async def crash(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("crash before outer commit")

    monkeypatch.setattr(versioning, "publish", crash)
    _, job = await enqueue_import(env, "changed", 2)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["catalog_version_id"] is None
    assert finished["progress"]["totals"]["normalize"]["records_written"] == 0
    assert finished["progress"]["totals"]["normalize"]["records_staged"] > 0
    assert await current_pear(env) == 1000
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant_property_observation WHERE job_id = $1", job["job_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
        assert await conn.fetchval("SELECT count(*) FROM catalog_outbox WHERE event_type = 'catalog.version.published'") == 1
    monkeypatch.setattr(versioning, "publish", original)
    await reindex(env)
    assert await current_pear(env) == 1000


async def test_crash_after_publication_is_already_terminal_and_idempotent(env):
    _, job = await enqueue_import(env, "initial")
    async with env["pool"].acquire() as conn:
        claimed = await jobs.claim(conn, "worker", 60, 3, job_id=job["job_id"])
    ctx = JobContext(env["pool"], env["settings"], claimed, "worker", None)
    version_id = await ImportPipeline(ctx).run()  # process could die immediately here
    async with env["pool"].acquire() as conn:
        finished = await jobs.get(conn, job["job_id"])
        assert finished["status"] == "succeeded" and finished["catalog_version_id"] == version_id
    assert await run_job(env["pool"], env["settings"], claimed, "worker") == "succeeded"
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_version WHERE job_id = $1", job["job_id"]) == 1


async def wait_for_advisory_waiter(pool):
    for _ in range(200):
        async with pool.acquire() as conn:
            waiting = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND objid = $1 AND NOT granted AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))",
                BUILD_LOCK_KEY)
        if waiting:
            return
        await asyncio.sleep(.01)
    raise AssertionError("publication never reached the advisory lock")


@pytest.mark.parametrize("action", ["cancel", "expire", "reclaim"])
async def test_waiting_publication_fences_cancel_expiry_and_reclaimed_claim(env, action):
    await imported(env, "baseline")
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reindex", options={"mode": "full"})
        claimed = await jobs.claim(conn, "worker", 60, 3, job_id=job["job_id"])
    ctx = JobContext(env["pool"], env["settings"], claimed, "worker", None)
    async with env["pool"].acquire() as blocker:
        async with blocker.transaction():
            await lock_catalog(blocker)
            task = asyncio.create_task(publish_version(ctx, [], "blocked publication"))
            await wait_for_advisory_waiter(env["pool"])
            async with env["pool"].acquire() as conn:
                if action == "cancel":
                    await jobs.request_cancel(conn, job["job_id"])
                else:
                    await conn.execute("UPDATE catalog_job SET lease_expires_at = clock_timestamp() - interval '1 second' "
                                       "WHERE job_id = $1", job["job_id"])
                    if action == "reclaim":
                        # Reusing a worker name must not let an old attempt pass the fence.
                        newer = await jobs.claim(conn, "worker", 60, 3, job_id=job["job_id"])
                        assert newer["attempt"] == claimed["attempt"] + 1
    with pytest.raises(jobs.JobCancelled if action == "cancel" else jobs.LeaseLost):
        await asyncio.wait_for(task, 5)
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
        assert (await jobs.get(conn, job["job_id"]))["catalog_version_id"] is None


async def test_silver_writer_and_publication_are_actually_serialized(env):
    await imported(env, "baseline")
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reindex", options={"mode": "full"})
        claimed = await jobs.claim(conn, "worker", 60, 3, job_id=job["job_id"])
    ctx = JobContext(env["pool"], env["settings"], claimed, "worker", None)
    async with env["pool"].acquire() as writer:
        async with writer.transaction():
            # No Python lock call: the migration trigger must cover direct SQL too.
            await writer.execute("UPDATE plant SET common_name = 'Concurrent pear', needs_resolution = true "
                                 "WHERE canonical_key = 'pyrus communis'")
            task = asyncio.create_task(publish_version(ctx, [], "concurrent full resolution"))
            await wait_for_advisory_waiter(env["pool"])
            assert not task.done()
    assert await asyncio.wait_for(task, 5) is not None
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT common_name FROM plant_version WHERE name_sort = 'pyrus communis' "
                                   "AND valid_to_seq IS NULL") == "Concurrent pear"
        assert await conn.fetchval("SELECT count(*) FROM plant WHERE needs_resolution") == 0


async def test_exhaustion_and_old_attempt_cannot_be_overwritten_by_finish(env):
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reindex")
        old = await jobs.claim(conn, "worker", 60, 1, job_id=job["job_id"])
        await conn.execute("UPDATE catalog_job SET lease_expires_at = clock_timestamp() - interval '1 second'")
        assert await jobs.claim(conn, "new", 60, 1, job_id=job["job_id"]) is None
        assert not await jobs.finish(conn, job["job_id"], "worker", "succeeded", attempt=old["attempt"])
        finished = await jobs.get(conn, job["job_id"])
        assert finished["status"] == "failed" and finished["error_code"] == "attempts_exhausted"
        assert finished["lease_owner"] is None


@pytest.mark.parametrize("blocked", ["source", "dataset"])
async def test_redistribution_flags_do_not_exclude_import_or_change_metadata(env, blocked):
    dataset, job = await enqueue_import(env, "restricted", allowed=blocked != "dataset",
                                        source="trefle" if blocked == "source" else "synthetic")
    async with env["pool"].acquire() as conn:
        source_before = await conn.fetchrow("SELECT license, redistribution_allowed FROM data_source WHERE code = $1",
                                           "trefle" if blocked == "source" else "synthetic")
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["error_code"] is None
    assert finished["catalog_version_id"] is not None
    assert finished["progress"]["records_written"] > 0
    assert finished["progress"].get("license_exclusion", {"records": 0, "datasets": 0}) == {"records": 0, "datasets": 0}
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant") > 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
                                   "AND stage = 'license_exclusion'", job["job_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_outbox WHERE event_type = 'catalog.version.published'") == 1
        metadata = await datasets.get(conn, dataset["dataset_id"])
        assert metadata["license"] == dataset["license"]
        assert metadata["redistribution_allowed"] == dataset["redistribution_allowed"]
        source = await conn.fetchrow("SELECT license, redistribution_allowed FROM data_source WHERE code = $1",
                                    "trefle" if blocked == "source" else "synthetic")
        assert source["redistribution_allowed"] is (blocked != "source")
        assert source == source_before
    await reindex(env)
    assert await current_pear(env) == 1000


@pytest.mark.parametrize("blocked", ["source", "dataset"])
async def test_existing_silver_redistribution_flags_do_not_block_full_reindex(env, blocked):
    dataset, _ = await imported(env, "baseline")
    async with env["pool"].acquire() as conn:
        if blocked == "dataset":
            await conn.execute("UPDATE dataset SET redistribution_allowed = false WHERE dataset_id = $1", dataset["dataset_id"])
        else:
            await conn.execute("UPDATE data_source SET redistribution_allowed = false WHERE source_id = $1", env["source_id"])
        job = await jobs.enqueue(conn, "reindex", options={"mode": "full"})
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["error_code"] is None
    assert await current_pear(env) == 1000


async def test_resumed_files_are_rehashed_even_after_validation_checkpoint(env):
    _, job = await enqueue_import(env, "resume")
    stop = asyncio.Event()
    stop.set()
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"], stop)
    assert status == "released" and "validate" in finished["checkpoint"]["completed"]
    path = env["root"] / "resume/plant_details.json"
    path.write_text(path.read_text() + " ")
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "checksum_mismatch"


async def test_supplied_integrity_metadata_is_preserved_and_checked(env):
    files = support.write_dataset(env["root"], "metadata")
    path = env["root"] / files[0]["path"]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    files[0].update(sha256=digest.upper(), size_bytes=path.stat().st_size + 1)
    async with env["pool"].acquire() as conn:
        dataset = await datasets.register(conn, source="synthetic", adapter="trefle", name="Metadata",
            version_label="metadata", files=files, redistribution_allowed=True)
        assert dataset["files"][0]["sha256"] == digest
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"])
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "size_mismatch"
    for value in (True, -1, "10"):
        with pytest.raises(InvalidArgument):
            datasets.validate_files("trefle", [dict(f, size_bytes=value) for f in files])
    with pytest.raises(InvalidArgument):
        datasets.validate_files("trefle", [dict(f, sha256="not-a-checksum") for f in files])


async def test_bronze_rejections_count_toward_failure_ratio_and_counts_keep_both_roles(env):
    dataset, job = await enqueue_import(env, "reject", mutate=lambda records: records + [None] * 10)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "failure_ratio_exceeded"
    async with env["pool"].acquire() as conn:
        counts = (await datasets.get(conn, dataset["dataset_id"]))["record_counts"]
        assert counts == {"summary": 7, "detail": 6}
        assert await conn.fetchval("SELECT count(*) FROM plant") == 0


async def test_normalization_save_rollback_restores_stats_and_cursor(env, monkeypatch):
    dataset, job = await enqueue_import(env, "rollback")
    async with env["pool"].acquire() as conn:
        claimed = await jobs.claim(conn, "worker", 60, 3, job_id=job["job_id"])
    ctx = JobContext(env["pool"], env["settings"], claimed, "worker", None)
    pipeline = ImportPipeline(ctx)
    pipeline.dataset, pipeline.adapter = dataset, get_adapter("trefle")
    summaries, details = support.trefle_records()
    progress, state = Progress("normalize"), {"last_raw_id": 0}
    before = copy.copy(progress.__dict__)

    async def lose_lease(*args, **kwargs):
        raise jobs.LeaseLost()

    monkeypatch.setattr(ctx, "save", lose_lease)
    with pytest.raises(jobs.LeaseLost):
        await pipeline._normalize_batch("normalize", env["source_id"],
            [(str(details[0]["id"]), details[0], {"summary": summaries[0]})], progress, state, "last_raw_id", 5)
    assert progress.__dict__ == before and state == {"last_raw_id": 0} and ctx.totals == {}
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_import_stage") == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure") == 0


def plant_input(name="Example original", value=10, external="123"):
    return NormalizedPlant(record_ref="record:" + external, canonical_key=name.lower(), scientific_name=name,
        references=[Reference("trefle_species", external)],
        observations=[] if value is None else [ObservationInput("avg_height_cm", value, "cm", {"value": value})])


async def test_removed_and_reappearing_observation_revisions_are_monotonic(env):
    dataset, _ = await enqueue_import(env, "revisions")
    async with env["pool"].acquire() as conn:
        for value in (10, None, 20, None, 30):
            async with conn.transaction():
                await silver.write_plants(conn, env["source_id"], dataset["dataset_id"], None, [plant_input(value=value)])
        rows = await conn.fetch("SELECT revision, value FROM plant_property_observation ORDER BY observation_id")
        assert [(r["revision"], r["value"]) for r in rows] == [(1, 10), (2, 20), (3, 30)]


async def test_stable_external_identity_survives_rename_and_collisions_do_not_merge(env):
    dataset, _ = await enqueue_import(env, "identity")
    async with env["pool"].acquire() as conn:
        async with conn.transaction():
            await silver.write_plants(conn, env["source_id"], dataset["dataset_id"], None, [plant_input()])
        original = await conn.fetchval("SELECT plant_id FROM plant WHERE canonical_key = 'example original'")
        async with conn.transaction():
            await silver.write_plants(conn, env["source_id"], dataset["dataset_id"], None,
                                       [plant_input("Example renamed", 20)])
        assert await conn.fetchval("SELECT plant_id FROM plant WHERE canonical_key = 'example renamed'") == original
        assert await conn.fetchval("SELECT count(*) FROM plant") == 1
        async with conn.transaction():
            await silver.write_plants(conn, env["source_id"], dataset["dataset_id"], None,
                                       [plant_input("Example other", 40, "456")])
        with pytest.raises(FailedPrecondition, match="collides"):
            async with conn.transaction():
                await silver.write_plants(conn, env["source_id"], dataset["dataset_id"], None,
                                           [plant_input("Example other", 30)])
        assert await conn.fetchval("SELECT count(*) FROM plant") == 2
        assert await conn.fetchval("SELECT count(DISTINCT plant_id) FROM plant_external_id WHERE external_id = '123'") == 1


async def test_private_observations_require_matching_owner_and_public_verified_is_active_only(env):
    owner, other = uuid.uuid4(), uuid.uuid4()
    private, public = uuid.uuid4(), uuid.uuid4()
    async with env["pool"].acquire() as conn:
        async with conn.transaction():
            for plant_id, visibility, review in ((private, "private", "not_required"), (public, "public", "verified")):
                await conn.execute("INSERT INTO plant (plant_id, scientific_name, canonical_key, origin, owner_id, "
                    "visibility, review_status) VALUES ($1, 'Owner plant', $2, 'user', $3, $4, $5)",
                    plant_id, str(plant_id), owner, visibility, review)
                for code, value, status, who in (("avg_height_cm", 100, "private", owner),
                        ("max_height_cm", 200, "pending", owner), ("max_width_cm", 999, "pending", other),
                        ("light_index", 5, "active", None)):
                    await conn.execute("INSERT INTO plant_property_observation (plant_id, property_code, source_id, "
                        "external_id, value, status, owner_id) VALUES ($1, $2, $3, $2, $4, $5, $6)",
                        plant_id, code, env["source_id"], value, status, who)
            await resolver.resolve_plants(conn, [private, public])
        private_profile = await conn.fetchval("SELECT profile FROM plant WHERE plant_id = $1", private)
        public_profile = await conn.fetchval("SELECT profile FROM plant WHERE plant_id = $1", public)
        assert set(private_profile["properties"]) == {"avg_height_cm", "max_height_cm", "light_index"}
        assert set(public_profile["properties"]) == {"light_index"}
        overlay = await resolver.load_owner_profile(conn, public, owner)
        assert set(overlay["properties"]) == {"avg_height_cm", "max_height_cm", "light_index"}
        with pytest.raises(NotFound, match="plant not found"):
            await resolver.load_owner_profile(conn, public, other)
        await versioning.publish(conn)
        gold = await conn.fetchval("SELECT profile FROM plant_version WHERE plant_id = $1", public)
        assert set(gold["properties"]) == {"light_index"}


async def test_publication_holds_job_fence_until_terminal_commit(env, monkeypatch):
    await imported(env, "baseline")
    async with env["pool"].acquire() as conn:
        await conn.execute("UPDATE plant SET common_name = 'Fenced pear', needs_resolution = true "
                           "WHERE canonical_key = 'pyrus communis'")
        job = await jobs.enqueue(conn, "reindex", options={"mode": "full"})
        claimed = await jobs.claim(conn, "worker", 60, 3, job_id=job["job_id"])
    entered, release = asyncio.Event(), asyncio.Event()
    original = versioning.publish

    async def paused_publish(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(versioning, "publish", paused_publish)
    ctx = JobContext(env["pool"], env["settings"], claimed, "worker", None)
    publishing = asyncio.create_task(publish_version(ctx, [], "fenced commit"))
    await asyncio.wait_for(entered.wait(), 5)

    async def cancel():
        async with env["pool"].acquire() as conn:
            return await jobs.request_cancel(conn, job["job_id"])

    cancelling = asyncio.create_task(cancel())
    try:
        for _ in range(200):
            async with env["pool"].acquire() as conn:
                waiting = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND query LIKE 'SELECT status FROM catalog_job%')")
            if waiting:
                break
            await asyncio.sleep(.01)
        else:
            raise AssertionError("cancellation never blocked on the publication fence")
        assert not cancelling.done()
    finally:
        release.set()
    assert await asyncio.wait_for(publishing, 5) is not None
    with pytest.raises(FailedPrecondition, match="already succeeded"):
        await asyncio.wait_for(cancelling, 5)
    async with env["pool"].acquire() as conn:
        finished = await jobs.get(conn, job["job_id"])
        assert finished["status"] == "succeeded" and not finished["cancel_requested"]
        assert finished["catalog_version_id"] is not None


async def test_legacy_in_place_failed_import_requires_explicit_reconciliation(env):
    await imported(env, "baseline")
    async with env["pool"].acquire() as conn:
        await conn.execute("INSERT INTO catalog_job (job_id, kind, status, checkpoint) "
                           "VALUES ($1, 'import', 'failed', $2)", uuid.uuid4(),
                           {"normalize": {"last_raw_id": 100}, "completed": ["validate"]})
        with pytest.raises(FailedPrecondition) as error:
            await versioning.publish(conn)
        assert error.value.reason == "legacy_import_reconciliation_required"
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1


@pytest.mark.parametrize("kind", ["gbif", "ipni", "powo", "wfo"])
async def test_ambiguous_upstream_references_are_evidence_not_identity_keys(env, kind):
    def conflicting(records):
        # Distinct native identities, deliberately across writer batches.
        for index in (1, 5):
            records[index]["main_species"]["sources"] = [
                {"name": kind, "id": "3042291", "citation": "Conflicting upstream evidence",
                 "url": "https://example.org/reference"}]
        # Multiple references alone do not prove ambiguity; keep the other ID.
        records[5]["main_species"]["sources"].append({"name": kind, "id": "other"})
        return records

    dataset, job = await enqueue_import(env, "quarantine", mutate=conflicting)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded", dict(finished)
    async with env["pool"].acquire() as conn:
        identities = await conn.fetch("SELECT plant_id FROM plant WHERE scientific_name = ANY($1::text[])",
                                      ["Pyrus communis", "Mentha × piperita"])
        assert len({r["plant_id"] for r in identities}) == 2
        refs = await conn.fetch("SELECT * FROM plant_external_id WHERE id_type = $1 AND external_id = '3042291'",
                                "quarantined:" + kind)
        assert len(refs) == 2
        assert all(r["citation"] == "Conflicting upstream evidence" for r in refs)
        assert all(r["url"] == "https://example.org/reference" for r in refs)
        assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM plant_external_id "
                                       "WHERE id_type = $1 AND external_id = '3042291')", kind)
        assert await conn.fetchval("SELECT count(*) FROM plant_external_id WHERE id_type = $1 "
                                   "AND external_id = 'other'", kind) == 1
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
            "AND reason_code = 'ambiguous_upstream_reference'", job["job_id"]) == 2
        raw = await conn.fetchval("SELECT payload FROM raw_record WHERE dataset_id = $1 "
                                  "AND record_role = 'detail' AND external_id = '9002'", dataset["dataset_id"])
        assert raw["main_species"]["sources"][0]["name"] == kind
        assert await conn.fetchval("SELECT count(*) FROM plant_version WHERE valid_to_seq IS NULL "
            "AND profile->'references' @> $1::jsonb", [{"id_type": "quarantined:" + kind,
                                                        "external_id": "3042291"}]) == 2
    # Reprocessing preserves UUIDs, quarantine and review evidence without churn.
    async with env["pool"].acquire() as conn:
        again = await jobs.enqueue(conn, "reprocess", dataset["dataset_id"], {})
    status, finished = await support.run_claimed(env["pool"], env["settings"], again["job_id"])
    assert status == "succeeded", dict(finished)
    assert finished["catalog_version_id"] is None
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant_external_id WHERE id_type = $1",
                                   "quarantined:" + kind) == 2


async def test_quarantine_remains_sticky_when_later_dataset_has_only_one_claim(env):
    def conflicting(records):
        for index in (1, 5):
            records[index]["main_species"]["sources"] = [{"name": "GBIF", "id": "shared"}]
        return records

    _, initial = await enqueue_import(env, "ambiguous-first", mutate=conflicting)
    assert (await support.run_claimed(env["pool"], env["settings"], initial["job_id"]))[0] == "succeeded"

    def single(records):
        records[1]["main_species"]["sources"] = [{"name": "GBIF", "id": "shared"}]
        return records

    _, job = await enqueue_import(env, "single-later", mutate=single)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded", dict(finished)
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant_external_id WHERE id_type = 'gbif' "
                                   "AND external_id = 'shared'") == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
                                   "AND stage = 'reference_review'", job["job_id"]) == 1


async def test_new_quarantine_does_not_rewrite_existing_silver_identity(env):
    def baseline(records):
        records[1]["main_species"]["sources"] = [{"name": "GBIF", "id": "shared"}]
        return records

    _, initial = await enqueue_import(env, "before-conflict", mutate=baseline)
    assert (await support.run_claimed(env["pool"], env["settings"], initial["job_id"]))[0] == "succeeded"

    def conflicting(records):
        baseline(records)
        records[5]["main_species"]["sources"] = [{"name": "GBIF", "id": "shared"}]
        return records

    _, job = await enqueue_import(env, "later-conflict", mutate=conflicting)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "identity_collision"
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant_external_id WHERE id_type = 'gbif' "
                                   "AND external_id = 'shared'") == 1
        assert await conn.fetchval("SELECT count(*) FROM plant_external_id WHERE id_type = 'quarantined:gbif'") == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
                                   "AND stage = 'reference_review'", job["job_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1


async def test_conflicting_stable_identity_in_separate_stage_batches_is_rejected(env):
    def conflicting(records):
        records[4]["main_species"]["scientific_name"] = "Malus conflicting"
        return records

    _, job = await enqueue_import(env, "conflicting", mutate=conflicting)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "identity_collision"
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_import_stage") >= 6
        assert await conn.fetchval("SELECT count(*) FROM plant") == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 0


async def test_resume_rejects_replaced_registration_metadata(env):
    dataset, job = await enqueue_import(env, "metadata-resume")
    stop = asyncio.Event()
    stop.set()
    status, _ = await support.run_claimed(env["pool"], env["settings"], job["job_id"], stop)
    assert status == "released"
    async with env["pool"].acquire() as conn:
        files = (await datasets.get(conn, dataset["dataset_id"]))["files"]
        path = env["root"] / files[0]["path"]
        path.write_text(path.read_text() + " ")
        files[0].update(sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size_bytes=path.stat().st_size)
        await conn.execute("UPDATE dataset SET files = $2 WHERE dataset_id = $1", dataset["dataset_id"], files)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "checksum_mismatch"


async def enqueue_csv(env, label, *, allowed=True, rows=None):
    path = env["root"] / f"{label}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(["source_id", "Name Latin", "German name", "English name", "Mature height (m)",
                         "Typical share %", "Hardiness zones", "Recommended spacing (m)"])
        writer.writerows(rows if rows is not None else [
            ["001", "Malus domestica", "Apfel", "Apple", "4–6", "12,5", "5a; 6b", "3"],
            ["002", "Pyrus communis", "Birne", "Pear", "6", "20", "6a", "4"]])
    files = [{"role": "records", "path": path.name,
              "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size_bytes": path.stat().st_size}]
    async with env["pool"].acquire() as conn:
        dataset = await datasets.register(conn, source="synthetic", adapter="treeline", name="Synthetic CSV fixtures",
            version_label=label, files=files, redistribution_allowed=allowed,
            license="Synthetic CSV fixture permission only; not verification of legacy Treeline licensing")
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"])
    return dataset, job


@pytest.mark.parametrize("allowed", [True, False])
async def test_csv_pipeline_streams_with_explicit_synthetic_license_fixture(env, allowed):
    dataset, job = await enqueue_csv(env, "csv-fixture", allowed=allowed)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    async with env["pool"].acquire() as conn:
        stored = await datasets.get(conn, dataset["dataset_id"])
        assert stored["record_counts"] == {"records": 2}
        assert stored["files"][0]["sha256"] == dataset["files"][0]["sha256"]
        assert await conn.fetchval("SELECT payload->>'typical_share' FROM raw_record "
            "WHERE dataset_id = $1 AND external_id = '001'", dataset["dataset_id"]) == "12,5"
        assert status == "succeeded", dict(finished)
        assert finished["catalog_version_id"] is not None
        assert finished["progress"].get("license_exclusion", {"records": 0, "datasets": 0}) == {"records": 0, "datasets": 0}
        assert finished["progress"]["records_written"] == finished["progress"]["totals"]["normalize"]["records_written"] == 2
        assert finished["progress"]["records_read"] == 2
        apple = await conn.fetchrow("SELECT * FROM plant_version WHERE scientific_name = 'Malus domestica'")
        assert apple["common_name"] == "Apfel" and apple["avg_height_cm"] == 500 and apple["max_height_cm"] == 600
        assert apple["profile"]["properties"]["typical_share_pct"]["value"] == 12.5
        assert apple["profile"]["properties"]["hardiness_zone"]["value"] == "5a; 6b"
        assert await conn.fetchval("SELECT external_id FROM plant_external_id WHERE plant_id = $1 "
                                   "AND id_type = 'treeline_source_id'", apple["plant_id"]) == "001"
        observation_count = await conn.fetchval("SELECT count(*) FROM plant_property_observation")
        assert await conn.fetchval("SELECT count(*) FROM catalog_observation_dataset WHERE dataset_id = $1",
                                   dataset["dataset_id"]) == observation_count
        reprocess = await jobs.enqueue(conn, "reprocess", dataset["dataset_id"])
    status, repeated = await support.run_claimed(env["pool"], env["settings"], reprocess["job_id"])
    assert status == "succeeded" and repeated["catalog_version_id"] is None
    assert repeated["progress"]["records_written"] == 0 and repeated["progress"]["records_unchanged"] == 2
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant_property_observation") == observation_count
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
    _, renamed_job = await enqueue_csv(env, "csv-renamed", rows=[
        ["001", "Malus renamed", "Apfel", "Apple", "4–6", "12,5", "5a; 6b", "3"],
        ["002", "Pyrus communis", "Birne", "Pear", "6", "20", "6a", "4"]])
    status, renamed = await support.run_claimed(env["pool"], env["settings"], renamed_job["job_id"])
    assert status == "succeeded", dict(renamed)
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT plant_id FROM plant WHERE scientific_name = 'Malus renamed'") == apple["plant_id"]
        assert await conn.fetchval("SELECT count(*) FROM plant") == 2


@pytest.mark.parametrize("content", ["Name Latin;Mature height (m)\nMalus domestica;5\n",
                                      'source_id;Name Latin\n001;"unclosed\n'])
async def test_csv_structural_validation_uses_adapter_and_never_promotes_malformed_input(env, content):
    path = env["root"] / "invalid.csv"
    path.write_text(content)
    async with env["pool"].acquire() as conn:
        dataset = await datasets.register(conn, source="synthetic", adapter="treeline", name="Malformed synthetic CSV",
            version_label="invalid-csv", files=[{"role": "records", "path": path.name}], redistribution_allowed=True,
            license="Synthetic fixture permission only")
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"])
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "invalid_format"
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM raw_record") == 0
        assert await conn.fetchval("SELECT count(*) FROM plant") == 0


async def test_stream_validation_keeps_trefle_json_array_root_requirement(env):
    _, job = await enqueue_import(env, "object-root")
    (env["root"] / "object-root/plants.json").write_text('{}')
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "invalid_format"


async def test_no_change_import_retains_original_observations_and_adds_dataset_evidence(env):
    original_dataset, _ = await imported(env, "original")
    async with env["pool"].acquire() as conn:
        original = await conn.fetch("SELECT observation_id, dataset_id, job_id, revision, recorded_at "
                                    "FROM plant_property_observation ORDER BY observation_id")
    repeated_dataset, repeated = await imported(env, "identical")
    assert repeated["catalog_version_id"] is None
    assert repeated["progress"]["records_written"] == 0 and repeated["progress"]["records_unchanged"] > 0
    async with env["pool"].acquire() as conn:
        assert await conn.fetch("SELECT observation_id, dataset_id, job_id, revision, recorded_at "
                               "FROM plant_property_observation ORDER BY observation_id") == original
        assert all(r["dataset_id"] == original_dataset["dataset_id"] for r in original)
        assert await conn.fetchval("SELECT count(*) FROM catalog_observation_dataset WHERE dataset_id = $1 "
            "AND job_id = $2", repeated_dataset["dataset_id"], repeated["job_id"]) == len(original)
        assert await conn.fetchval("SELECT count(*) FROM catalog_observation_dataset") == 2 * len(original)
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
        # Later, identical-value evidence retains its metadata without blocking publication.
        await conn.execute("UPDATE dataset SET redistribution_allowed = false WHERE dataset_id = $1",
                           repeated_dataset["dataset_id"])
        reindex_job = await jobs.enqueue(conn, "reindex", options={"mode": "full"})
    status, finished = await support.run_claimed(env["pool"], env["settings"], reindex_job["job_id"])
    assert status == "succeeded" and finished["error_code"] is None
    assert await current_pear(env) == 1000
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_observation_dataset WHERE dataset_id = $1",
                                   repeated_dataset["dataset_id"]) == len(original)
        assert not (await datasets.get(conn, repeated_dataset["dataset_id"]))["redistribution_allowed"]


@pytest.mark.parametrize("signal", ["failure", "cancel"])
async def test_no_change_evidence_rolls_back_with_partially_promoted_batch(env, monkeypatch, signal):
    await imported(env, "original")
    repeated_dataset, job = await enqueue_import(env, "identical")
    original_writer = silver.write_plants

    async def interrupt(*args, **kwargs):
        await original_writer(*args, **kwargs)
        if signal == "cancel":
            raise jobs.JobCancelled()
        raise RuntimeError("after partially promoted dataset evidence")

    monkeypatch.setattr(silver, "write_plants", interrupt)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == ("failed" if signal == "failure" else "cancelled")
    assert finished["catalog_version_id"] is None and finished["progress"]["records_written"] == 0
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_observation_dataset WHERE dataset_id = $1",
                                   repeated_dataset["dataset_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM plant_property_observation WHERE dataset_id = $1",
                                   repeated_dataset["dataset_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
        assert await conn.fetchval("SELECT count(*) FROM catalog_import_stage WHERE job_id = $1", job["job_id"]) > 0
    monkeypatch.setattr(silver, "write_plants", original_writer)
    assert (await reindex(env))["catalog_version_id"] is None


@pytest.mark.parametrize("blocked", ["source", "dataset"])
async def test_redistribution_flags_do_not_bypass_silver_writer(env, monkeypatch, blocked):
    original = silver.write_plants
    calls = 0

    async def write(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(silver, "write_plants", write)
    _, job = await enqueue_import(env, "early-denial", allowed=blocked != "dataset",
                                  source="trefle" if blocked == "source" else "synthetic")
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["error_code"] is None
    assert calls > 0 and finished["progress"]["records_written"] > 0
    assert finished["catalog_version_id"] is not None


async def test_publication_ignores_redistribution_flag_changed_after_promotion(env, monkeypatch):
    original = silver.write_plants
    async def revoke(conn, source_id, dataset_id, *args, **kwargs):
        result = await original(conn, source_id, dataset_id, *args, **kwargs)
        await conn.execute("UPDATE dataset SET redistribution_allowed = false WHERE dataset_id = $1", dataset_id)
        return result
    monkeypatch.setattr(silver, "write_plants", revoke)
    _, job = await enqueue_import(env, "late-denial")
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["catalog_version_id"] is not None
    assert await current_pear(env) == 1000
    async with env["pool"].acquire() as conn:
        assert not await conn.fetchval("SELECT redistribution_allowed FROM dataset WHERE dataset_id = $1",
                                       finished["dataset_id"])


async def test_rollback_expired_lease_records_terminal_failure(env, monkeypatch):
    from dataclasses import replace
    settings = replace(env["settings"], job_lease_seconds=1)
    async def fail_after_lease(*args, **kwargs):
        await asyncio.sleep(1.1)
        raise FailedPrecondition("injected failure after work", reason="injected_precondition_failure")
    monkeypatch.setattr(silver, "write_plants", fail_after_lease)
    _, job = await enqueue_import(env, "expired-rollback")
    status, finished = await support.run_claimed(env["pool"], settings, job["job_id"])
    assert status == "failed" and finished["error_code"] == "injected_precondition_failure"
    async with env["pool"].acquire() as conn:
        assert await jobs.claim(conn, "other", 30, 3, job["job_id"]) is None
        assert await conn.fetchval("SELECT count(*) FROM plant") == 0


@pytest.mark.parametrize("takeover_first", [False, True])
async def test_expired_failure_serializes_with_takeover(env, takeover_first):
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reindex")
        old = await jobs.claim(conn, "same-worker", 0.01, 3, job["job_id"])
        await asyncio.sleep(0.03)
        newer = await jobs.claim(conn, "same-worker", 30, 3, job["job_id"]) if takeover_first else None
        finished = await jobs.finish(conn, job["job_id"], "same-worker", "failed",
            error_code="denied", attempt=old["attempt"], claim_token=old["claim_token"],
            allow_expired_failure=True)
        assert finished is not takeover_first
        if newer:
            current = await jobs.get(conn, job["job_id"])
            assert current["claim_token"] == newer["claim_token"] and current["status"] == "running"
        else:
            assert await jobs.claim(conn, "other", 30, 3, job["job_id"]) is None


async def test_failure_waiting_on_concurrent_takeover_cannot_overwrite(env):
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reindex")
        old = await jobs.claim(conn, "same-worker", 0.01, 3, job["job_id"])
    await asyncio.sleep(0.03)
    async with env["pool"].acquire() as takeover, env["pool"].acquire() as stale:
        async with takeover.transaction():
            newer = await jobs.claim(takeover, "same-worker", 30, 3, job["job_id"])
            task = asyncio.create_task(jobs.finish(stale, job["job_id"], "same-worker", "failed",
                attempt=old["attempt"], claim_token=old["claim_token"], allow_expired_failure=True))
            await asyncio.sleep(0.05)
            assert not task.done()
        assert not await asyncio.wait_for(task, 2)
        current = await jobs.get(stale, job["job_id"])
        assert current["claim_token"] == newer["claim_token"] and current["status"] == "running"


@pytest.mark.parametrize("status,attempt,token", [("succeeded", 1, True), ("failed", None, True),
                                                  ("failed", 1, False)])
async def test_expired_failure_requires_terminal_error_and_exact_claim(env, status, attempt, token):
    async with env["pool"].acquire() as conn:
        with pytest.raises(ValueError):
            await jobs.finish(conn, uuid.uuid4(), "worker", status, attempt=attempt,
                              claim_token=uuid.uuid4() if token else None, allow_expired_failure=True)


@pytest.mark.parametrize("dry,allowed", [(True, False), (False, True), (False, False)])
async def test_partial_import_report_preserves_transactions_without_license_exclusions(env, dry, allowed):
    from farmplan_catalog.service import CatalogService

    env["settings"] = support.settings_for(env["settings"].database_url, env["root"],
                                           CATALOG_IMPORT_MAX_FAILURE_RATIO="0.5")
    dataset, job = await enqueue_import(env, "report", options={"skip_publish": dry}, allowed=allowed,
                                        mutate=lambda rows: rows + [copy.deepcopy(rows[0])])
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    service = CatalogService(env["pool"], env["settings"])
    async with env["pool"].acquire() as conn:
        message = await service._job_message(conn, finished)
        shared = await conn.fetchval("SELECT count(*) FROM plant")
    report = message.report
    assert report.has_warnings and report.record_errors == 1
    assert report.values_rejected > 0 and report.records_prepared == 7
    assert report.phases["bronze:detail"].records_read == 7
    assert report.phases["bronze:detail"].records_failed == 1
    assert report.phases["normalize"].records_read == 7
    if dry:
        assert status == "succeeded" and report.dry_run
        assert report.records_committed == 0 and not report.published and shared == 0
        assert "no shared catalog writes" in report.summary
    else:
        assert status == "succeeded" and report.records_committed == 7
        assert report.published and shared > 0
    assert report.records_excluded == 0 and report.datasets_excluded == 0


@pytest.mark.parametrize("blocked", ["source", "dataset"])
async def test_flagged_import_publishes_changes_and_allows_later_imports(env, blocked):
    _, baseline = await imported(env, "allowed-baseline")
    if blocked == "source":
        async with env["pool"].acquire() as conn:
            await conn.execute("UPDATE data_source SET redistribution_allowed = false WHERE source_id = $1",
                               env["source_id"])
    _, job = await enqueue_import(env, "flagged-changes", 2, allowed=blocked != "dataset")
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["catalog_version_id"] is not None
    assert finished["progress"]["records_written"] > 0
    assert await current_pear(env) == 1200
    async with env["pool"].acquire() as conn:
        assert (await versioning.latest(conn))["catalog_version_id"] != baseline["catalog_version_id"]
        assert await conn.fetchval("SELECT count(*) FROM plant_property_observation WHERE job_id = $1", job["job_id"]) > 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_observation_dataset WHERE job_id = $1", job["job_id"]) > 0
        assert await conn.fetchval("SELECT status FROM dataset WHERE dataset_id = $1", finished["dataset_id"]) == "imported"
        claim = await jobs.claim(conn, "other", 60, 3, job_id=job["job_id"])
        assert claim is None
    assert (await reindex(env))["catalog_version_id"] is None
    await imported(env, "later-allowed")
    assert await current_pear(env) == 1000


@pytest.mark.parametrize("blocked", ["source", "dataset"])
async def test_reprocess_flagged_dataset_preserves_shared_data_and_metadata(env, blocked):
    dataset, original = await enqueue_import(env, "restricted-reprocess", allowed=blocked != "dataset",
                                             source="trefle" if blocked == "source" else "synthetic")
    status, initial = await support.run_claimed(env["pool"], env["settings"], original["job_id"])
    assert status == "succeeded" and initial["catalog_version_id"] is not None
    async with env["pool"].acquire() as conn:
        job = await jobs.enqueue(conn, "reprocess", dataset["dataset_id"])
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["error_code"] is None
    assert finished["progress"]["records_unchanged"] > 0
    assert finished["progress"]["records_written"] == 0
    assert finished["catalog_version_id"] is None
    assert await current_pear(env) == 1000
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
        metadata = await datasets.get(conn, dataset["dataset_id"])
        assert metadata["license"] == dataset["license"]
        assert metadata["redistribution_allowed"] == dataset["redistribution_allowed"]
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
                                   "AND stage = 'license_exclusion'", job["job_id"]) == 0


async def test_flagged_import_writes_roll_back_if_terminal_success_fails(env, monkeypatch):
    original = jobs.finish

    async def fail_success(conn, job_id, worker_id, status, **kwargs):
        if status == "succeeded":
            raise RuntimeError("injected terminal failure")
        return await original(conn, job_id, worker_id, status, **kwargs)

    monkeypatch.setattr(jobs, "finish", fail_success)
    _, job = await enqueue_import(env, "excluded-rollback", allowed=False)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["error_code"] == "internal_error"
    assert "license_exclusion" not in finished["progress"]
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
                                   "AND stage = 'license_exclusion'", job["job_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM plant") == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_outbox") == 0
        await jobs.resume(conn, job["job_id"])
    monkeypatch.setattr(jobs, "finish", original)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded" and finished["catalog_version_id"] is not None
    assert finished["progress"]["records_written"] > 0
    assert await current_pear(env) == 1000
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM catalog_job_failure WHERE job_id = $1 "
                                   "AND stage = 'license_exclusion'", job["job_id"]) == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1


async def test_zero_prepared_rows_do_not_create_license_exclusions(env):
    from farmplan_catalog.service import CatalogService

    dataset, job = await enqueue_import(env, "empty-restricted", allowed=False)
    # Empty valid files must not manufacture exclusions from metadata flags.
    for entry in dataset["files"]:
        (env["root"] / entry["path"]).write_text("[]")
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "succeeded", dict(finished)
    assert finished["progress"].get("license_exclusion", {"records": 0, "datasets": 0}) == {"records": 0, "datasets": 0}
    async with env["pool"].acquire() as conn:
        report = (await CatalogService(env["pool"], env["settings"])._job_message(conn, finished)).report
        assert report.datasets_excluded == 0 and report.records_excluded == 0
        assert report.records_prepared == report.records_committed == 0
        assert report.published
        assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 1
