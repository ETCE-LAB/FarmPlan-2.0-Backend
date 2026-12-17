# Catalog testing and benchmarks

[Catalog overview](README.md) · [Development](../development.md)

## Test suites

| Suite | File | Scope |
| --- | --- | --- |
| Unit | `services/catalog-service/tests/test_unit.py` | Normalization and units, registry ↔ migration sync, Trefle mapping, conflict resolution, tokens (tamper, expiry, binding), caller context (including anonymous), configuration, filter building, search planning |
| Pipeline (PostgreSQL) | `tests/test_pipeline.py` | Initial import → v1; idempotent re-import (no version); new dataset version supersedes values and keeps history; failed import keeps the published version; duplicate jobs rejected; cancellation; graceful shutdown + resume; full/search reindex; version resolution and retention; duplicate external ids reported |
| gRPC (PostgreSQL) | `tests/test_grpc.py` | Loopback server: authentication, pagination and token binding, filters, search, get/batch/properties/history/sources, versions, user-plant privacy and optimistic concurrency, moderation flow, `new_plant`, site contributions, dataset administration, planning stream |
| REST | `services/api-gateway/tests/test_catalog.py` | Caller-context signing, request/response mapping, typed property inputs, error envelope, module switch, roles, OpenAPI; plus a live end-to-end test against the real Catalog gRPC server and PostgreSQL |
| Security (PostgreSQL) | `tests/test_security_regressions.py`, `tests/test_identity_corrections.py` | History privacy, owner overlays, pinned snapshot isolation, complete review revisions, withdrawal/resubmission, corrected identities, conflicting reimports |
| Import safety (PostgreSQL) | `tests/test_pipeline_safety.py` | Staging isolation, cross-batch promotion rollback, lease/cancel fencing, real lock-wait interleavings, checksum resume, CSV publication and evidence |
| Publication progress (PostgreSQL) | `tests/test_publication_progress.py` | Second-connection phase/counters/heartbeat visibility during paused Silver and Gold work; invisible domain/outbox changes; atomic success, rollback, cancellation and lease expiry; stale observations/finish after same-worker attempt-number reuse |
| Read models (PostgreSQL) | `tests/test_read_models.py` | Overview, facets, completeness, exact external IDs, diff/provenance-only changes and version/token validation through the production service |
| CSV and readiness | `tests/test_treeline.py`, `tests/test_readiness.py` | Fixture parsing/units/raw preservation, malformed data, required schema marker and DB outage |
| Gateway quotas | `services/api-gateway/tests/test_catalog_rate_limit.py` | Peer/global buckets, bounded state, expiry, thread safety, spoofed headers, HTTP 429/Retry-After and auth/module ordering |
| Bruno | `bruno/gateway/catalog/*.bru` | 27 requests against a running stack; reads run without a token, owner/contribution requests need `user_token` from `auth/` (which also performs first-start setup on a fresh instance) |
| Benchmark | `services/catalog-service/benchmarks/benchmark.py` | Read-only query timings and plans on an imported database |

The PostgreSQL suites need a disposable PostGIS/PostgreSQL 16 database. They create a fresh database per run and apply the migrations twice to prove they are repeatable:

```sh
docker run -d --name fp-catalog-pg -e POSTGRES_PASSWORD=test -p 55432:5432 postgis/postgis:16-3.4
export CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres
.venv/bin/python -m pip install -r services/catalog-service/requirements-dev.txt
.venv/bin/python -m pytest -q services/catalog-service/tests services/api-gateway/tests
```

Without `CATALOG_TEST_DATABASE_URL`, the database suites and the live Gateway test are skipped. CI sets the variable using a PostGIS service container.

## CI caller-token expiry regression (2026-12-17)

The supplied GitHub CI log reported 22 failures and 807 passes over 106.53 seconds. Security and upload RPCs failed with `UNAUTHENTICATED`: module-level caller metadata had been signed during collection with the normal 60-second lifetime and 30-second verification leeway. Later tests exceeded that window. The pytest-asyncio fixture-scope warning was not the failure cause.

