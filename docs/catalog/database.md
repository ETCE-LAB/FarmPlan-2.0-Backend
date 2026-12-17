# Catalog database

[Catalog overview](README.md) · [Pipeline](pipeline.md) · [ADR 0007](../decisions/0007-catalog-database-and-internal-caller-context.md)

The Catalog Service uses its own database (`farmplan_catalog`) and login role (`farmplan_catalog`) on the shared PostgreSQL instance. `scripts/init_catalog_db.sh` creates both idempotently, revokes `PUBLIC` access, and enables `pg_trgm`. No other service reads or writes these tables.

Migrations live in `services/catalog-service/migrations/` and are **repeatable**: the repository runner applies all files in filename order in one transaction, and every statement can be re-run (`IF NOT EXISTS`, upserts). Migration `002_reference_data.sql` is generated from the property registry by `python -m farmplan_catalog.properties --emit-sql`. A unit test checks that the registry and the migration stay in sync.

Migration `003_import_safety.sql` adds job-local staging, observation-dataset evidence, revision/job indexes, statement-level Silver/source/evidence locking and schema marker `3`. It is additive and repeatable; no historical rows or volumes are deleted. Apply it before updated code; readiness fails closed on an older marker. See [ADR 0008](../decisions/0008-catalog-publication-safety.md) for lock order and upgrade constraints.

