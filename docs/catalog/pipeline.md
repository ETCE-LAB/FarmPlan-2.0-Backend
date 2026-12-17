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

### Bounded partial success reporting

The existing `CATALOG_IMPORT_MAX_FAILURE_RATIO` remains the record-quality gate, including Bronze rejections in its numerator/denominator. Below the configured limit, legitimate records proceed while rejected records and individual omitted values remain in `catalog_job_failure`. This increment changes reporting, not that threshold or eligibility policy. File corruption, database failures, native identity collisions, reviewed-identity conflicts and transaction/lease failures retain their fatal behavior. Automatic license checks are removed entirely; licensing is the operator's responsibility, as described below. No source JSON, source IDs, provenance, license flags or operational jobs are rewritten.

The additive [import report and issue pagination](api.md#partial-success-and-import-reports) expose warnings independently of the final phase counter. A successful dry run reports preparation only; authorized non-dry imports report committed inputs only after atomic success. Publication-time reference-review markers remain transactional and roll back on failure. Reports use existing phase totals and issue rows, including historical completed jobs, rather than inventing a second failure mechanism. This implements the bounded Catalog reporting part of LEG-03; broader legacy CSV/data/consumer parity remains unverified.

### Operator licensing responsibility and terminal failures

Catalog performs no automatic license checks: neither incoming dataset/source exclusion nor shared-provenance/history preflight nor a final publication license gate. A false source or dataset `redistribution_allowed` value does not exclude inputs or block import, reprocess, full reindex or publication. Redistribution flags, license and attribution metadata, provenance and source evidence are preserved unchanged, not rewritten to imply permission. Operators are responsible for establishing and complying with applicable rights before using or publishing data; this policy grants no legal right.

Historical ImportReport fields `recordsExcluded`/`datasetsExcluded` and issues with category/stage `license_exclusion` and reason `redistribution_not_allowed` remain readable for older jobs. New imports do not produce license exclusions. Previously succeeded excluded jobs remain terminal: enqueue a **new import job** to process that dataset; do not automatically resume or rewrite the successful job. No historical repair is performed. `skipPublish` remains a dry run, and identity, authentication/authorization, moderation, transaction, lease and record-quality safety remain unchanged.

A long publication rollback also rolls back its lease renewals, potentially restoring an expired pre-publication lease. Handled failure/cancellation can still persist a terminal error through one atomic conditional job update requiring running status, the exact worker, attempt and opaque claim token. This narrowly scoped path grants no domain-write, renewal, release or successful-publication authority. Concurrent takeover and terminal failure serialize on the job row: a newer claim wins against every stale error update; a terminal failure recorded first is no longer claimable. Actual lease-loss exceptions still stop without writing state.

## Externally visible publication progress

Migration `004_publication_progress.sql` adds a fresh opaque `claim_token` for every claim/resume and the Catalog-owned `catalog_job_progress` observation table. During publication, a dedicated connection writes observations after completed batches and refreshes the heartbeat at most every five seconds, including while a database statement is running. Connection setup and each observation statement have a five-second timeout. The extra connection avoids a worker-pool/job-row lock deadlock, including with a size-one worker pool. Observation errors fail closed at the next batch/phase/final check; they do not authorize a catalog commit or extend a lease.

Admin status/list endpoints and CLI status/list use the same snapshot-scoped overlay, only for a running job with the matching claim token. Terminal jobs always use authoritative committed job state; a new claim cannot display an older attempt's observations even when resume resets the attempt number or reuses a worker name. Resume immediately clears the old stage, top-level counters and heartbeat, retaining preparation checkpoints and per-stage totals. No protobuf/REST fields or permissions change.

| Stage | Existing counters mean |
| --- | --- |
| `publish:waiting` | Waiting for the Catalog mutation lock; no promotion work counted |
| `publish:prepare` | Quarantine/identity checks and preparation; total unknown |
| `publish:promote` | `recordsRead` = staged inputs processed by completed Silver batches; `recordsTotal` = staged inputs |
| `publish:resolve` | `recordsRead` = heads processed by completed resolver batches; `recordsTotal` = heads requiring resolution at phase start |
| `publish:version` | Gold build/validation/retention; total unknown, not a row-level percentage |
| `done` | Committed import counters, including `recordsWritten` and `recordsUnchanged` |

Counters/rate reset per phase. During all publication phases, written/unchanged remain zero, including nested operational totals: processed work is **not committed catalog data**. The heartbeat indicates a live reporting worker, not proof that SQL is advancing, lease validity, or a percentage of the overall import. A crash leaves a last-observed timestamp until reclaim; clients must treat old timestamps as stale. Rollback may leave diagnostic observations but never Silver, Gold, dataset-imported state, outbox events or successful job state. After a handled failure, the job retains the last observed phase/counters, not committed writes.

The observation table intentionally has no job foreign key: inserting a heartbeat must not request a key-share lock against the publication's `FOR UPDATE` fence. It contains only job/token identifiers and bounded progress metadata, not source payloads. Its rows have no checkpoint, cancellation or lease authority; claim, cancel, expiry and terminal commit still use the locked job row. Old observations are ignored, not automatically deleted; retention/cleanup remains operational follow-up.

## File validation and adapters

Files must be relative to `CATALOG_DATASET_ROOT`; traversal and symlink escapes are rejected. With `CATALOG_UPLOAD_ROOT` configured, paths below `uploads/` resolve inside the upload area under the same rules; `UploadDatasetFile` only stages bytes there and never validates or imports them ([ADR 0012](../decisions/0012-catalog-dataset-uploads.md)). Optional expected SHA-256 and byte size supplied through REST/gRPC are retained, including an explicit zero size. Missing expectations are established by the first validation. Every resumed attempt and pre-promotion validation rehashes the files. A changed file requires a new dataset version, not reuse of an old checkpoint.

Format checks use the registered streaming adapter. Trefle still requires a JSON-array root and pairs summary/detail records by `_list_id`; Treeline uses a UTF-8 CSV file with role `records`. See [Trefle](trefle-dataset.md) and [Treeline](treeline-dataset.md). Parsing and hashing occur outside DB transactions.

The job writes normalized plant documents to `catalog_import_stage`, with observation originals and source record references. Failed, cancelled and dry-run staging is not consulted by reindex or public reads. Its retention policy remains open.

## Atomic promotion and publication

The final phase runs in one transaction:

1. Acquire Catalog advisory lock `0x43415441`, then validate and lock the current job claim.
2. Quarantine conflicting Trefle upstream references as described below, then reject any remaining ambiguous stable identities. Apply staged Silver batches and resolve all flagged heads under the same lock, without an incoming or shared-provenance license gate.
3. Keep stable plant UUIDs across source renames; reject collisions instead of silently merging. Approved identity corrections take precedence: conflicting imports fail with `reviewed_identity_conflict` and require explicit source/review reconciliation.
4. Preserve source/dataset redistribution flags, license and attribution metadata and recorded observation-dataset evidence unchanged. These are metadata, not an automatic publication gate; operators remain responsible for rights.
5. Close changed/removed SCD2 rows; precompute and analyze `catalog_publish_todo`; insert new frozen profiles and validate counts/identities.
6. If domain content did not change, create no version. Extra identical-dataset evidence may still commit without changing observation revisions or Gold.
7. Otherwise mark the version published and write `catalog.version.published` to the outbox transactionally. Associate the result with the job, apply retention and commit the terminal success record with committed counters.

Any failure rolls back the complete phase, including previous promotion batches. Outbox rows are persisted, not yet dispatched. File I/O is never part of this transaction. Other Silver/source/evidence writers follow the same lock order, reinforced by migration-installed statement triggers. Reads remain concurrent through repeatable-read snapshots.

Publication holds the fenced job row until completion. Cancellation accepted **before** the fence prevents publication. A cancellation request arriving after publication has taken that fence waits and then observes the completed job; it is not falsely acknowledged as accepted. A lease that expires before a final fence causes rollback, not a stale commit.

This correctness-first boundary serializes mutation transactions and can make large promotions long. Existing pre-change performance measurements do not establish its throughput. Benchmark representative imports on native hardware and tune operational limits without weakening fencing.

## Ambiguous Trefle upstream references

Before the unchanged identity collision guard runs, publication groups the **entire job stage** by upstream `(id_type, external_id)`. Only Trefle imports/reprocessing and the allowlisted types `gbif`, `ipni`, `powo`, `wfo` qualify. If a pair claims more than one canonical scientific name, every staged occurrence is retained with `id_type = quarantined:<original type>`. IDs, URLs, citations, licences and timestamps are unchanged. Multiple IDs of one type on a single species are not by themselves a collision. Native `trefle_species`/`trefle_plant` conflicts still fail; the stable-ID allowlist and Silver collision/review guards are not disabled.

This explicit namespace uses the existing reference storage and string contract; no migration is required. Quarantined references remain evidence in Silver and frozen Gold profiles, but are **not identity keys** for matching, renaming or reviewed-identity preflight. Exact-ID lookup uses `quarantined:gbif` (for example), not `gbif`, to retrieve this evidence. Consumers must not interpret that namespace as an accepted identity assertion. The original source documents and checksums remain untouched in Bronze.

Each affected record receives a `catalog_job_failure` review marker with stage `reference_review` and reason `ambiguous_upstream_reference`; these are nonfatal review issues, not dropped plants or failed-record counts. Inspect the record's staged references and Bronze payload for complete evidence. Markers, staging changes, Silver/Gold and job success commit atomically; failed publication rolls them back. Dry runs stop before this publication-time check and do not certify collision freedom.

Quarantine is sticky per source/pair: subsequent datasets inherit already persisted `quarantined:<type>` evidence even when only one claimant appears. No automatic release or review-resolution API is introduced. If a newly ambiguous pair already exists as an ordinary Silver reference for that source, publication fails with `identity_collision` and requires explicit reconciliation; historical identities are not silently rewritten. Native identities, canonical-name matches and approved-correction protections still apply. The implementation uses database-side grouping and transformation plus the existing bounded Silver batches, not a Python materialization of the dataset. Large-export transaction timings remain unmeasured.

The reported December export audit found 45 conflicting pairs (32 GBIF, 11 IPNI, 2 POWO), including Hesperis matronalis and Lunaria annua sharing GBIF `3042291`. These are supplied audit findings, not a new export audit or evidence of a successful production import. Synthetic regression tests cover the handling; the failed operational job and original files were not changed or resumed by this increment. Deployment, authorized reconciliation/resume and licence verification remain separate operator work. This Catalog-owned correction does not establish legacy LEG-03/04/15 parity.

## Resolution and history

Canonical observations sort by source priority, quality, recorded timestamp, then observation ID. Resolution is deterministic for fixed observations; import time influences the latter tie-breakers, so independence from arbitrary import order is not guaranteed. Profile hashing uses a total ordering for names, references and distributions, including provenance ties.

Only active observations enter shared published heads. An unversioned personal view may additionally use the authenticated caller's private/pending values. Those overlays are never written into Gold. Public history excludes rejected/retracted and unapproved user observations; owner/admin and authorized moderator access is explicit.

Changed observations supersede earlier revisions. A property that disappears becomes unknown; if it reappears its revision remains monotonic. `catalog_observation_dataset` records additional datasets supplying an unchanged value without rewriting the original observation's dataset, job, timestamp or revision. Plants entirely absent from a newer dataset are not automatically deleted; real asset reconciliation remains required.

## Retention and upgrade

`CATALOG_VERSION_RETENTION_COUNT` published versions are kept. Older versions become retired; unreachable Gold rows are purged. Requests for retired versions return 404. In-flight profile streams are not yet protected against retiring their pinned version; clients must restart on a retained version if necessary.

Apply all repeatable migrations through `004_publication_progress.sql` before updated services/workers; readiness requires schema marker `4`. Stop old workers during the transition. Old unfinished or skip-publish in-place imports require explicit reconciliation; publication fails closed when unsafe legacy checkpoints are detected. No automatic deletion or historical rollback is performed.

Search reindex rebuilds only derived search columns from frozen published profiles; full reindex publishes reviewed Silver changes. `--rebuild-indexes` performs concurrent index maintenance after fenced search batches.
