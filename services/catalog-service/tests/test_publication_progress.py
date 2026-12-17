"""Operational progress must be visible without publishing uncommitted domain data."""
import asyncio

import pytest

from farmplan_catalog import convert, db, jobs, silver, versioning
from farmplan_catalog.pipeline import JobContext, PublicationProgress
from test_pipeline_safety import env, enqueue_import  # shared disposable PostgreSQL fixture
import support

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.mark.parametrize("phase", ["promote", "version"])
@pytest.mark.parametrize("outcome", ["commit", "failure", "cancel", "expiry"])
async def test_progress_visible_but_catalog_atomic(env, monkeypatch, phase, outcome):
    _, job = await enqueue_import(env, "progress")
    entered, release = asyncio.Event(), asyncio.Event()
    writer, publisher = silver.write_plants, versioning.publish
    calls = 0

    async def pause():
        entered.set()
        await release.wait()
        if outcome == "failure":
            raise RuntimeError("synthetic promotion failure")
        if outcome == "cancel":
            raise jobs.JobCancelled()

    async def write(*args, **kwargs):
        nonlocal calls
        calls += 1
        if phase == "promote" and calls == 2:
            await pause()
        return await writer(*args, **kwargs)

    async def publish(*args, **kwargs):
        result = await publisher(*args, **kwargs)
        if phase == "version":
            await pause()
        return result

    # Keep the real heartbeat writer, but shorten its cadence for deterministic tests.
    async def heartbeat(self):
        while True:
            await asyncio.sleep(.05)
            await self.report()

    monkeypatch.setattr(PublicationProgress, "heartbeat", heartbeat)
    monkeypatch.setattr(silver, "write_plants", write)
    monkeypatch.setattr(versioning, "publish", publish)
    task = asyncio.create_task(support.run_claimed(env["pool"], env["settings"], job["job_id"]))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        async with env["pool"].acquire() as conn:
            observed = await jobs.get(conn, job["job_id"])
            message = convert.job(observed)
            assert message.stage == f"publish:{phase}"
            assert message.progress.records_written == message.progress.records_unchanged == 0
            assert observed["progress"]["totals"]["normalize"]["records_written"] == 0
            if phase == "promote":
                assert message.progress.records_read == env["settings"].import_batch_size
                assert message.progress.records_total > message.progress.records_read
            listed = await conn.fetchrow(f"SELECT {jobs.READ_COLUMNS} FROM catalog_job WHERE job_id = $1", job["job_id"])
            assert listed["progress"] == observed["progress"]
            for table in ("plant", "plant_version", "catalog_version", "catalog_outbox",
                          "plant_property_observation", "catalog_observation_dataset"):
                assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0
            assert await jobs.claim(conn, "other-worker", 60, 3, job_id=job["job_id"]) is None
            for _ in range(100):
                refreshed = await jobs.get(conn, job["job_id"])
                if refreshed["heartbeat_at"] > observed["heartbeat_at"]:
                    break
                await asyncio.sleep(.01)
            else:
                raise AssertionError("heartbeat not independently visible")
        if outcome == "expiry":
            # The fenced connection owns the only writable job version. Expire it
            # there, simulating a batch taking longer than the authoritative lease.
            async def expired_save(self, conn, stage, progress=None):
                await conn.execute("UPDATE catalog_job SET lease_expires_at = clock_timestamp() - interval '1 second' "
                                   "WHERE job_id = $1", self.job_id)
                await original_save(self, conn, stage, progress)
            original_save = JobContext.save
            monkeypatch.setattr(JobContext, "save", expired_save)
    finally:
        release.set()
    status, finished = await asyncio.wait_for(task, 10)
    assert status == {"commit": "succeeded", "failure": "failed", "cancel": "cancelled", "expiry": "lease_lost"}[outcome]
    async with env["pool"].acquire() as conn:
        committed = await conn.fetchval("SELECT count(*) FROM plant")
        assert bool(committed) == (outcome == "commit")
        if outcome == "commit":
            assert finished["stage"] == "done" and finished["progress"]["records_written"] > 0
        else:
            assert finished["progress"].get("records_written", 0) == 0
            assert await conn.fetchval("SELECT count(*) FROM catalog_version") == 0
            assert await conn.fetchval("SELECT count(*) FROM catalog_outbox") == 0


async def test_resume_and_reclaim_hide_stale_progress_even_with_same_worker_and_attempt(env):
    _, job = await enqueue_import(env, "resume")
    async with env["pool"].acquire() as conn:
        old = await jobs.claim(conn, "same-worker", 60, 3, job_id=job["job_id"])
        ctx = JobContext(env["pool"], env["settings"], old, "same-worker", None)
        async with PublicationProgress(ctx) as reporter:
            await reporter.phase("publish:promote", 100)
            await reporter.batch(30)
        assert await jobs.finish(conn, job["job_id"], "same-worker", "failed")
        resumed = await jobs.resume(conn, job["job_id"])
        assert resumed["stage"] == "queued" and resumed["heartbeat_at"] is None
        assert not resumed["progress"].get("records_read")
        new = await jobs.claim(conn, "same-worker", 60, 3, job_id=job["job_id"])
        assert new["attempt"] == old["attempt"] and new["claim_token"] != old["claim_token"]
        # A late old observer is harmless, even after the attempt number is reused.
        async with PublicationProgress(ctx):
            visible = await jobs.get(conn, job["job_id"])
            assert visible["stage"] == "queued"
            assert not visible["progress"].get("records_read")
        with pytest.raises(jobs.LeaseLost):
            await ctx.save(conn, "publish")
        assert not await jobs.finish(conn, job["job_id"], "same-worker", "succeeded",
                                     attempt=old["attempt"], claim_token=old["claim_token"])
        await jobs.release(conn, job["job_id"], "same-worker", claim_token=old["claim_token"])
        assert (await jobs.get(conn, job["job_id"]))["status"] == "running"


async def test_progress_does_not_require_a_second_worker_pool_slot(env):
    _, job = await enqueue_import(env, "single-slot")
    pool = await db.create_pool(env["settings"], role="worker", min_size=1, max_size=1)
    try:
        status, finished = await asyncio.wait_for(support.run_claimed(pool, env["settings"], job["job_id"]), 10)
        assert status == "succeeded" and finished["progress"]["records_written"] > 0
    finally:
        await pool.close()


async def test_observation_failure_rolls_back_promotion(env, monkeypatch):
    _, job = await enqueue_import(env, "observer-failure")
    original = PublicationProgress.report

    async def fail(self):
        if self.progress.read:
            raise TimeoutError("synthetic observation timeout")
        await original(self)

    monkeypatch.setattr(PublicationProgress, "report", fail)
    status, finished = await support.run_claimed(env["pool"], env["settings"], job["job_id"])
    assert status == "failed" and finished["progress"].get("records_written", 0) == 0
    async with env["pool"].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM plant") == 0
        assert await conn.fetchval("SELECT count(*) FROM catalog_outbox") == 0