Migration `004_publication_progress.sql` adds a per-claim opaque token and independently committed operational observations in `catalog_job_progress`, and sets required schema marker `4`. These observations never grant lease authority or record committed catalog writes. The table deliberately has no foreign key to the fenced job row, avoiding a key-share lock deadlock. Status/list reads overlay only a matching running claim; terminal/reclaimed observations are ignored. Apply all migrations before updated code. Observation retention/cleanup remains open; see [progress semantics](pipeline.md#externally-visible-publication-progress).

## Mapping from the Draw.io model

The user decision was "Draw.io diagram as gold core, UUID keys". The diagram entities are kept with their column names; the extensions needed for provenance, versioning, and moderation are added around them.

| Draw.io entity | Implementation | Deviation and reason |
| --- | --- | --- |
| `plant` | `plant` (current resolved head) and `plant_version` (published snapshots) | `plant_id` is `UUID` instead of `INT`: ids are generated in several processes, never reveal row counts, and stay stable across re-imports. All diagram columns (`opt_min_temp_c` … `hardiness_zone`) exist with the same names. Additional typed columns hold the filterable registry properties (light, humidity, nutrients, height, edibility, syntropic attributes). |
| `user_contribution` (site/soil upload) | `user_contribution` | `user_id` is the Identity UUID instead of `INT`. `file_path` only holds an opaque storage reference (`media:<id>`), never a filesystem path. Review status, visibility, revision, and reviewer columns were added. |
| (not in diagram) | `plant_contribution` | Plant data contributions (`new_plant`, `add_property`, `correction`). See [contributions](contributions.md). |
| (not in diagram) | Bronze, observation, version, job, and outbox tables | Required by the brief: provenance, revisions, immutable versions, resumable jobs, and transactional events. |

`NULL` always means *unknown*. The schema has no default values for domain attributes, and the adapter rejects known placeholders such as zero heights (`zero_placeholder`).

## Tables

| Layer | Table | Purpose |
| --- | --- | --- |
| Sources | `data_source` | Source registry with conflict-resolution priority, licence, attribution, `redistribution_allowed` |
| Sources | `plant_property` | Property registry: code, category, value type, canonical unit, bounds, filterable flag, typed column |
| Bronze | `dataset` | One row per registered dataset version: source, adapter, files (relative paths, sizes, SHA-256), licence |
| Bronze | `raw_record` | Original JSON per record and role (`summary`/`detail`), checksum, position. Unique per dataset, role, and external id |
| Jobs | `catalog_job`, `catalog_job_failure` | Job queue with fenced lease/attempt, checkpoint, progress, statistics; per-record failure reports |
| Operations | `catalog_job_progress` | Independently visible, claim-scoped publication phase, processed counters and worker heartbeat; not a checkpoint or lease |
| Staging | `catalog_import_stage` | Normalized documents isolated by job, promoted only in the final atomic publication transaction |
| Evidence | `catalog_observation_dataset` | Additional successful dataset/job evidence without rewriting original observation provenance/revisions |
| Silver | `taxon` | Family and genus |
| Silver | `plant` | Canonical identity, ownership, visibility, review status, current resolved profile (`profile` JSONB plus typed columns), `profile_hash`, `needs_resolution` |
| Silver | `plant_name` | Scientific names, synonyms, and common names (language, source) |
| Silver | `plant_external_id` | External references (Trefle ids, POWO, IPNI, GBIF, …) |
| Silver | `plant_distribution` | Native and introduced regions (TDWG codes) |
| Silver | `plant_property_observation` | One value of one property for one plant from one source at one time; `revision`, `superseded_at`, `status`, `quality`, `original_value`, `dataset_id`, `contribution_id`, `owner_id` |
| Gold | `catalog_version` | Version sequence, label (`v1`, `v2`, …), status (`building`/`published`/`failed`/`retired`), statistics |
| Gold | `plant_version` | SCD2 rows: visible in every version with `valid_from_seq <= seq < valid_to_seq` (`NULL` = still current). Typed columns, `available_properties`, `sources`, `native_region_codes`, `search_vector`, `search_names`, `name_sort` |
| Contributions | `plant_contribution`, `user_contribution` | Ownership, visibility, moderation state, revision for optimistic concurrency |
| Events | `catalog_outbox` | Domain events written in the same transaction as the change |

### Why SCD2 instead of copying every version

A full copy of 50,000 profiles per version would add about 280 MB each time. With validity ranges, an unchanged plant keeps a single row; publishing only closes changed rows and inserts new ones. Historical reads add `valid_from_seq <= $seq AND (valid_to_seq IS NULL OR valid_to_seq > $seq)`. Reads of the latest version use the partial predicate `valid_to_seq IS NULL`, which matches the partial indexes. Retention deletes rows whose validity ended before the oldest kept version.

## Indexes

| Index | Type | Used by |
| --- | --- | --- |
| `plant_version_current_sort_idx` | partial B-tree `(name_sort, plant_id) WHERE valid_to_seq IS NULL` | Default listing and keyset pagination |
| `plant_version_sort_idx` | B-tree `(name_sort, plant_id)` | Historical version listing |
| `plant_version_current_id_idx` | partial B-tree | Get and batch get by id |
| `plant_version_validity_idx` | GiST on `int8range(valid_from_seq, valid_to_seq)` | Historical lookups |
| `plant_version_search_idx` | GIN `tsvector` (`simple` configuration) | Full-text search |
| `plant_version_names_trgm_idx` | GIN `gin_trgm_ops` on `search_names` | Typo-tolerant search (`<%`, `word_similarity`) |
| `plant_version_sort_prefix_idx` | B-tree `text_pattern_ops` | Prefix search |
| `plant_version_family_idx`, `_genus_idx` | B-tree `(lower(x), name_sort, plant_id)` | Taxonomy filters with sorted pages |
| `plant_version_available_idx`, `_sources_idx`, `_regions_idx` | GIN on arrays | `hasProperty`/`missingProperty`, source, and region filters |
| `plant_version_max_height_idx`, `_avg_height_idx`, `_light_idx`, `_min_temp_idx`, `_nitrogen_idx`, `_habit_idx` | partial B-tree `WHERE col IS NOT NULL` | Range and value filters; unknown values are never indexed |
| `plant_version_ph_range_idx` | GiST on `numrange(abs_min_ph, abs_max_ph)` | pH range overlap |
| `plant_version_edible_idx` | partial B-tree `(name_sort, plant_id) WHERE edible` | Edible filter with sorted pages |
| `plant_name_trgm_idx` | GIN trigram | Name lookups in Silver |
| `observation_current_idx` | unique partial | One current revision per plant, property, source, and owner/contribution |
| `catalog_job_active_dataset_idx`, `catalog_job_active_reindex_idx` | unique partial | Duplicate-job protection |
| `plant_canonical_key_idx` | unique partial `WHERE origin <> 'user'` | Duplicate detection for shared plants |

The query plans measured on the 50,000-plant dataset are in [testing](testing.md#query-benchmarks).
