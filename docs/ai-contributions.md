# AI contribution provenance

This record complements, and does not replace, the mandatory commit trailers and pull-request disclosures in [CONTRIBUTING.md](../CONTRIBUTING.md). Record exact provider/model identifiers, affected files or sections, assistance type, and validation. Never guess missing historical model identities. Do not store private prompts, credentials, or personal data.

## 2026-12-17 — Refresh Catalog test callers at RPC time

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** Catalog `tests/test_grpc.py`, `test_security_regressions.py`, `test_identity_corrections.py`, `test_read_models.py`, `test_uploads.py`, `test_unit.py`, Catalog testing documentation and this entry. Preserved unrelated local changes.
- **Assistance:** traced the supplied CI run's 22 authentication failures to caller contexts signed at collection time and expiring after 60 seconds plus 30 seconds leeway. Replaced static contexts with per-RPC factories, including caller loops and review helpers. Added deterministic 600-second clock-advance unit and real gRPC regressions proving old-token rejection, fresh-token acceptance and preserved roles. No production auth changes, longer token lifetime, skipped/disabled tests or CI bypasses.
- **Validation:** targeted six-file run passed 171 tests; full `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short` passed 835 tests, no skips, three existing warnings plus pytest-asyncio configuration warning. Used the separate disposable PostGIS server. Whitespace and Compose configuration checks passed. Independent static review found no actionable issue. Exact commands are in [Catalog testing](catalog/testing.md#ci-caller-token-expiry-regression-2026-12-17).
- **Boundaries:** no commits, pushes, deployments, operational data changes or production authentication weakening. Local Python 3.11 validation does not establish a successful Python 3.12 GitHub run; GitHub CLI returns HTTP 401, so remote revalidation remains pending. Full legacy parity and rebuilt-stack acceptance remain unverified.

## 2026-12-17 — Prepare the Catalog integration commit for the upload branch

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** assembled the Catalog progress/reporting, reference quarantine and licensing-policy changes described below into one integration contribution on `feat/catalog-dataset-uploads`, preserving the frontend team's upload commit. Unrelated local Bruno credentials, wishlist documentation and historical skill/Helm file deletions are excluded.
- **Validation:** before commit, `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short` passed 829 tests with no skips, three existing warnings plus the existing pytest-asyncio configuration warning. Used the separate disposable test server, not operational data. GitHub CI and rebuilt-stack acceptance were not run.
- **Remote status:** the requested fetch/push requires an unlocked SSH identity; the initial fetch waited for a passphrase and timed out, and a noninteractive retry failed with `Permission denied (publickey)`. No authentication secrets were requested, changed or committed. Push completion must be verified separately.

## 2026-12-17 — Remove automatic Catalog licensing enforcement

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** Catalog `pipeline.py` and `versioning.py`, licensing behavior regressions in `tests/test_pipeline_safety.py`, current-state architecture/roadmap and Catalog README, API, pipeline, operations, data-sources, review-follow-up, testing and ADR 0008 documentation. Preserved all other local work and historical report contracts.
- **Assistance:** removed incoming whole-dataset exclusion and the preflight/final source/dataset redistribution gates at the user's explicit request. License, attribution and permission metadata are neither deleted nor rewritten; old exclusion reports remain readable. Authentication, moderation, quality/identity checks, transactional publication, dry-run isolation and fenced claims remain intact. Licensing verification is now an operator responsibility, not a Catalog enforcement mechanism; this change grants no redistribution rights.
- **Validation:** used only the existing disposable PostGIS server at loopback `55439`. Initial targeted run: 144 passed, two stale expectations corrected; focused safety suite: 58 passed. First full run: 828 passed, one existing progress-snapshot throughput comparison failed. Complete rerun of `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short`: 829 passed, no skips, three existing warnings plus pytest-asyncio configuration warning. Progress code/tests were not changed or suppressed. Exact commands and the intermittent failure are recorded in [Catalog testing](catalog/testing.md#license-check-removal-validation-2026-12-17).
- **Boundaries:** no commits, pushes, operational source/licence/database/job edits, service rebuild/restart, migration, dependency change or deployment. Rebuild updated Catalog service and worker before use; start a new import for previously successful excluded datasets rather than altering historical jobs. Human review, rebuilt-stack acceptance, real-source licensing evidence and legacy parity remain unverified.

## 2026-12-17 — Exclude incoming datasets without redistribution permission

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** Catalog `pipeline.py`, report conversion and admin issue classification in `convert.py`/`service.py`, additive Catalog protobuf fields, Gateway report mapping, and pipeline/gRPC/REST regressions. Updated Catalog pipeline/API/operations/testing documentation, architecture, roadmap and ADR 0008 supplement. Preserved all pre-existing local changes.
- **Assistance:** implemented atomic whole-staged-dataset exclusion before Silver promotion when either the incoming source or dataset denies redistribution. Terminal success records warnings, excluded input/dataset counts and sanitized admin issues, zero committed inputs and no new publication; prior catalog data stays untouched. Existing historical/shared provenance guards, licensing flags, dry runs, private access, and final rechecks remain unchanged. No per-field provenance claim, destructive migration or dependency addition.
- **Validation:** bindings regenerated using `.venv/bin/python scripts/generate_protos.py catalog/v1/catalog.proto`. Targeted database-backed safety/gRPC/Gateway run: 143 passed. After adding rollback/resume coverage, `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short`: 827 passed, no skips, three existing warnings plus the existing pytest-asyncio configuration warning. Used only the existing disposable PostGIS server `fp-license-failure-test-pg`. See [Catalog testing](catalog/testing.md#incoming-license-exclusion-validation-2026-12-17) for exact commands, coverage and earlier database-less checks. Independent static review found no new actionable defect.
- **Boundaries:** no commits, pushes, service restart/rebuild, operational database/job mutation, licence override or deployment. Updated Catalog service, worker and Gateway must be rolled out before this behavior is available. If an entire source is denied, all incoming plants from it are excluded; no nonempty demo catalog is guaranteed. Frontend rendering, deployed-stack acceptance, human review, real licensing evidence and legacy parity remain outstanding.

## 2026-12-17 — Integrate local import resilience with dataset uploads

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** transferred the existing uncommitted changes from `develop` onto a local `feat/catalog-dataset-uploads` tracking the frontend team's remote branch. Resolved overlapping documentation in `docs/catalog/operations.md` and `docs/roadmap.md`, and retained both upload acceptance and import-report transport tests in Gateway `test_catalog.py`. Preserved all other local changes and the safety stash.
- **Review:** checked the combined protobuf, Gateway routes, Catalog service and pipeline for upload-root handling, record skipping and final-report compatibility; no combination-specific semantic issue identified by static review.
- **Validation:** `.venv/bin/python -m pytest -q services/catalog-service/tests services/api-gateway/tests/test_catalog.py`: 293 passed, 161 skipped. Full `.venv/bin/python -m pytest -q`: 637 passed, 181 skipped, three warnings plus the existing pytest-asyncio configuration warning. Database-dependent and integration skips remain unverified; this is not a satisfied full-test gate. `docker compose -f infra/compose.yaml config --quiet` passed. The initial whitespace check found an extra blank line at the end of the combined Gateway test file, which was removed.
- **Boundaries:** no commit, push, deployment, operational database change or stash deletion. Human review and live database/full-stack acceptance remain outstanding.

## 2026-12-17 — Bounded partial-import success reporting

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** Catalog protobuf contract, Catalog `convert.py` and additive report/issue-list handlers in `service.py`, Gateway Catalog routes, appended regressions in Catalog `test_grpc.py`/`test_pipeline_safety.py` and Gateway `test_catalog.py`, `docs/catalog/{api,pipeline,testing}.md`, the bounded roadmap entry and this provenance entry. Existing pipeline/jobs/progress/migration/license changes and unrelated user work were preserved.
- **Assistance:** inspected the existing persistent issue table and CLI failure reader before adding reports; reused phase totals and issue rows, existing signed keyset tokens and admin authorization. Kept `succeeded` plus `hasWarnings`, separated record errors/value rejection/reference review, preparation/committed inputs/publication, and explicit dry-run/uncompleted reference-review semantics. Exposed fixed sanitized guidance rather than stored source-bearing messages. No threshold, license, identity, transaction, schema, source JSON or dependency changes. Generated ignored bindings only through `scripts/generate_protos.py` and existing test generators.
- **Validation:** exact generator, targeted and full commands are in [Catalog testing](catalog/testing.md#partial-import-reporting-validation-2026-12-17). Targeted 131 passed; full 750 passed, no skips, three existing warnings plus pytest-asyncio configuration warning. Used existing disposable PostGIS `fp-license-failure-test-pg` at loopback `55439`, never operational database tables. Initial test-only license-code mismatch was corrected to existing behavior. Compose configuration, shell syntax and whitespace/local-document-link checks are recorded in the task report.
- **Boundaries/gaps:** no branches, commits, pushes, operational source/license/job edits, service stop/restart, deployment or paid API calls. The branch remains `develop`; review/commit workflow still requires a separately authorized feature branch. Supplied real-export counts were not independently audited. No frontend workspace changes; human review, Bruno CLI, GitHub CI, rebuilt-stack acceptance, licensing evidence, large-export performance and legacy parity remain open. This report does not authorize publishing unlicensed data.

## 2026-12-17 — License fail-fast and rollback-safe terminal errors

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** Catalog `jobs.py`, `pipeline.py`, `tests/test_pipeline_safety.py`, `docs/catalog/pipeline.md`, `docs/catalog/operations.md`, and this entry; preserved existing progress/quarantine and unrelated changes.
- **Assistance:** added pre-promotion incoming/existing provenance license checks while retaining the final publication guard and dry runs; exact-claim atomic terminal-error persistence after rolled-back lease renewal; real PostgreSQL regression tests including blocked concurrent takeover. No contract, migration or dependency changes.
- **Validation:** disposable PostGIS 16 container `fp-license-failure-test-pg`, loopback port `55439`, never the operational database. Initial targeted collection caught and corrected an indentation error. `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_pipeline_safety.py services/catalog-service/tests/test_publication_progress.py --tb=short`: 55 passed. After additional takeover/argument tests, full `.venv/bin/python -m pytest -q --tb=short` with the same test URL: 745 passed, no skips, three existing warnings plus pytest-asyncio configuration warning.
- **Authorized operations:** bounded Compose worker stop required termination (exit 137), supported CLI cancellation and one-shot recovery completed the affected job as cancelled, attempt 3, with no catalog version; one-shot exited and normal worker remains stopped. No operational source/license edits, ad hoc SQL overrides, volume deletion, service rebuild or deployment.
- **Boundaries:** no branch, commit or push; working branch remains `develop`. Human review, rebuilt-stack acceptance, GitHub CI, large-export performance and full legacy parity remain unverified. The fix is not deployed; restarting the existing image does not install it.

## 2026-12-17 — Independently visible atomic-publication progress

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol, reported by this coding-agent environment.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** Catalog `pipeline.py`, `jobs.py`, `service.py`, `cli.py`, `health.py`; additive migration `004_publication_progress.sql`; new `test_publication_progress.py` and updated readiness/health tests; `docs/catalog/{pipeline,database,api,operations,testing}.md`, `docs/architecture.md`, `docs/roadmap.md`, the ADR 0008 supplement, and this entry. Existing upstream-reference quarantine implementation/tests/documentation and unrelated user changes were preserved.
- **Assistance:** implemented claim-token-scoped operational observations on a separate bounded connection, batch-based processed counters, periodic liveness heartbeat, snapshot-consistent status/list overlays and immediate resume reset. Preserved the catalog/job-row fence, cancellation ordering, authoritative lease expiry, atomic Silver/Gold/dataset/outbox/success and committed-only written counters. Added token fencing against reused worker/attempt identities. No new dependency, protobuf field, licensing override, destructive migration or operational job change.
- **Validation:** used only the separately created disposable PostGIS 16 container `fp-promotion-progress-test-pg` on loopback port `55439`, with existing `.venv` dependencies. Targeted command: `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_publication_progress.py services/catalog-service/tests/test_pipeline_safety.py services/catalog-service/tests/test_readiness.py services/catalog-service/tests/test_catalog_health.py --tb=short` — **89 passed**. Full command: `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q --tb=short` — **735 passed, no skips, 3 existing warnings**, plus the existing pytest-asyncio configuration warning. Initial development checks caught and corrected an insertion indentation error and the health migration test's hard-coded previous final index; these were not waived. `docker compose -f infra/compose.yaml config --quiet`, `sh -n scripts/init_catalog_db.sh scripts/run_sql_migrations.sh`, and `git --no-pager diff --check` passed.
- **Acceptance evidence:** real second connections observe phases, completed-batch counts and refreshed heartbeat during paused Silver/Gold transactions, while all shared domain/outbox rows remain invisible. Releasing the transaction proves atomic success or rollback on failure/cancellation/lease expiry. Tests also cover same-worker attempt-number reuse, stale finish/release, progress failure rollback and a size-one worker pool. Migrations run twice through existing disposable-database fixtures.
- **Boundaries/gaps:** active operational import, Compose services, source files and operational database were not changed/restarted/rebuilt/resumed. No branch, commit, push or deployment. Rollout requires separately scheduled migration/code deployment and one extra reporting connection per publishing worker. Observation cleanup, native large-export timing, Bruno CLI, GitHub CI, rebuilt-stack acceptance and full legacy parity remain unverified. A heartbeat establishes reporter liveness, not SQL advancement or lease authority; version-building totals are unknown, not invented percentages.
- **Human review:** pending, including operational progress semantics and rollout scheduling.

## 2026-12-17 — Bounded Trefle upstream-reference quarantine

- **AI-Assisted:** yes.
- **AI-Model:** OpenAI GPT-6.1-Sol, reported by this coding-agent environment.
- **Co-authored-by:** OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>.
- **Scope:** `services/catalog-service/src/farmplan_catalog/pipeline.py`, `services/catalog-service/tests/test_pipeline_safety.py`, `docs/catalog/pipeline.md`, `docs/roadmap.md`, and this provenance entry.
- **Assistance:** inspected staged/Silver identity handling and implemented publication-transaction quarantine of conflicting allowlisted Trefle upstream pairs using explicit `quarantined:<type>` evidence and nonfatal per-record review markers. Preserved native-ID collision guards, original metadata, Bronze, sticky quarantine and fail-closed historical reconciliation. No contract generation changes, migration, plant deletion or identity merge.
- **Validation:** initial targeted collection failed because declared Catalog dependencies `prometheus_client`/`ijson` were absent; installed the existing `services/catalog-service/requirements-dev.txt` into the ignored `.venv` using `python3 -m pip --python .venv/bin/python install -r services/catalog-service/requirements-dev.txt`. An initial regression assertion used an unnormalized hybrid canonical key; corrected it to assert exact scientific names. Final targeted command: `CATALOG_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55439/postgres .venv/bin/python -m pytest -q services/catalog-service/tests/test_pipeline_safety.py --tb=short` — **38 passed**. Full command with the same test-only URL: `.venv/bin/python -m pytest -q --tb=short` — **721 passed, no skips, 3 existing warnings**, plus the existing pytest-asyncio configuration warning. Both used only the separately created disposable PostgreSQL container `fp-reference-quarantine-test-pg`, never the operational Compose database. Compose configuration, shell syntax and whitespace checks passed: `docker compose -f infra/compose.yaml config --quiet`, `sh -n scripts/init_catalog_db.sh scripts/run_sql_migrations.sh`, `git --no-pager diff --check`.
- **Boundaries/gaps:** no operational import, failed-job resume, service rebuild, deployment, source-export modification, licensing override, branch, commit or push. User changes (historical skill/Helm README deletions, local Bruno environment and untracked wishlist) were preserved. GitHub CI, Bruno CLI, full-stack rebuilt acceptance, large-export performance and full legacy parity were not run. No claim that the failed operational job is repaired or the export can be published without licence approval.
- **Human review:** pending, including the reference namespace compatibility policy and operational reconciliation decisions.

## 2026-11-05 — Agent documentation and contribution policy

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol, as reported by the current coding-agent environment.
- **Contribution policy scope:** `CONTRIBUTING.md`, the contribution/release/test rules in `AGENTS.md` and `CLAUDE.md`, `docs/README.md`, `docs/development.md`, `docs/roadmap.md`, `.agents/skills/backend-validation/SKILL.md`, and this record.
- **Assistance:** drafted the English contribution policy and aligned agent guidance with mandatory AI/model attribution, feature-branch-only changes, full-test gates, small commits, Conventional Commits, and the semantic-release target workflow.
- **Earlier work in this conversation:** the agent-documentation scaffolding and its English translation, the four `.agents/skills/*/SKILL.md` files, and `docs/legacy-feature-parity.md` were also AI-assisted. This record marks that documentation scope; it does not assert provenance for pre-existing application code or unrelated user changes.
- **Human review:** pending contributor review. AI-assisted material must be reviewed before merge.
- **Validation:** `python3 -m pytest` exited 2 during collection: Gateway and Identity could not import `grpc_tools`; no tests ran, so the full-test gate remains blocked. `git --no-pager diff --check` passed; a Python structure check validated local Markdown links and four skill frontmatters across 15 files. No commit, push, branch creation, release configuration, or release execution was performed. Documentation checks do not establish legacy parity or enforcement of hosting policies.

## 2026-11-05 — Missing skills, ADRs, and develop promotion policy

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol.
- **Scope:** four added skills (`legacy-migration`, `media-pipeline`, `observability`, `contribution-release`), ADRs 0002–0006 and their index, updates to the existing skills and agent entry points, `CONTRIBUTING.md`, and documentation index/development/roadmap/provenance alignment.
- **Assistance:** analyzed documented gaps, drafted focused skill procedures and ADRs, removed stale inventory-pending instructions, and aligned feature → develop → main promotion and trusted main-only release rules. Existing ADR 0001 and application behavior are unchanged.
- **Validation:** installed existing declared dev dependencies into an ignored isolated Python 3.11 environment; `.venv/bin/python -m pytest` passed all 27 discovered tests, resolving the earlier system-environment collection blocker. No tests were excluded or skipped. Dependency deprecation warnings and missing domain/end-to-end/parity coverage remain explicit. No release automation, branch protection, or parity implementation was added.
- **Publishing state at preparation:** created `docs/agent-skills-decisions-workflow` at the user's request. The read-only remote query returned `main` but no `develop`; GitHub CLI authentication reported an invalid token. Publishing and PR creation require working authentication and an established target integration branch. The pre-existing user deletion of `.agents/.skills/TESTS.md` remains outside this contribution's staged scope.
- **Human review:** pending PR review. This record does not claim reviewed acceptance or configured enforcement.

## 2026-11-08 — Identity and gateway wishlist increment

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator and both implementation subagents).
- **Scope:** Identity protobuf additions, Identity implementation/migration/tests and lifecycle README; Gateway auth/user/module contracts, global errors, cookie transport, tests and README; affected Bruno requests; architecture, roadmap, development notes and this record. The pre-existing wishlist and deleted historical skill are user work, not attributed here.
- **Assistance:** implemented account lifecycle and typed camelCase HTTP contracts; documented deliberate response/error compatibility changes, session policy, and outstanding integration/cleanup work.
- **Validation:** `.venv/bin/python -m pytest -q` passed all 82 discovered tests with no skips. `git --no-pager diff --check` passed. Tests use mocked gRPC and an Identity SQL test double; real PostgreSQL migration/rollback/concurrency, live gRPC, browser/proxy, Bruno execution, and legacy parity checks were not run. Dependency/schema warnings remain visible. No branches, commits, pushes, deployments, or paid calls were performed.
- **Human review:** pending; missing integration validation prevents claiming production or merge readiness.

## 2026-11-08 — Farm wishlist and development JSON seed

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator and implementation subagent).
- **Scope:** Farm service implementation, synthetic seed, tests and README; Farm protobuf; Gateway Farm routes/tests; Farm Bruno requests; Compose adapter selection; architecture, roadmap, development and this record.
- **Assistance:** added typed Farm HTTP resources and ephemeral development mock storage without moving persistence into the gateway. Preserved legacy embedded data and documented unsupported geometry, Planning, and deletion cascades explicitly.
- **Validation:** `.venv/bin/python -m pytest -q` passed 88 tests without skips, including loopback gRPC using JSON state. Compose configuration and diff whitespace checks passed. PostgreSQL, deployed-stack, Bruno, and full legacy-parity acceptance remain unverified. Existing warnings remain. Branch `feat/farm-wishlist-mock` was created with user permission; no commit or push was made for this increment.
- **Human review:** pending. The pre-existing wishlist and historical skill deletion remain unrelated user work.

## 2026-11-08 — Independent Fields and geometry validation

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator and implementation subagent).
- **Scope:** Farm/Field protobuf, service geometry and resource modules, additive Field migration, JSON seed, requirements, tests and README; Gateway Field routes/models, Farm boundary schemas, tests and README; Compose dependency installation; Field Bruno requests; architecture, roadmap, development and this record.
- **Assistance:** implemented independent Field CRUD, atomic bulk import, owner isolation, bounded WGS84 topology and geodesic measurements, Farm-boundary validation and Field deletion cascades. Explicitly retained embedded legacy data without guessing migration or units; summaries now count only independent Fields. Planning/outbox behavior remains unimplemented.
- **Validation:** `.venv/bin/python -m pytest -q` passed all 128 tests without skips. Compose configuration and diff whitespace checks passed. Coverage includes loopback gRPC and transaction doubles; live PostgreSQL migration/concurrency/FK behavior, deployed-stack, Bruno and full parity acceptance remain unverified. Docker daemon access was denied. Existing dependency/schema warnings remain.
- **Git operations:** with user permission, committed the preceding Farm increment as `8c18d58` using author and committer date `2026-11-08T13:30:00+01:00`, then created `feat/field-wishlist`. The user subsequently requested a Field commit using the actual current time and publication of new local feature branches. The full 128-test suite, Compose validation, and whitespace checks passed again before preparation; publication does not establish integration or merge readiness. The wishlist and pre-existing historical skill deletion remain outside the commit.
- **Human review:** pending; incomplete integration checks block claiming production/merge readiness.

## 2026-11-14 — Authenticated overview and Docker migrations

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator and both implementation subagents).
- **Scope:** Farm protobuf and aggregate implementation; Gateway overview route/registration; overview service and gateway tests; Bruno overview request; Compose migration tasks; `scripts/run_sql_migrations.sh` and `scripts/test_sql_migrations.py`; architecture, development, roadmap, and this record.
- **Assistance:** implemented JWT-authenticated, owner-scoped Farm/independent Field counts and ordered discovery of all current repeatable service SQL migrations, including Identity sessions. Existing local environment changes, wishlist, and historical skill deletion are excluded from this attribution.
- **Validation:** `.venv/bin/python -m pytest -q` passed 151 tests without skips in the implementation run; targeted overview tests passed 17 and migration tests passed 6. Compose configuration, shell syntax, and diff whitespace checks passed. SQL tests use doubles; live PostgreSQL upgrades, rollback, deployed-stack acceptance, and Bruno execution remain unverified. Docker daemon access was denied. Existing dependency warnings remain.
- **Follow-up validation:** `.venv/bin/python -m pytest -q` passed all 153 tests without skips; Compose configuration and diff whitespace checks passed. Live stack validation remains unverified.
- **Follow-up scope:** renamed gateway liveness to `/health` in the route, Compose probe, Bruno request, tests, and documentation; made overview a global OpenAPI group independent of module flags, moved its Bruno request to `bruno/gateway/overview.bru`, and added regression coverage. Domain counting remains owned by Farm; no additional statistics are claimed implemented.
- **Git operations:** created `feat/authenticated-overview` at the user's request; no commit or push.
- **Human review:** pending; missing integration validation blocks claiming merge or production readiness.

