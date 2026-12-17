# Catalog operations

[Catalog overview](README.md) · [Pipeline](pipeline.md) · [Development](../development.md)

## Configuration

All settings are environment variables validated by `farmplan_catalog/config.py` at startup; invalid values stop the process. Production (`APP_ENV=production`) rejects the development secrets and the development database password.

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `development` | `development`, `test`, or `production` |
| `CATALOG_DATABASE_URL` | required | Catalog database DSN (dedicated role) |
| `INTERNAL_AUTH_SECRET` | required, ≥ 32 bytes | Shared HMAC key for caller contexts (same value in the Gateway) |
| `CATALOG_PAGE_TOKEN_SECRET` | required, ≥ 32 bytes | HMAC key for pagination tokens |
| `CATALOG_GRPC_PORT` / `CATALOG_METRICS_PORT` | 50051 / 9102 | gRPC and Prometheus ports (`0` disables metrics) |
| `CATALOG_WORKER_METRICS_PORT` | 9103 | Worker metrics port |
| `CATALOG_DB_POOL_MIN` / `CATALOG_DB_POOL_MAX` | 1 / 10 | asyncpg pool size |
| `CATALOG_STATEMENT_TIMEOUT_MS` | 10000 | Per-statement timeout for API queries (jobs use their own limits) |
| `CATALOG_DEFAULT_PAGE_SIZE` / `CATALOG_MAX_PAGE_SIZE` | 50 / 200 | Paging |
| `CATALOG_MAX_BATCH_IDS` | 500 | Batch-get limit |
| `CATALOG_PLANNING_BATCH_SIZE` / `CATALOG_MAX_PLANNING_BATCH_SIZE` | 1000 / 5000 | Profile stream batches |
| `CATALOG_PAGE_TOKEN_TTL_SECONDS` | 86400 | Token lifetime |
| `CATALOG_MAX_RECEIVE_MESSAGE_BYTES` / `CATALOG_MAX_SEND_MESSAGE_BYTES` | 4 MiB / 32 MiB | gRPC message limits |
| `CATALOG_MAX_CONCURRENT_RPCS` | 200 | Server back-pressure |
| `CATALOG_DEFAULT_DEADLINE_SECONDS` | 30 | Server-side deadline when the client sets none |
| `CATALOG_SHUTDOWN_GRACE_SECONDS` | 15 | Graceful stop window |
| `CATALOG_READINESS_INTERVAL_SECONDS` | 5 | Readiness probe interval (database reachable, schema installed; also refreshes version gauges) |
| `CATALOG_DATASET_ROOT` | `/datasets` | Read-only dataset mount; registered paths are relative to it |
| `CATALOG_UPLOAD_ROOT` | unset (uploads disabled) | Writable upload area; registered paths below `uploads/` resolve here. Compose: `/uploads` on volume `catalog_uploads` |
| `CATALOG_UPLOAD_MAX_BYTES` | 2 GiB | Largest accepted upload |
| `CATALOG_UPLOAD_TIMEOUT_SECONDS` | 3600 | Server-side upload deadline (the Gateway uses the same variable for its client deadline) |
| `CATALOG_UPLOAD_MAX_CONCURRENT` | 2 | Concurrent uploads per process; more return 429 `upload_busy` |
| `CATALOG_IMPORT_BATCH_SIZE` | 500 | Records per preparation checkpoint and final promotion sub-batch; final promotion is one transaction |
| `CATALOG_IMPORT_MAX_FAILURE_RATIO` | 0.05 | Fail the import above this share of failed records |
| `CATALOG_JOB_LEASE_SECONDS` / `CATALOG_JOB_MAX_ATTEMPTS` | 300 / 3 | Job lease and retry bound |
| `CATALOG_WORKER_POLL_SECONDS` | 5 | Worker idle poll interval |
| `CATALOG_VERSION_RETENTION_COUNT` | 10 | Published versions kept |
| `LOG_LEVEL` | `INFO` | Log level |