Catalog gRPC, security, identity-correction, read-model and upload tests now retain caller factories rather than signed tokens, and invoke each factory immediately before an RPC, including loop variables and shared review helpers. Production signing, expiry, authorization and token lifetime are unchanged. Historical malformed/forged/expired-token rejection tests remain intact.

Deterministic regressions advance the authentication clock by 600 seconds without sleeping: all caller factories issue fresh short-lived tokens, the real gRPC server rejects the old admin token, accepts a newly signed admin context, denies an authenticated non-admin, and permits anonymous published reads.

Executed against the separate disposable PostGIS server, not operational data:

```sh
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_unit.py services/catalog-service/tests/test_grpc.py services/catalog-service/tests/test_security_regressions.py services/catalog-service/tests/test_identity_corrections.py services/catalog-service/tests/test_read_models.py services/catalog-service/tests/test_uploads.py --tb=short
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short
```

Targeted: **171 passed**. Full suite: **835 passed, no skips**, three existing warnings plus the existing pytest-asyncio configuration warning. `git --no-pager diff --check` and `docker compose -f infra/compose.yaml config --quiet` passed. Independent static review found no missed factory invocations or weakened security expectations. Local execution uses Python 3.11; the Python 3.12 GitHub rerun remains unverified because GitHub CLI authentication is unavailable. No service code, CI configuration, operational jobs or deployed services were changed.

## License-check removal validation (2026-12-17)

At the operator's explicit request, Catalog no longer checks source/dataset licensing during import, reprocessing, full reindex or publication. Stored licensing metadata and historical exclusion reports remain unchanged. This supersedes the license-denial/exclusion behavior in the historical validation sections below; it does not grant legal rights.

Executed on the existing disposable PostGIS server `fp-license-failure-test-pg`, never operational databases:

```sh
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_pipeline_safety.py services/catalog-service/tests/test_grpc.py services/api-gateway/tests/test_catalog.py --tb=short
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_pipeline_safety.py --tb=short
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short
```

The initial targeted run had 144 passes and two obsolete test expectations (CSV exclusion and empty-version publication); those expectations were corrected. The focused safety suite then passed **58 tests**. The first full run had 828 passes and one failure in the existing `test_progress_visible_but_catalog_atomic[commit-promote]`: throughput differed between two independently observed status snapshots. No progress code/test was changed. A complete rerun passed **829 tests, no skips**, with three existing warnings plus the existing pytest-asyncio configuration warning. The intermittent progress failure remains a known validation caveat, not a suppressed test.

Regressions cover unblocked JSON/CSV imports for false source/dataset flags, unchanged metadata, normal reprocessing, full reindex after permission changes, additional dataset evidence, zero exclusion counts, terminal rollback/resume, and empty inputs. Existing auth, moderation, identity, quality, transaction, lease and dry-run checks remain covered. No services were rebuilt/restarted, operational jobs changed or data licensing verified; real-stack acceptance and full legacy parity remain open.

## Incoming license-exclusion validation (2026-12-17)

Historically, incoming source/dataset license denial excluded the entire staged dataset instead of failing its job. At that time, shared/historical provenance and final publication guards still failed closed. Both the exclusion and the automatic publication checks have since been removed as described above.

Executed against the existing disposable PostGIS container `fp-license-failure-test-pg` on loopback `55439`, never the operational Compose database:

```sh
.venv/bin/python scripts/generate_protos.py catalog/v1/catalog.proto
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_pipeline_safety.py services/catalog-service/tests/test_grpc.py services/api-gateway/tests/test_catalog.py --tb=short
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short
```

The targeted run passed **143 tests**. After adding terminal-failure rollback/resume coverage, the full repository run passed **827 tests, no skips**, with three existing warnings plus the existing pytest-asyncio configuration warning. Coverage includes denied source and denied dataset, JSON/CSV imports, reprocessing, zero prepared inputs, unchanged previous catalog/version, no observation/evidence leakage into subsequent imports or reindexes, exclusion issue/report atomicity, and numeric gRPC/REST reporting. Existing post-promotion licensing, historical evidence, identity, authorization, cancellation, lease and outbox guards remain covered.

