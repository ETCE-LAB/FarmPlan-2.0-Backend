# Import pipeline, versioning, and reindex

[Catalog overview](README.md) · [Database](database.md) · [Operations](operations.md) · [ADR 0008](../decisions/0008-catalog-publication-safety.md)

Imports never execute in an API request. HTTP/gRPC or the CLI enqueue `catalog_job`; a Catalog-owned worker claims it. Normalized input is isolated by job until promotion succeeds.

## Jobs and checkpoints

| Kind | Work |
| --- | --- |
| `import` | Validate/hash files → stream Bronze roles → validate again → normalize to staging → validate again → atomic promotion/publication |
| `reprocess` | Rebuild staging from existing Bronze, without filesystem reads → atomic promotion/publication |
| `reindex`, `mode=full` | Under the publication lock, resolve current Silver and publish if anything changed |
| `reindex`, `mode=search` | Rebuild derived Gold search columns in fenced batches; no new domain version |

- Claims use `FOR UPDATE SKIP LOCKED`, a bounded lease and claim-attempt checks. Exhausted jobs fail instead of retrying indefinitely. Stale finish calls cannot overwrite terminal states.
- Partial unique indexes reject duplicate active jobs per dataset and overlapping active reindexes. Different datasets may prepare concurrently; shared mutation transactions serialize.
- Bronze/staging batches commit together with progress/checkpoint. Failed transactions restore in-memory counters as well as persisted state. Resume validates the original file hashes before using positional cursors.
- Bronze preserves per-role record counts. Duplicate IDs at other positions are reported, not silently dropped. A resumed same-position record must match its stored content hash.
- Record-quality checks include Bronze rejections as well as normalization failures; invalid individual property values remain reported issues, not invented defaults.
- `skipPublish` is now a **dry run**: it retains Bronze and job-local staging, but performs no shared Silver mutation. To promote after authorization, enqueue a new import/reprocess job without that option. A successful dry run is not resumed as though it had failed.
- Graceful shutdown releases the claim after a committed preparation batch. A process crash during promotion leaves no partial Silver/Gold effects.

## File validation and adapters

Files must be relative to `CATALOG_DATASET_ROOT`; traversal and symlink escapes are rejected. With `CATALOG_UPLOAD_ROOT` configured, paths below `uploads/` resolve inside the upload area under the same rules; `UploadDatasetFile` only stages bytes there and never validates or imports them ([ADR 0012](../decisions/0012-catalog-dataset-uploads.md)). Optional expected SHA-256 and byte size supplied through REST/gRPC are retained, including an explicit zero size. Missing expectations are established by the first validation. Every resumed attempt and pre-promotion validation rehashes the files. A changed file requires a new dataset version, not reuse of an old checkpoint.

Format checks use the registered streaming adapter. Trefle still requires a JSON-array root and pairs summary/detail records by `_list_id`; Treeline uses a UTF-8 CSV file with role `records`. See [Trefle](trefle-dataset.md) and [Treeline](treeline-dataset.md). Parsing and hashing occur outside DB transactions.

The job writes normalized plant documents to `catalog_import_stage`, with observation originals and source record references. Failed, cancelled and dry-run staging is not consulted by reindex or public reads. Its retention policy remains open.

## Atomic promotion and publication

The final phase runs in one transaction:

1. Acquire Catalog advisory lock `0x43415441`, then validate and lock the current job claim.
2. Reject ambiguous stable identities. Apply staged Silver batches and resolve all flagged heads under the same lock.
3. Keep stable plant UUIDs across source renames; reject collisions instead of silently merging. Approved identity corrections take precedence: conflicting imports fail with `reviewed_identity_conflict` and require explicit source/review reconciliation.
4. Check redistribution permission for participating sources and datasets, including recorded observation-dataset evidence. Unverified Trefle data cannot be publicly published.
5. Close changed/removed SCD2 rows; precompute and analyze `catalog_publish_todo`; insert new frozen profiles and validate counts/identities.
6. If domain content did not change, create no version. Extra identical-dataset evidence may still commit without changing observation revisions or Gold.
7. Otherwise mark the version published and write `catalog.version.published` to the outbox transactionally. Associate the result with the job, apply retention and commit the terminal success record with committed counters.

Any failure rolls back the complete phase, including previous promotion batches. Outbox rows are persisted, not yet dispatched. File I/O is never part of this transaction. Other Silver/source/evidence writers follow the same lock order, reinforced by migration-installed statement triggers. Reads remain concurrent through repeatable-read snapshots.

Publication holds the fenced job row until completion. Cancellation accepted **before** the fence prevents publication. A cancellation request arriving after publication has taken that fence waits and then observes the completed job; it is not falsely acknowledged as accepted. A lease that expires before a final fence causes rollback, not a stale commit.

This correctness-first boundary serializes mutation transactions and can make large promotions long. Existing pre-change performance measurements do not establish its throughput. Benchmark representative imports on native hardware and tune operational limits without weakening fencing.

## Resolution and history

Canonical observations sort by source priority, quality, recorded timestamp, then observation ID. Resolution is deterministic for fixed observations; import time influences the latter tie-breakers, so independence from arbitrary import order is not guaranteed. Profile hashing uses a total ordering for names, references and distributions, including provenance ties.

Only active observations enter shared published heads. An unversioned personal view may additionally use the authenticated caller's private/pending values. Those overlays are never written into Gold. Public history excludes rejected/retracted and unapproved user observations; owner/admin and authorized moderator access is explicit.

Changed observations supersede earlier revisions. A property that disappears becomes unknown; if it reappears its revision remains monotonic. `catalog_observation_dataset` records additional datasets supplying an unchanged value without rewriting the original observation's dataset, job, timestamp or revision. Plants entirely absent from a newer dataset are not automatically deleted; real asset reconciliation remains required.

## Retention and upgrade

`CATALOG_VERSION_RETENTION_COUNT` published versions are kept. Older versions become retired; unreachable Gold rows are purged. Requests for retired versions return 404. In-flight profile streams are not yet protected against retiring their pinned version; clients must restart on a retained version if necessary.

Apply repeatable migration `003_import_safety.sql` before updated services/workers; readiness requires schema marker `3`. Stop old workers during the transition. Old unfinished or skip-publish in-place imports require explicit reconciliation; publication fails closed when unsafe legacy checkpoints are detected. No automatic deletion or historical rollback is performed.

Search reindex rebuilds only derived search columns from frozen published profiles; full reindex publishes reviewed Silver changes. `--rebuild-indexes` performs concurrent index maintenance after fenced search batches.