## 2026-11-14 — Aggregated microservice health

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator and implementation subagent).
- **Scope:** Gateway health implementation/tests, Identity and Farm health registration, pinned health-protocol dependencies in their three requirements files, Compose health configuration, Bruno health request, architecture/development/roadmap, and this record.
- **Assistance:** added concurrent bounded standard gRPC health checks for all six existing microservices, sanitized per-service statuses, and aggregate HTTP `200`/`503` behavior. This does not claim database readiness or implemented domain behavior in placeholders.
- **Validation:** installed the declared `grpcio-health-checking==1.71.0` dependency into the ignored local environment. `.venv/bin/python -m pytest -q` passed 175 tests without skips, including real loopback health-protocol checks; existing dependency warnings remain. Compose and whitespace checks passed during implementation. Live Docker deployment, database readiness, and Bruno execution remain unverified.
- **Human review:** pending; no commit, push, or deployment was performed.

## 2026-12-09 — GitHub Actions CI for existing checks

- **AI-assisted:** yes.
- **Provider/model:** Anthropic Claude Opus 5.5 (`claude-opus-5-5`).
- **Scope:** `.github/workflows/ci.yml`, the "Continuous integration" section of `docs/development.md`, and this record.
- **Assistance:** added a CI workflow that installs the declared Identity and Gateway development requirements on Python 3.12 and runs the existing pytest suite, plus a Compose configuration validation job. No formatting, linting, type-checking, or live integration jobs were added.
- **Validation:** in a fresh Python 3.12 environment using the workflow's install command, `python -m pytest -q` passed 175 tests on this branch; `docker compose -f infra/compose.yaml config --quiet` and `git --no-pager diff --check` passed. The workflow itself has not yet run on GitHub.
- **Git operations:** created `ci/github-actions` from `develop` and committed at the user's request; no push.
- **Human review:** pending.