An earlier report-only run without a test database passed 641 tests and skipped 181; it is superseded by the full database-backed run above. Static review found no new actionable defect. No operational job was resumed and no services were rebuilt/restarted. Frontend rendering, GitHub CI, rebuilt-stack acceptance, real-source licensing evidence, large-export performance and full legacy parity remain unverified. Whole-dataset exclusion does not guarantee any new visible plants.

## Partial-import reporting validation (2026-12-17)

Using the existing disposable PostGIS container `fp-license-failure-test-pg` on loopback `55439`, not the operational Compose database:

```sh
.venv/bin/python scripts/generate_protos.py
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_pipeline_safety.py services/catalog-service/tests/test_grpc.py services/api-gateway/tests/test_catalog.py --tb=short
CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short
```

Targeted: **131 passed**. Full repository: **750 passed, no skips**, three existing warnings plus the existing pytest-asyncio configuration warning. New coverage checks real partial-success publication, dry-run isolation, license-denial rollback, persisted phase counts, warning categories, gRPC admin/guest/anonymous/unauthenticated boundaries, sanitized issue pages, tampered tokens, unknown jobs, and REST numeric conversion/caller forwarding. Existing fatal identity, database, threshold, cancellation, lease, outbox and promotion regressions remain in the full suite. An initial test expected the wrong license error code; corrected to the existing `redistribution_not_allowed`, without altering the guard.

No real export import/publication, operational job mutation, service restart or deployment was performed. The supplied 50,000-input export findings are not new acceptance evidence. Frontend rendering, Bruno CLI, GitHub CI, rebuilt-stack acceptance, licensing verification, large-export performance and full legacy parity remain unverified.

## Review follow-up validation (2026-12-12)

Executed against the final implementation using the existing Python 3.12 test image `fp-catalog-test:latest` and disposable PostGIS container `fp-catalog-pg`. The repository was mounted read-only and copied into disposable container storage; protoc generated contracts there through the normal test initialization. No dependencies were added or installed for this follow-up. Database fixtures create/drop test databases only; never point them at production.

| Check | Result |
| --- | --- |
| Repository-root full suite, `python -m pytest -q --tb=short` | **601 passed, no skips**, 3 existing warnings |
| Anonymous limiter targeted suite | **19 passed** |
| Explicit-pin/security targeted suite | **23 passed** |
| Earlier Catalog + Catalog-Gateway targeted run before final identity/limiter additions | **343 passed** |
| `docker compose -f infra/compose.yaml config --quiet` | Passed |
| `git --no-pager diff --check` | Passed |
| `sh -n scripts/init_catalog_db.sh scripts/run_sql_migrations.sh` | Passed |
| Python AST and local Catalog documentation links | Passed |

Exact full-suite command from the repository root (requires the existing disposable test image/container; test-only credentials):

```sh
docker run --rm --network container:fp-catalog-pg \
  -e CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5432/postgres \
  -v /Users/fingadumbledore/Documents/studium/Wintersemester26-27/Projekt/FarmPlan/FarmPlan-2.0-Backend:/source:ro \
  --entrypoint python fp-catalog-test:latest -c \
  'import shutil, subprocess; shutil.copytree("/source", "/tmp/backend", ignore=shutil.ignore_patterns(".git", ".generated", "__pycache__", "data")); raise SystemExit(subprocess.call(["python", "-m", "pytest", "-q", "--tb=short"], cwd="/tmp/backend"))'
```

The absolute bind source is the local workspace, not a portable build dependency; adjust it to your checkout. The host Python lacks pytest, so validation used the existing test image rather than treating missing host dependencies as passing tests. Existing pytest-asyncio fixture-scope, Starlette/AnyIO and Pydantic warnings remain visible.

Not executed for this follow-up: GitHub CI, Bruno CLI, rebuilt full-Compose deployment, native large-dataset benchmark, backup/restore or full legacy parity. Earlier Compose/benchmark results below are historical and do not validate the changed final promotion transaction.

## Earlier implementation results (2026-12-12)

