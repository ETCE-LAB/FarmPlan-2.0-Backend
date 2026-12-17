# Catalog Service

[Docs index](../README.md) · [Architecture](../architecture.md) · [ADR 0007](../decisions/0007-catalog-database-and-internal-caller-context.md)

The Catalog Service owns plant species data: imported reference datasets, normalized property observations with provenance, immutable published catalog versions, search, user plants, and moderated contributions. Planning and other services consume algorithm-ready plant profiles from it through gRPC; clients use the REST API of the API Gateway under `/api/v1/catalog`. Published data can be read without an account.

Implementation status (December 2026): implemented and tested against PostgreSQL. See [Limitations](#limitations) for what is not done yet.

| Document | Content |
| --- | --- |
| [Database](database.md) | Bronze/Silver/Gold schema, Draw.io mapping and deviations, indexes |
| [Trefle dataset](trefle-dataset.md) | Format of `plants.json`/`plant_details.json`, field mapping, data quality |
| [Treeline CSV](treeline-dataset.md) | Streaming fixture contract, supported fields, unverified legacy compatibility |
| [Review follow-up](review-follow-up.md) | Implemented safety/read improvements, rollout warnings, remaining work |
| [Data sources and licensing](data-sources.md) | Built-in sources, priorities, licence status |
| [Import pipeline and versioning](pipeline.md) | Jobs, checkpoints, failure handling, publication, retention, reindex |
| [API](api.md) | gRPC RPCs, REST endpoints, pagination tokens, filters, search, errors, authorization |
| [Contributions](contributions.md) | User plants, visibility, moderation, site data |
| [Operations](operations.md) | Configuration, Compose, import instructions, CLI, observability |
| [Testing and benchmarks](testing.md) | Test suites, Bruno, measured performance |

## Architecture

```mermaid
flowchart LR
    Client -->|REST /api/v1/catalog| Gateway[api-gateway]
    Gateway -->|gRPC + signed caller context| Catalog[catalog-service]
    Planning[planning-service: target] -.->|gRPC StreamPlantProfiles| Catalog
    Catalog --> DB[(PostgreSQL farmplan_catalog)]
    Worker[catalog-worker] --> DB
    Admin[catalog-admin CLI] --> DB
    Worker -->|read-only| Files[/datasets mount/]
    Admin -->|read-only| Files
    DB -. catalog_outbox: dispatcher not implemented .-> Bus[(event delivery)]
```

- **catalog-service**: stateless grpc.aio server; all state lives in its own database. It enqueues jobs but does not run them, so any number of replicas can run.
- **catalog-worker**: claims queued jobs (`FOR UPDATE SKIP LOCKED` with a lease), runs import/reprocess/reindex and publishes versions. Several workers can run; partial unique indexes allow at most one active job per dataset and one active reindex.
- **catalog-admin**: the same image with the CLI entrypoint for registering datasets, starting jobs, inspecting failures, and retention.
- **catalog-db-init** and **catalog-migrations**: one-off Compose jobs that create the dedicated database and role and apply the repeatable SQL migrations.

### Data layers

| Layer | Tables | Purpose |
| --- | --- | --- |
| Bronze | `dataset`, `raw_record` | Original records exactly as read (JSONB) with SHA-256 checksums, per dataset version |
| Staging | `catalog_import_stage` | Job-local normalized inputs, invisible to shared Silver and Gold until atomic promotion |
| Silver | `plant`, `taxon`, `plant_name`, `plant_external_id`, `plant_distribution`, `plant_property_observation`, `catalog_observation_dataset` | Normalized identities and observations with revisions, original provenance and additional dataset evidence |
| Gold | `catalog_version`, `plant_version` | Immutable, typed, indexed published snapshots; what reads and search use |

Observations are never updated in place; a changed value supersedes the previous revision. A deterministic resolver picks one canonical value per plant property (see [pipeline](pipeline.md#conflict-resolution)). Unknown values stay `NULL`/`known=false` and are never filled with defaults or zero placeholders.

## Twelve-Factor summary

| Factor | Implementation |
| --- | --- |
| Codebase | One service directory in the monorepo; one image used for server, worker and CLI |
| Dependencies | Pinned in `requirements.txt` / `requirements-dev.txt` |
| Config | Environment variables only, validated at start (`config.py`); production rejects development secrets |
| Backing services | PostgreSQL through `CATALOG_DATABASE_URL`; datasets through a mounted path |
| Build, release, run | Image build generates protobuf code; migrations run as a separate job; data is never baked into images |
| Processes | Stateless server; jobs persist checkpoints in the database |
| Port binding | gRPC on `CATALOG_GRPC_PORT` (50051), Prometheus metrics on `CATALOG_METRICS_PORT` (9102) |
| Concurrency | Scale server replicas and workers independently; job claims are lease-based |
| Disposability | SIGTERM: health set to NOT_SERVING, graceful gRPC stop; workers release their job at the last checkpoint |
| Dev/prod parity | Same image and migrations in Compose, CI and tests (real PostgreSQL) |
| Logs | JSON lines to stdout; no secrets, tokens, or personal data |
| Admin processes | `catalog-admin` one-off CLI container |

## Limitations

- The `catalog_outbox` rows are written transactionally, but there is no dispatcher yet (ADR 0002 target).
- Images in the Trefle export are not imported (licences are mostly "All rights reserved"; media belongs to the Media service). They remain in the bronze raw records.
- The Trefle licence remains unverified and `redistribution_allowed` defaults to `false`, but these flags are metadata only: Catalog does not enforce licensing during import or publication. Operators must verify rights before distributing data (see [data sources](data-sources.md)).
- Approved contributions change Silver data immediately. They appear in the published catalog only after the next version is published (`reindex --mode full` or an import).
- Approved identity corrections apply to Silver while preserving UUIDs and prior Gold. Conflicting source reimports fail with `reviewed_identity_conflict` and require explicit reconciliation.
- `StreamPlantProfiles` pins a version. If retention retires that version during a very long stream, the remaining batches of the stream can no longer be read and the stream fails; clients must restart it on the latest version.
- Performance numbers were measured with PostgreSQL running under amd64 emulation on an arm64 machine (see [testing](testing.md)); native numbers will differ.
- Anonymous reads have bounded peer/global rate limits local to each Gateway process. Distributed quotas and trusted-proxy client identification remain deployment work.
- GitHub CI, Bruno CLI and rebuilt deployed-stack acceptance have not been run for this follow-up; legacy parity has not been verified. See [review follow-up](review-follow-up.md) for the complete remaining scope.

The safety increment adds schema migration `003_import_safety.sql` and [ADR 0008](../decisions/0008-catalog-publication-safety.md). Imports stage normalized inputs before a serialized, fenced transaction promotes Silver, resolves profiles, publishes Gold and records job success. New public APIs expose overview, filter options, completeness, exact external-ID lookup and version diffs.