## 2026-12-12 — Catalog Service

- **AI-assisted:** yes.
- **Provider/model:** Anthropic Claude Opus 5.5 (`claude-opus-5-5`).
- **Scope:** new `services/catalog-service` implementation (source, migrations `001`/`002`, tests, benchmark, README), `packages/api-contracts/proto/catalog/v1/catalog.proto`, Identity roles (`identity.proto` field `role = 7`, migration `003_user_roles.sql`, `farmplan_identity/admin.py`, service changes), Gateway caller context and `/api/v1/catalog` routes with tests, `infra/compose.yaml`, `infra/docker/catalog-service.Dockerfile`, Gateway Dockerfile, `scripts/init_catalog_db.sh`, `.env.example`, `.gitignore`, `.dockerignore`, CI workflow, `bruno/gateway/catalog/`, `docs/catalog/`, ADR 0007, and updates to architecture, development, roadmap, the docs and ADR indexes, the Gateway and Identity READMEs, and this record.
- **Assistance:** implemented the Catalog Service:
  - a dedicated database and role;
  - the Bronze/Silver/Gold model with provenance, revisions, and deterministic conflict resolution;
  - streaming Trefle import with checkpoints, cancellation, resume, failure reports, and duplicate-job protection;
  - immutable SCD2 versions with atomic publication and retention;
  - FTS/trigram search and signed keyset pagination;
  - user plants and moderated contributions;
  - an HMAC-signed internal caller context, Identity roles, REST mapping, Compose jobs, metrics, and documentation.

  User decisions applied: roles in Identity, the Draw.io model as the Gold core with UUID keys, contributions owned by Catalog, and a separate database and role. During validation, a quadratic first-version publish (2 h 18 min for 50,000 plants) was found and fixed (14.6 s), and silent dropping of duplicate source ids was replaced by failure reports.