Compose-level variables in `.env.example`: `CATALOG_DB_NAME`, `CATALOG_DB_USER`, `CATALOG_DB_PASSWORD`, `CATALOG_DATASET_DIR` (host directory mounted at `/datasets`, default `data/catalog/`), `CATALOG_METRICS_BIND_ADDRESS`, `CATALOG_METRICS_PORT`, `CATALOG_LOG_LEVEL`. The Gateway uses `CATALOG_SERVICE_ADDRESS` (default `catalog-service:50051`) and the same `INTERNAL_AUTH_SECRET`.

## Compose services

| Service | Kind | Role |
| --- | --- | --- |
| `catalog-db-init` | one-off | `scripts/init_catalog_db.sh`: creates the role and database, revokes `PUBLIC`, enables `pg_trgm` (idempotent) |
| `catalog-migrations` | one-off | Applies `services/catalog-service/migrations/*.sql` as the catalog role |
| `catalog-service` | long-running | gRPC server; readiness requires schema marker `4` and a reachable database; mounts `catalog_uploads` read-write |
| `catalog-worker` | long-running | Executes queued jobs; mounts datasets and `catalog_uploads` read-only |
| `catalog-admin` | on demand (profile `catalog-admin`) | CLI; mounts datasets and `catalog_uploads` read-only |

The image `farmplan/catalog-service:dev` (`infra/docker/catalog-service.Dockerfile`) runs as `nobody` and contains no data.

## Importing a dataset

1. Put the files into the dataset directory (never into the repository or an image):

   ```sh
   mkdir -p data/catalog/trefle-2026-12
   mv plants.json plant_details.json data/catalog/trefle-2026-12/
   ```

2. Start the stack and register the dataset version (idempotent):

   ```sh
   docker compose -f infra/compose.yaml up -d --build
   docker compose -f infra/compose.yaml run --rm catalog-admin register-dataset \
     --source trefle --adapter trefle --name "Trefle export" --version-label 2026-12 \
     --file summary=trefle-2026-12/plants.json --file detail=trefle-2026-12/plant_details.json \
     --attribution "Trefle (trefle.io) and upstream sources"
   ```

3. The real Trefle licence is unverified. Run an isolated validation/staging dry run, then inspect it:

   ```sh
   docker compose -f infra/compose.yaml run --rm catalog-admin import --dataset trefle:2026-12 --skip-publish --detach
   docker compose -f infra/compose.yaml run --rm catalog-admin status <job_id>
   docker compose -f infra/compose.yaml run --rm catalog-admin failures <job_id>
   docker compose -f infra/compose.yaml run --rm catalog-admin versions
   ```

   Without `--detach`, the admin container runs the job itself. That is useful for a one-off run, but the job stops if the container is killed; it can then be resumed with `resume <job_id>`.

A dry run does not publish or mutate shared Silver. Catalog performs no automatic license checks: incoming dataset/source exclusion and shared-provenance/history/final publication license gates are removed entirely. False `redistribution_allowed` flags do not prevent import/reprocess, full reindex or publication. Redistribution flags, license and attribution metadata and provenance are preserved unchanged. The operator must establish and comply with applicable rights before using or publishing data; no legal right is granted. Identity, authentication/authorization, moderation, transaction/lease fencing and record-quality safety remain unchanged.

Historical `recordsExcluded`/`datasetsExcluded` reports and `license_exclusion` issues remain readable and unchanged for older jobs; new imports produce no license exclusions. A previously succeeded excluded job remains terminal: enqueue a **new import job** for that dataset, without `skipPublish` if publication is intended. Do not automatically resume successful jobs or rewrite their reports. A succeeded dry run likewise requires a new job for publication.