| Run | Result |
| --- | --- |
| Catalog suite | 76 passed (52 unit, 10 pipeline, 14 gRPC), no skips |
| Gateway suite incl. live end-to-end | 165 passed, no skips |
| Identity / Farm suites | 14 / 24 passed |
| Repository root `python -m pytest` (with `CATALOG_TEST_DATABASE_URL`) | 313 passed, no skips (after adding anonymous reads and first-start setup) |
| Compose stack (isolated project) | Init/migration jobs exit 0, `catalog-service` healthy, worker imported and published a 2,000-plant subset; REST register/login, role-based 403/200, keyset pages, fuzzy search, versions, aggregated `/health`, and metrics verified with HTTP calls |
| Bruno | Each request's assertions were checked with equivalent `curl` calls against that stack; the Bruno CLI itself was not run |
| GitHub Actions | Workflow updated, not yet run on GitHub |

## Import benchmarks

All timings below come from PostgreSQL 16/PostGIS running in Docker **under amd64 emulation on an arm64 Mac**, which is several times slower than native execution. Do not treat them as upper bounds or performance guarantees for different hardware or the revised staging/promotion design.

| Scenario | Result |
| --- | --- |
| Adapter only (stream + normalize 50,000 records, no database) | ~6.3 s |
| Subset import (2,000 records, all stages) | 17 s; bronze detail ~783 records/s, normalize ~194 records/s, resolve ~1,345 plants/s |
| Re-import of the same subset | 2,000 unchanged, no new version |
| Full import (50,000 records) **before** the publish fix | ~4 h 11 min in total, of which publish took 2 h 18 min |
| First publish of 50,000 plants **after** the fix | 14.6 s |
| Republish without changes | 0.1 s (`NoChanges`, no version) |
| Incremental publish, 500 changed plants | 0.4 s |

The first full run exposed a quadratic publish: with an empty `plant_version` table, the planner chose a nested-loop anti-join with a sequential scan of the growing table. Publication now pre-computes the work set into an analyzed temp table and analyzes `plant_version` after large builds (see [pipeline](pipeline.md#publication)). The full import was not re-timed end to end after the fix; the publish numbers above were measured on the 50,000-plant database inside a rolled-back transaction. The normalize stage (~1 h 53 min for 50,000 records under emulation) is the next optimization target.

## Query benchmarks

`benchmark.py --runs 20 --explain` on the 50,000-plant database (latest version, warm cache, same emulated setup):

| Query | p50 ms | p95 ms | Plan |
| --- | --- | --- | --- |
| List first page (50) | 2.02 | 2.73 | `plant_version_current_sort_idx` |
| Deep keyset page | 1.69 | 2.05 | `plant_version_current_sort_idx` (row comparison) |
| Filter family = Rosaceae | 2.39 | 4.58 | `plant_version_current_sort_idx` + filter |
| Filter max height ≥ 1000 cm | 2.71 | 3.13 | `plant_version_current_sort_idx` + filter |
| Filter edible | 4.34 | 6.92 | `plant_version_edible_idx` |
| Has `abs_min_ph` + region GER | 4.34 | 6.48 | BitmapAnd of `_regions_idx` and `_available_idx` |
| Batch get 1,000 ids | 34.85 | 41.81 | `plant_version_current_id_idx` |
| Stream batch 1,000 | 32.63 | 37.77 | `plant_version_current_id_idx` |
| Search exact | 18.12 | 20.40 | BitmapOr: `_sort_prefix_idx` + `_search_idx` + `_names_trgm_idx` |
| Search prefix | 33.36 | 34.75 | BitmapOr: `_sort_prefix_idx` + `_search_idx` + `_names_trgm_idx` |
| Search common name "oak" | 11.99 | 12.53 | BitmapOr: `_sort_prefix_idx` + `_search_idx` |
| Search fuzzy (typo) | 29.92 | 30.50 | BitmapOr: `_sort_prefix_idx` + `_names_trgm_idx` |
| Search auto "tomato" | 26.87 | 27.55 | BitmapOr: `_sort_prefix_idx` + `_search_idx` + `_names_trgm_idx` |

Sizes: `plant_version` 286 MB in total for one version of 50,000 plants (including indexes), the trigram index 28 MB, and the full-text index 19 MB. Rerun with:

```sh
CATALOG_DATABASE_URL=postgresql://… .venv/bin/python services/catalog-service/benchmarks/benchmark.py --runs 20 --explain
```