- **Validation:** these checks were actually run:
  - Repository-root `python -m pytest` in a Python 3.12 container with `CATALOG_TEST_DATABASE_URL` pointing at a disposable PostGIS 16 database: 285 passed, no skips. That includes 76 Catalog tests (52 unit, 10 pipeline, 14 gRPC) and the live Gateway → Catalog → PostgreSQL end-to-end test.
  - `docker compose -f infra/compose.yaml config --quiet`, `git diff --check`, and `sh -n` passed.
  - An isolated Compose project was built and run: the init and migration jobs (run twice) succeeded, `catalog-service` became healthy, and the worker imported and published a 2,000-record subset.
  - REST flows, role changes through the Identity admin CLI, aggregated `/health`, and metrics were checked with HTTP calls. Bruno assertions were checked with equivalent `curl` calls; the Bruno CLI was not run.
  - The full 50,000-record import succeeded before the publish fix (about 4 h 11 min under amd64 emulation on arm64). It was not re-timed end to end after the fix.
  - The GitHub Actions workflow has not run on GitHub. Legacy catalog parity has not been verified.
- **Git operations:** none. Per the user's instruction, nothing was staged, committed, or pushed.
- **Human review:** pending.

## 2026-12-12 — First-start setup, admin API, and anonymous catalog reads