Alternatively, an admin can use REST: `POST /api/v1/catalog/datasets`, then `POST /api/v1/catalog/datasets/{id}/imports` with `{"skipPublish":true}`, then poll `GET /api/v1/catalog/imports/{id}`. File inputs accept optional `sha256` and `sizeBytes` expectations, including explicit size zero; supplied expectations are preserved through gRPC and checked on every attempt. Treeline CSV uses `adapter=treeline` and role `records`; see [its fixture contract](treeline-dataset.md).

### Importing through the GUI or REST upload

Administrators can upload files instead of placing them on the host ([ADR 0012](../decisions/0012-catalog-dataset-uploads.md)):

1. `GET /api/v1/catalog/data-sources` lists the sources and the adapter roles (Trefle: `summary` = `plants.json`, `detail` = `plant_details.json`).
2. `PUT /api/v1/catalog/uploads?adapter=trefle&role=summary&fileName=plants.json` with the file as the raw body (`curl -T plants.json …`), once per role. Each response contains `path`, `sha256` and `sizeBytes`.
3. `POST /api/v1/catalog/datasets` with those three values per file.
4. *Validate*: `POST /api/v1/catalog/datasets/{id}/imports` with `{"skipPublish": true}`; poll `GET /api/v1/catalog/imports/{jobId}`.
5. *Import*: after a successful dry run and verified redistribution permission, `POST …/imports` with `{"reprocess": true}`.

Uploads are not deleted automatically. Remove unused `uploads/<id>` directories from the `catalog_uploads` volume manually until a retention policy exists. A reverse proxy in front of the Gateway must accept bodies up to `CATALOG_UPLOAD_MAX_BYTES`.

## Upgrading an existing Catalog

The automatic license-check removal requires rebuilding **Catalog service and Catalog worker**. It adds **no migration or dependency**; existing migration prerequisites below still apply. No migration, dependency installation or rollout was performed by this documentation update, and no historical repair or permission-flag changes are included. Dry-run `skipPublish` behavior is unchanged.

