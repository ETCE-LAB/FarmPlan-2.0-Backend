"""Catalog admin processes (Twelve-Factor XII): imports, reindexing, status, retention.

Examples (inside the catalog image, with CATALOG_DATABASE_URL and CATALOG_DATASET_ROOT):

    python -m farmplan_catalog.cli register-dataset --source trefle --adapter trefle \
        --name "Trefle export" --version-label 2026-12-10 \
        --file summary=trefle/plants.json --file detail=trefle/plant_details.json
    python -m farmplan_catalog.cli import --dataset trefle:2026-12-10
    python -m farmplan_catalog.cli status <job-id>
    python -m farmplan_catalog.cli reindex --mode search
    python -m farmplan_catalog.cli worker

`import`, `reprocess`, `resume` and `reindex` enqueue a job and, unless `--detach` is
given, execute it in this process. Concurrent duplicates are rejected by the database.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid

from . import datasets, db, jobs, versioning
from .config import Settings
from .errors import CatalogError
from .observability import configure_logging
from .pipeline import run_job
from .worker import run_worker, worker_identity


def _print(value) -> None:
    print(json.dumps(value, default=str, indent=2, sort_keys=True))


def _job(row) -> dict:
    return {k: row[k] for k in ("job_id", "kind", "dataset_id", "status", "stage", "progress", "cancel_requested",
                                "attempt", "error_code", "error_message", "catalog_version_id", "created_at",
                                "started_at", "finished_at")}


async def _run_now(settings, job_row) -> int:
    pool = await db.create_pool(settings, role="worker", min_size=1, max_size=4)
    try:
        worker_id = worker_identity()
        async with pool.acquire() as conn:
            claimed = await jobs.claim(conn, worker_id, settings.job_lease_seconds, settings.job_max_attempts,
                                       job_id=job_row["job_id"])
        if claimed is None:
            print("job is already being processed by another worker", file=sys.stderr)
            return 3
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        import signal
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        status = await run_job(pool, settings, claimed, worker_id, stop)
        async with pool.acquire() as conn:
            _print(_job(await jobs.get(conn, job_row["job_id"])))
        return 0 if status == "succeeded" else 1
    finally:
        await pool.close()


async def command(args, settings) -> int:
    if args.command == "worker":
        await run_worker(settings, once=args.once)
        return 0
    conn = await db.connect(settings)
    try:
        if args.command == "check":
            version = await conn.fetchval("SELECT value FROM catalog_schema_info WHERE key = 'schema_version'")
            _print({"database": "ok", "schema_version": version})
            return 0
        if args.command == "register-dataset":
            files = []
            for spec in args.file:
                role, _, path = spec.partition("=")
                files.append({"role": role, "path": path})
            try:
                row = await datasets.register(conn, source=args.source, adapter=args.adapter, name=args.name,
                    version_label=args.version_label, files=files, license=args.license, license_url=args.license_url,
                    attribution=args.attribution, redistribution_allowed=args.redistribution_allowed)
            except CatalogError as error:
                if error.reason != "dataset_exists":
                    raise
                row = await datasets.find(conn, f"{args.source}:{args.version_label}")
            _print(dict(row))
            return 0
        if args.command == "datasets":
            _print([dict(r) for r in await conn.fetch(
                f"SELECT {datasets.DATASET_COLUMNS} FROM dataset d JOIN data_source s ON s.source_id = d.source_id "
                "ORDER BY d.registered_at DESC")])
            return 0
        if args.command in ("import", "reprocess"):
            dataset = await datasets.find(conn, args.dataset)
            row = await jobs.enqueue(conn, "reprocess" if args.command == "reprocess" else "import",
                                     dataset["dataset_id"], {"skip_publish": args.skip_publish})
            _print(_job(row))
            return 0 if args.detach else await _run_now(settings, row)
        if args.command == "reindex":
            row = await jobs.enqueue(conn, "reindex", None, {"mode": args.mode, "skip_publish": args.skip_publish,
                                                             "rebuild_indexes": args.rebuild_indexes})
            _print(_job(row))
            return 0 if args.detach else await _run_now(settings, row)
        if args.command == "resume":
            row = await jobs.resume(conn, uuid.UUID(args.job_id))
            _print(_job(row))
            return 0 if args.detach else await _run_now(settings, row)
        if args.command == "status":
            _print(_job(await jobs.get(conn, uuid.UUID(args.job_id))))
            return 0
        if args.command == "jobs":
            rows = await conn.fetch(f"SELECT {jobs.READ_COLUMNS} FROM catalog_job ORDER BY created_at DESC LIMIT $1", args.limit)
            _print([_job(r) for r in rows])
            return 0
        if args.command == "failures":
            rows = await conn.fetch("SELECT stage, external_id, reason_code, message, created_at FROM catalog_job_failure "
                                    "WHERE job_id = $1 ORDER BY failure_id LIMIT $2", uuid.UUID(args.job_id), args.limit)
            _print([dict(r) for r in rows])
            return 0
        if args.command == "cancel":
            _print(_job(await jobs.request_cancel(conn, uuid.UUID(args.job_id))))
            return 0
        if args.command == "versions":
            rows = await conn.fetch(f"SELECT {versioning.VERSION_COLUMNS} FROM catalog_version ORDER BY seq DESC LIMIT $1",
                                    args.limit)
            _print([dict(r) for r in rows])
            return 0
        if args.command == "retention":
            async with conn.transaction():
                retired = await versioning.apply_retention(conn, args.keep)
            _print({"retired_versions": retired})
            return 0
    finally:
        await conn.close()
    return 2


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="farmplan_catalog.cli", description=__doc__.split("\n")[0])
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Check database connectivity and schema version")
    register = sub.add_parser("register-dataset", help="Register a dataset version (idempotent)")
    register.add_argument("--source", required=True)
    register.add_argument("--adapter", required=True)
    register.add_argument("--name", required=True)
    register.add_argument("--version-label", required=True)
    register.add_argument("--file", action="append", required=True, metavar="ROLE=RELATIVE_PATH")
    register.add_argument("--license")
    register.add_argument("--license-url")
    register.add_argument("--attribution")
    register.add_argument("--redistribution-allowed", action="store_true")
    sub.add_parser("datasets", help="List datasets")
    for name in ("import", "reprocess"):
        run = sub.add_parser(name, help=f"{name.capitalize()} a dataset (enqueue and run)")
        run.add_argument("--dataset", required=True, help="dataset UUID or <source>:<version_label>")
        run.add_argument("--skip-publish", action="store_true")
        run.add_argument("--detach", action="store_true", help="only enqueue; a worker executes it")
    reindex = sub.add_parser("reindex", help="Rebuild search representations or republish")
    reindex.add_argument("--mode", choices=("search", "full"), default="search")
    reindex.add_argument("--skip-publish", action="store_true")
    reindex.add_argument("--rebuild-indexes", action="store_true")
    reindex.add_argument("--detach", action="store_true")
    resume = sub.add_parser("resume", help="Resume a failed or cancelled job from its checkpoint")
    resume.add_argument("job_id")
    resume.add_argument("--detach", action="store_true")
    for name in ("status", "cancel"):
        item = sub.add_parser(name)
        item.add_argument("job_id")
    failures = sub.add_parser("failures", help="Show failed records of a job")
    failures.add_argument("job_id")
    failures.add_argument("--limit", type=int, default=50)
    listing = sub.add_parser("jobs")
    listing.add_argument("--limit", type=int, default=20)
    versions = sub.add_parser("versions")
    versions.add_argument("--limit", type=int, default=20)
    retention = sub.add_parser("retention", help="Retire old versions beyond --keep")
    retention.add_argument("--keep", type=int, required=True)
    worker = sub.add_parser("worker", help="Run the job worker")
    worker.add_argument("--once", action="store_true", help="exit when the queue is empty")
    return root


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    settings = Settings.from_env(require_secrets=False)
    configure_logging(settings.log_level)
    try:
        return asyncio.run(command(args, settings))
    except CatalogError as error:
        logging.getLogger("farmplan_catalog.cli").error("command_failed",
            extra={"fields": {"reason": error.reason, "detail": error.message}})
        return 1


if __name__ == "__main__":
    sys.exit(main())