- **AI-assisted:** yes.
- **Provider/model:** Anthropic Claude Opus 5.5 (`claude-opus-5-5`).
- **Scope:**
  - Identity: proto additions (setup, user/role administration, instance settings), migration `004_instance_settings.sql`, service implementation, test fake update, and new PostgreSQL tests. The `farmplan_identity/admin.py` CLI was removed.
  - Catalog: `anonymous` caller in `auth.py`, plus tests.
  - Gateway: optional authentication, reason-code forwarding, setup/admin routes and models, anonymous catalog reads, and tests.
  - Compose and `.env.example` (`SETUP_TOKEN`), Bruno setup/admin/anonymous requests, development, Catalog API/testing docs, ADR 0007 amendment, the Identity and Gateway READMEs, and this record.
- **Assistance:** implemented the user's requests:
  - On the first start, the GUI creates the first administrator; this works exactly once, under a row lock.
  - Afterwards, users register themselves unless an administrator disables public registration.
  - Administrators change roles; the last admin is protected, and role changes are serialized with an advisory lock.
  - Published catalog data can be read without an account.

  Security decisions:
  - optional `SETUP_TOKEN`, required in production while setup is pending;
  - registration is blocked until setup completes;
  - invalid tokens are not downgraded to anonymous;
  - anonymous access follows the guest module switch;
  - only machine-readable reason codes are forwarded.