Back up the Catalog database and coordinate stopping old Catalog workers before applying the migration set through `004_publication_progress.sql`. Do not interrupt an active import merely to enable progress reporting; schedule rollout separately. Apply migrations before updated services, not by deleting PostgreSQL volumes. The migrations are additive/repeatable and set schema marker `4`; an older schema cannot report ready. Publication reporting uses one extra bounded database connection per publishing worker and does not change lease or cancellation authority. See [progress semantics and retention limitations](pipeline.md#externally-visible-publication-progress). Rebuild both Gateway and Catalog because the protobuf contract has compatible new RPCs and optional file-size presence.

Old failed/cancelled or skip-publish in-place imports may have contaminated Silver before this change. The new publication guard blocks unsafe legacy checkpoints with `legacy_import_reconciliation_required`. Inspect and reconcile approved source data and heads explicitly; no automatic deletion/reset is provided. Approved identity conflicts report `reviewed_identity_conflict` and require source/review reconciliation, not a bypass.

The final promotion serializes Catalog mutation transactions and holds its job fence until commit. Cancellation before that fence is honored; later cancellation sees the completed job rather than returning a false acceptance. Benchmark/tune large promotions on native hardware. Failed/dry-run staging and Bronze retention remain operational work.

### Controlled cancellation of a fenced publication

A cancellation request may wait behind the publication job-row fence. If immediate interruption is explicitly authorized, stop the worker with a bounded grace period (Compose may terminate it after the timeout), allowing PostgreSQL to roll back the open transaction. Keep all normal workers stopped, use the supported cancel command, then, if the job is still running with an expired lease, use a bounded one-shot recovery worker to honor cancellation. Inspect the terminal job status before restarting any workers. Do not delete volumes, modify license flags, or directly override job rows. A one-shot worker claims the oldest runnable job, so inspect other pending work before using it on a shared queue.

### CLI reference

`python -m farmplan_catalog.cli <command>` (the `catalog-admin` entrypoint):

| Command | Purpose |
| --- | --- |
| `check` | Database connectivity and schema version |
| `register-dataset …` | Register a dataset version (idempotent) |
| `datasets` | List datasets |
| `import --dataset ID\|source:label [--skip-publish] [--detach]` | Import |
| `reprocess --dataset …` | Rebuild Silver/Gold from stored Bronze records |
| `reindex --mode search\|full [--rebuild-indexes] [--skip-publish] [--detach]` | Reindex or republish |
| `resume JOB [--detach]` | Resume a failed or cancelled job from its checkpoint |
| `status JOB`, `cancel JOB`, `failures JOB` | Job inspection and control |
| `jobs`, `versions` | Listings |
| `retention --keep N` | Retire old versions |
| `worker [--once]` | Run the worker loop in the foreground |

## Anonymous rate limits

The Gateway applies local token buckets after Identity verification and Catalog module checks:

| Gateway environment variable | Default |
| --- | --- |
| `CATALOG_ANONYMOUS_PER_IP_PER_MINUTE` | 120 |
| `CATALOG_ANONYMOUS_PER_IP_BURST` | 120 |
| `CATALOG_ANONYMOUS_GLOBAL_PER_MINUTE` | 600 |
| `CATALOG_ANONYMOUS_GLOBAL_BURST` | 600 |
| `CATALOG_ANONYMOUS_MAX_CLIENTS` | 10000 |
| `CATALOG_ANONYMOUS_CLIENT_TTL_SECONDS` | 300 |

Compose forwards these settings; invalid/nonpositive/nonfinite values fail startup. Both peer and global buckets must admit a request. State is bounded, expiration cannot reset a depleted bucket early, and a saturated store rejects new peers instead of granting fresh bursts. Rejections are HTTP 429 in the standard envelope with `Retry-After`, before any Catalog gRPC call.

These are **per-process**, not distributed limits. Restarts reset them. Verified registered users and guest sessions are exempt; Identity verification itself is not covered. No IP addresses enter logs/errors/metric labels. Peers are ephemeral in-memory keys only.

Only `request.client.host` is used. The Gateway image disables Uvicorn proxy-header rewriting; do not override it with untrusted forwarded-header processing. A reverse proxy shares one peer quota. Trusted-proxy/client quotas, external scheme handling behind TLS termination and cross-replica enforcement require explicit edge deployment configuration, not blindly trusting `Forwarded`/`X-Forwarded-For`.

## Observability

- **Health:** standard gRPC health. Service `""` reports process liveness; `farmplan.catalog.v1.CatalogService` checks live database/schema readiness. The additive `farmplan.health.v1.DiagnosticsService.Check` supplies uptime, UTC timestamps, component latency and separate database/schema results to Gateway `/health`. Each component has a 300 ms total budget, including pool acquisition; schema requires marker `4` and the current tables/selected columns, without reading plant/user records. `CATALOG_READINESS_INTERVAL_SECONDS` also refreshes readiness and existing Catalog version/size gauges. Diagnostics do not prove an import worker is progressing or a published dataset is complete. See [Gateway health diagnostics](../../services/api-gateway/README.md#health-diagnostics).
- **Metrics** (Prometheus, port 9102/9103): `catalog_grpc_requests_total`, `catalog_grpc_request_seconds`, `catalog_db_query_seconds`, `catalog_search_seconds`, `catalog_db_pool_connections`, `catalog_import_records_total`, `catalog_import_records_per_second`, `catalog_import_missing_properties_total`, `catalog_job_seconds`, `catalog_jobs_running`, `catalog_reindex_seconds`, `catalog_dataset_bytes`, `catalog_ready`, `catalog_published_plants`, `catalog_active_version_sequence`, `catalog_plant_version_bytes`.
- **Logs:** one JSON object per line on stdout (`timestamp`, `level`, `logger`, `event` plus fields such as job id, stage, record counts, RPC method and status for degraded or failed calls). Tokens, secrets, request bodies, SQL parameters, and user identifiers are not logged; asyncpg/grpc internals are kept at WARNING.