- **Validation:** these checks were actually run:
  - Repository-root `python -m pytest` with `CATALOG_TEST_DATABASE_URL` against a disposable PostGIS 16 database: 313 passed, no skips. This includes 8 new Identity PostgreSQL tests covering concurrent setup, concurrent demotion, the last-admin guard, paging with wildcard escaping, and migration of existing installations.
  - The rebuilt verification stack: anonymous list and search returned data; anonymous writes and administration returned 401; repeated setup returned 409.
  - A fresh Compose project ran the full first-start flow: setup required, registration blocked, admin created with a refresh cookie, registration disabled and then enabled, a user promoted to moderator with the role applied live, demoting or deleting the last admin refused, and no email addresses in the Identity logs.
  - Bruno assertions were checked with equivalent `curl` calls; the Bruno CLI was not run. GitHub CI was not run.
- **Git operations:** none.
- **Human review:** pending.

## 2026-12-12 — Catalog review remediation and read capabilities

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator, implementation subagents and independent reviewers; the interrupted rate-limit draft's model was separately confirmed before completing this record).
- **Scope:** follow-up edits to the existing Catalog implementation, not authorship of the entire pre-existing service:
  - Catalog `service.py`, `writes.py`, `pipeline.py`, `jobs.py`, `versioning.py`, `silver.py`, `resolver.py`, `datasets.py`, `tokens.py`, `resolution.py`, `main.py`; new `read_models.py`, `synchronization.py`, `adapters/treeline.py` and adapter registration; additive migration `003_import_safety.sql`.
  - Catalog unit/gRPC/pipeline tests and new security, identity-correction, import-safety, published-read-model, Treeline and readiness regression files.
  - Compatible Catalog protobuf RPC additions and optional expected file-size presence; stricter required positive review revisions as a documented security correction.
  - Gateway Catalog routes/models/tests; new anonymous limiter and limiter tests; Gateway Dockerfile proxy-header setting and only its new rate-limit environment entries in Compose.
  - Five new Catalog Bruno read requests and revision input in the existing forbidden-review request.
  - Catalog README and documentation, Treeline fixture contract, review-follow-up tracker, ADR 0008 and decision index, architecture/development/roadmap, incremental legacy inventory mapping, and this provenance record.
- **Assistance:** implemented isolation of private observations and explicit version pins; complete revisioned moderation snapshots and owner-scoped promotion; authorized private profile reads; moderated identity corrections with fail-closed source-conflict protection; staged/atomic fenced import publication; stable source identity reconciliation, revision continuity and dataset evidence; checksum/progress corrections; malformed-token handling and deterministic hashes; published overview/facets/completeness/external-ID/diff APIs; streaming CSV fixture adapter; bounded local anonymous quotas. Independent review identified pinned list/search overlays and reimport reversal of approved identities; both were fixed with regressions. Real licence rights, legacy migration and unimplemented cross-domain consumers were not invented.
- **Validation:** repository-root `python -m pytest -q --tb=short` passed **601 tests, no skips**, in the existing `fp-catalog-test:latest` Python 3.12 image using disposable PostGIS `fp-catalog-pg`. The workspace mount was read-only; a disposable copy held protoc/test artifacts. Targeted limiter tests passed 19; an earlier targeted security run passed 23 and an earlier Catalog/Gateway run passed 343 before subsequent additions. `docker compose -f infra/compose.yaml config --quiet`, `git --no-pager diff --check`, shell syntax checks, Python AST checks and local Catalog documentation-link checks passed. Exact full-suite invocation and historical-result distinctions are recorded in `docs/catalog/testing.md`.
- **Validation gaps:** no GitHub CI, Bruno CLI, rebuilt full-Compose deployment, native large-dataset promotion benchmark, backup/restore or verified real legacy parity. Existing pytest-asyncio, Starlette/AnyIO and Pydantic warnings remain. Missing host pytest was addressed by using the existing test image, not presented as a passing host run. No dependencies were added or installed.
- **Rollout/compatibility:** apply migration `003_import_safety.sql` before updated services; schema marker `3` is required. Stop old workers and explicitly reconcile unsafe prior in-place imports. New publication requires verified source/dataset redistribution permission; actual Trefle permission remains false. Explicit versions are snapshot-only; live `mine` cannot be version-pinned; moderation clients must supply positive observed `expectedRevision`. Rate limits are local per process and do not establish trusted-proxy/distributed protection.
- **Git/deployment operations:** none. No branch, staging, commit, push, tag, release, production data mutation or deployment was performed. Pre-existing user changes and earlier Anthropic attribution are preserved.
- **Human review:** pending. The completed checks do not claim the outstanding acceptance gates are satisfied.

## 2026-12-12 — Shared health diagnostics infrastructure only

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol.
- **Scope:** new `packages/api-contracts/proto/health/v1/health.proto`; `packages/observability` source, shared tests and README; `scripts/generate_protos.py`; health generation/shared-package copy wiring in the Gateway, Identity, Farm and Catalog Dockerfiles; health generation/shared-source imports in those four services' test `conftest.py` files; this appended provenance entry. Existing user changes, including Catalog build wiring and Gateway proxy-header settings, were preserved and are not attributed to this increment.
- **Assistance:** implemented the agreed `farmplan.health.v1.DiagnosticsService.Check` contract and `DiagnosticHealth` API, concurrent 300 ms whole-callable checks, sanitized fixed reason codes, monotonic uptime/UTC reports, separate standard liveness/readiness, retained async standard Watch, cancellation propagation/sibling cleanup, and terminal shutdown publication. Service-specific checks and gateway/service adoption remain outside this increment. No implementation or gateway test file other than `conftest.py` was changed.
- **Validation:** Python 3.12 Docker validation used only the existing declared Identity/Gateway/Catalog development requirements. Targeted `python -m pytest -q packages/observability/tests` passed **25 tests**. Repository-root `python -m pytest -q` passed **626 tests, no skips**, with both database test URLs pointed at the isolated disposable PostGIS 16 container `farmplan-shared-health-test-db` (no published ports). The workspace was mounted read-only and generated bindings/test cache used tmpfs. An initial full-suite collection failure due to duplicate `test_health.py` module names was corrected by renaming only the new shared module to `test_diagnostic_health.py`; the subsequent full suite passed. Host Python lacked gRPC dependencies and was not claimed as a passing environment.
- **Exact final full-suite command:**

  ```sh
  docker run --rm --network container:farmplan-shared-health-test-db --mount type=bind,source=.,target=/workspace,readonly --tmpfs /workspace/.generated --tmpfs /workspace/.pytest_cache -w /workspace -e CATALOG_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres -e IDENTITY_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres --entrypoint python farmplan-shared-health-tests -m pytest -q
  ```

- **Build/configuration checks:** `docker build --progress=plain -f infra/docker/<name>.Dockerfile -t <test-image> .` succeeded for `api-gateway`, `identity-service`, `farm-service` and `catalog-service`. Each resulting image passed `docker run --rm --entrypoint python <test-image> -c ...` imports of `DiagnosticHealth`, `CheckResult`, `DiagnosticsServiceStub` and its domain bindings. `docker compose -f infra/compose.yaml config --quiet` and `git --no-pager diff --check` passed. The placeholder-only `dev-grpc-service.Dockerfile` needs no shared-package or generator changes because its implementation remains untouched.
- **Gaps:** no gateway/service diagnostic adoption, real service-specific readiness probes, full deployed-stack acceptance, GitHub CI, Bruno CLI or legacy parity claim. Existing pytest-asyncio, Starlette/AnyIO and Pydantic warnings remain. Async checks must cooperate with cancellation; blocking code cannot be forcibly terminated by asyncio timeouts.
- **Git/deployment operations:** none. No branches, commits, pushes or deployments; local test images and an isolated disposable test database only. Running application containers were not changed or restarted.
- **Human review:** pending.

## 2026-12-12 — Service readiness and public health diagnostics

- **AI-assisted:** yes.
- **Provider/model:** OpenAI GPT-6.1-Sol (coordinator, service implementation and shared-infrastructure agents, and independent reviewer).
- **Scope:** follow-up adoption of the shared infrastructure recorded above: new service-owned `health.py` probes and integration into Identity/Farm/Catalog `main.py`; service health regression/PostgreSQL tests and READMEs; Gateway `health_checks.py`, aggregation, public-contract/regression tests and README; Bruno health assertions; shared readiness Watch polling and regression tests; shared-package README; architecture, development, roadmap, Catalog operations and this provenance record. Earlier Catalog/Identity/admin implementation and other pre-existing user changes remain outside this attribution.
- **Assistance:** separated process liveness from live service-owned database/schema readiness; added bounded read-only probes without domain-record scans, missing-migration detection, Catalog schema marker `3`, monotonic uptime, UTC completion timestamps, component/RPC latency and explicit persistent/ephemeral storage mode. Preserved `services` statuses while adding sanitized public `details`, no-store responses, strict operational-field allowlisting and fail-closed handling of unavailable/old/malformed diagnostics. An independent review found stale standard readiness Watch streams; refcounted polling now refreshes active named streams every five seconds and is cancelled/reaped on last disconnect or terminal shutdown. No new dependencies, migrations, infrastructure products or cross-service SQL were introduced.
- **Validation:** final repository-root `python -m pytest -q` passed **715 tests, no skips**, in the existing Python 3.12 Docker test image with isolated disposable PostGIS 16. Tests cover real service-owned migrations/current-column failures, SQL/pool timeouts, JSON storage, loopback transport, live-but-unready services, sanitization, deadlines, cancellation, Watch failure/recovery and shutdown. Earlier targeted Gateway health/API validation passed **58 tests**; final shared Watch validation passed **32 tests**. Existing pytest-asyncio, Starlette/AnyIO and Pydantic warnings remain.
- **Exact final full-suite command:**

  ```sh
  docker run --rm --network container:farmplan-health-final-db --mount type=bind,source=.,target=/workspace,readonly --tmpfs /workspace/.generated --tmpfs /workspace/.pytest_cache -w /workspace -e CATALOG_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres -e IDENTITY_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres --entrypoint python farmplan-shared-health-tests -m pytest -q
  ```

  The disposable database was created using `docker run -d --name farmplan-health-final-db -e POSTGRES_HOST_AUTH_METHOD=trust postgis/postgis:16-3.4`, without published ports, and removed after validation. The checkout mount was read-only; generated bindings and pytest cache used tmpfs. Host Python was not used as a passing test environment.
- **Build/configuration checks:** rebuilt all four final images with `docker build -f infra/docker/<name>.Dockerfile -t <test-image> .` for Gateway, Identity, Farm and Catalog, including after the Watch fix. Generated/domain/shared imports passed in all four images. Compose configuration and diff whitespace checks passed; affected documentation links were checked locally.
- **Rollout and gaps:** rebuild Gateway, Identity, Farm and Catalog together. Old domain images without the additive diagnostics RPC yield `diagnostics_unsupported`, not a false ready result. Planning, Analysis and Media remain process-only placeholders. Full deployed-Compose acceptance, Bruno CLI, GitHub CI, worker progress monitoring and legacy parity are not claimed. Current running application containers were not restarted or changed; no branches, commits, pushes, tags, releases or deployments were performed.
- **Human review:** pending; passing tests/builds do not establish the outstanding acceptance gates.

## 2026-12-17 — Weather archive (Farm outbox → Analysis)

- **AI-assisted:** yes.
- **Provider/model:** Anthropic Claude Opus 5.5 (`claude-opus-5-5`), including a web-fetch subagent of the same model used to read the Bright Sky response.
- **Scope:**
  - Analysis: `packages/api-contracts/proto/analysis/v1/analysis.proto`, all of `services/analysis-service/` (migration, source, tests, README), `infra/docker/analysis-service.Dockerfile` and `scripts/init_analysis_db.sh`.
  - Farm: `location.py`, `outbox_relay.py`, `caller_context.py`, migration `003_farm_location_outbox.sql`, and edits to `geometry.py`, `main.py`, `fields.py` and `health.py`.
  - Farm tests: `test_farm_location_outbox.py`, plus adjustments to `test_field_service.py`, `test_farm_health.py` and `conftest.py`.
  - Infrastructure: `infra/compose.yaml`, `infra/docker/farm-service.Dockerfile`, `.env.example`, the CI workflow and `scripts/test_sql_migrations.py`.
  - Documentation: ADR 0010 and its index, architecture, roadmap, development, legacy parity (LEG-16), the documentation index, the Farm README and this record.
- **Assistance:** inspected the Bright Sky OpenAPI and live responses, designed the grid deduplication and monthly aggregation, and implemented the Farm transactional outbox and relay, the Analysis service and worker, the tests and the documentation.
- **Validation:**
  - `python -m pytest -q` passed 751 tests with no skips, run in a Python 3.12 container with the CI requirements and a disposable PostGIS 16 database (`CATALOG_TEST_DATABASE_URL`).
  - `docker compose -f infra/compose.yaml config --quiet` passed.
  - An isolated live Compose run against the Bright Sky API passed (see `docs/development.md`).
  - `git --no-pager diff --check` passed.
- **Gaps:** GitHub CI has not run, and there is no Gateway route or Bruno request for weather reads.
- **Human review:** pending.

## 2026-12-17 — Field hardiness zone (coords.zone)

- **AI-assisted:** yes.
- **Provider/model:** Anthropic Claude Opus 5.5 (`claude-opus-5-5`).
- **Scope:**
  - Analysis: the `GetHardinessZone` RPC in `analysis.proto`, `coordszone.py`, the hardiness parts of `service.py`, `repository.py`, `config.py`, `grid.py` and `health.py`, migration `002_hardiness_zone.sql`, and `test_analysis_hardiness.py`.
  - Farm: the Field hardiness logic in `location.py`, `fields.py` and `outbox_relay.py` (write-back, quota deferral, backfill), `test_farm_field_hardiness.py`, and adjustments to `test_farm_location_outbox.py` and `test_field_service.py`.
  - Gateway: the `FieldResponse` properties and the new test in `test_fields.py`.
  - Configuration: Compose and `.env.example`; `WEATHER_ALLOWED_SERVICES` was renamed to `ANALYSIS_ALLOWED_SERVICES`.
  - Documentation: ADR 0011, the Analysis and Farm READMEs, architecture, roadmap, development and legacy parity.
- **Assistance:** inspected the coords.zone API, pricing and terms (free tiers only, no paid calls), designed the per-cell cache and quota handling, and implemented and tested the end-to-end flow.
- **Validation:**
  - `python -m pytest -q` passed 766 tests with no skips (Python 3.12 container, disposable PostGIS 16).
  - `docker compose -f infra/compose.yaml config --quiet` passed.
  - An isolated live Compose run against coords.zone passed, using 2 provider lookups.
- **Gaps:** GitHub CI has not run. LEG-09/LEG-10 GeoTIFF parity is not provided.
- **Human review:** pending.

## 2026-12-17 — Catalog dataset uploads for the GUI import

- **Model:** Anthropic Claude Opus 5.5
- **Scope:**
  - Contract: `ListDataSources` and client-streaming `UploadDatasetFile` in `catalog/v1/catalog.proto` (additive).
  - Catalog: `uploads.py`, upload configuration in `config.py`, `uploads/` path resolution in `pipeline.py`, `ResourceExhausted` in `errors.py`, both RPCs in `service.py`, and `tests/test_uploads.py`.
  - Gateway: `GET /catalog/data-sources` and streamed `PUT /catalog/uploads` in `routes/v1/catalog.py`, new tests and the live end-to-end upload test in `tests/test_catalog.py`.
  - Configuration: `catalog_uploads` volume and upload variables in Compose, `.env.example` and the Catalog Dockerfile.
  - Documentation: ADR 0012, Catalog API, pipeline and operations, two Bruno requests.
- **Assistance:** analysed the catalog editor design (`Import data`, `Data sources`, `Import history`), designed the Catalog-owned upload boundary and implemented and tested it.
- **Validation:**
  - `python -m pytest -q` (repository root, Python 3.12 venv, disposable PostGIS 16 for Catalog/Farm/Analysis) passed 783 tests with no skips.
  - `docker compose -f infra/compose.yaml config --quiet` passed; `git diff --check` passed.
- **Gaps:** GitHub CI has not run. No live Compose run with a real ~1 GB Trefle upload; Bruno requests not executed. Upload retention/cleanup is not implemented.
- **Human review:** pending.

For commits containing Claude Opus 5.5 assistance, use `AI-Assisted: yes`, `AI-Model: Anthropic Claude Opus 5.5`, and `Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>`.

For commits containing this model's assistance, use `AI-Assisted: yes`, `AI-Model: OpenAI GPT-6.1-Sol`, and `Co-authored-by: OpenAI GPT-6.1-Sol <openai-gpt-6.1-sol@contributors.invalid>`. The non-deliverable address identifies the model for provenance; it is not a verified provider account.
