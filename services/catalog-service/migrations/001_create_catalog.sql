-- Catalog Service schema (owned exclusively by the Catalog Service).
-- Repeatable: every statement can be rerun against an existing database, matching the
-- repository's migration runner (all files, filename order, one transaction).
--
-- Layers:
--   Bronze  dataset, raw_record                        original source records + checksums
--   Silver  plant, taxon, plant_name, plant_external_id, plant_distribution,
--           plant_property_observation                  normalized, provenance, revisions
--   Gold    catalog_version, plant_version              immutable, indexed published snapshots
-- See docs/catalog/database.md for the Draw.io mapping and design rationale.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS catalog_schema_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---------------------------------------------------------------- Sources
CREATE TABLE IF NOT EXISTS data_source (
    source_id UUID PRIMARY KEY,
    code TEXT NOT NULL UNIQUE CHECK (code ~ '^[a-z][a-z0-9_-]{1,39}$'),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('external_dataset', 'official', 'community', 'user', 'system')),
    priority INTEGER NOT NULL DEFAULT 0,
    license TEXT,
    license_url TEXT,
    attribution TEXT,
    homepage_url TEXT,
    redistribution_allowed BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS plant_property (
    property_code TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    value_type TEXT NOT NULL CHECK (value_type IN ('number', 'integer', 'text', 'boolean', 'text_list', 'month_list')),
    unit TEXT,
    description TEXT NOT NULL,
    min_value NUMERIC,
    max_value NUMERIC,
    allowed_values TEXT[] NOT NULL DEFAULT '{}',
    filterable BOOLEAN NOT NULL DEFAULT false,
    diagram_column BOOLEAN NOT NULL DEFAULT false,
    sort_order INTEGER NOT NULL DEFAULT 0
);

-- ---------------------------------------------------------------- Bronze
CREATE TABLE IF NOT EXISTS dataset (
    dataset_id UUID PRIMARY KEY,
    source_id UUID NOT NULL REFERENCES data_source(source_id),
    adapter TEXT NOT NULL,
    name TEXT NOT NULL,
    version_label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'registered'
        CHECK (status IN ('registered', 'validated', 'imported', 'failed', 'retired')),
    files JSONB NOT NULL CHECK (jsonb_typeof(files) = 'array'),
    checksum TEXT,
    record_counts JSONB NOT NULL DEFAULT '{}',
    license TEXT,
    license_url TEXT,
    attribution TEXT,
    redistribution_allowed BOOLEAN NOT NULL DEFAULT false,
    registered_by UUID,
    registered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    validated_at TIMESTAMPTZ,
    UNIQUE (source_id, version_label)
);

CREATE TABLE IF NOT EXISTS raw_record (
    raw_record_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id UUID NOT NULL REFERENCES dataset(dataset_id),
    record_role TEXT NOT NULL,
    external_id TEXT NOT NULL,
    link_key TEXT,
    position INTEGER NOT NULL,
    record_hash TEXT NOT NULL,
    payload JSONB NOT NULL,
    job_id UUID,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (dataset_id, record_role, external_id)
);
CREATE INDEX IF NOT EXISTS raw_record_link_idx ON raw_record (dataset_id, record_role, link_key);

-- ---------------------------------------------------------------- Jobs
CREATE TABLE IF NOT EXISTS catalog_job (
    job_id UUID PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('import', 'reprocess', 'reindex')),
    dataset_id UUID REFERENCES dataset(dataset_id),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    stage TEXT NOT NULL DEFAULT 'queued',
    options JSONB NOT NULL DEFAULT '{}',
    checkpoint JSONB NOT NULL DEFAULT '{}',
    progress JSONB NOT NULL DEFAULT '{}',
    cancel_requested BOOLEAN NOT NULL DEFAULT false,
    attempt INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    requested_by UUID,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    catalog_version_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- At most one active job per dataset and one active reindex: protects against
-- concurrent duplicate imports even with many service/worker replicas.
CREATE UNIQUE INDEX IF NOT EXISTS catalog_job_active_dataset_idx
    ON catalog_job (dataset_id) WHERE status IN ('queued', 'running') AND dataset_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS catalog_job_active_reindex_idx
    ON catalog_job (kind) WHERE status IN ('queued', 'running') AND kind = 'reindex';
CREATE INDEX IF NOT EXISTS catalog_job_queue_idx ON catalog_job (created_at, job_id) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS catalog_job_list_idx ON catalog_job (created_at DESC, job_id DESC);

CREATE TABLE IF NOT EXISTS catalog_job_failure (
    failure_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES catalog_job(job_id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    external_id TEXT,
    reason_code TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS catalog_job_failure_job_idx ON catalog_job_failure (job_id, failure_id);

-- ---------------------------------------------------------------- Silver
CREATE TABLE IF NOT EXISTS taxon (
    taxon_id UUID PRIMARY KEY,
    rank TEXT NOT NULL CHECK (rank IN ('family', 'genus')),
    name TEXT NOT NULL,
    common_name TEXT,
    parent_id UUID REFERENCES taxon(taxon_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (rank, name)
);

-- Draw.io `plant`: canonical plant identity and its current resolved profile (head).
-- The diagram columns (opt_min_temp_c ... hardiness_zone) are kept with their names;
-- plant_id is a UUID instead of INT (documented deviation). Additional typed columns
-- mirror filterable registry properties. NULL always means "unknown".
CREATE TABLE IF NOT EXISTS plant (
    plant_id UUID PRIMARY KEY,
    common_name TEXT,
    scientific_name TEXT NOT NULL CHECK (length(scientific_name) BETWEEN 1 AND 300),
    opt_min_temp_c NUMERIC,
    opt_max_temp_c NUMERIC,
    abs_min_temp_c NUMERIC,
    abs_max_temp_c NUMERIC,
    opt_min_rainfall_mm INTEGER,
    opt_max_rainfall_mm INTEGER,
    abs_min_rainfall_mm INTEGER,
    abs_max_rainfall_mm INTEGER,
    opt_min_ph NUMERIC,
    opt_max_ph NUMERIC,
    abs_min_ph NUMERIC,
    abs_max_ph NUMERIC,
    soil_texture TEXT,
    soil_drainage TEXT,
    soil_salinity TEXT,
    min_sunlight_hours NUMERIC,
    max_sunlight_hours NUMERIC,
    crop_cycle_min_days INTEGER,
    crop_cycle_max_days INTEGER,
    growth_months SMALLINT[],
    fruit_months SMALLINT[],
    avg_height_cm NUMERIC,
    area_m2 NUMERIC,
    hardiness_zone TEXT,
    -- Extension: filterable registry properties.
    light_index INTEGER,
    atmospheric_humidity_index INTEGER,
    soil_humidity_index INTEGER,
    soil_nutrient_index INTEGER,
    soil_salinity_index INTEGER,
    frost_tolerance TEXT,
    max_height_cm NUMERIC,
    max_width_cm NUMERIC,
    min_root_depth_cm NUMERIC,
    growth_rate TEXT,
    growth_habit TEXT,
    duration TEXT[],
    days_to_harvest INTEGER,
    stratum TEXT,
    succession_stage TEXT,
    shade_tolerance TEXT,
    nitrogen_fixation TEXT,
    edible BOOLEAN,
    edible_parts TEXT[],
    vegetable BOOLEAN,
    calories_per_kg NUMERIC,
    -- Extension: identity, taxonomy, ownership and lifecycle.
    canonical_key TEXT NOT NULL,
    family TEXT,
    family_common_name TEXT,
    genus TEXT,
    family_id UUID REFERENCES taxon(taxon_id),
    genus_id UUID REFERENCES taxon(taxon_id),
    rank TEXT,
    author TEXT,
    publication_year SMALLINT CHECK (publication_year BETWEEN 1500 AND 2100),
    bibliography TEXT,
    origin TEXT NOT NULL CHECK (origin IN ('imported', 'official', 'user')),
    owner_id UUID,
    visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'private')),
    review_status TEXT NOT NULL DEFAULT 'not_required'
        CHECK (review_status IN ('not_required', 'pending', 'verified', 'rejected')),
    lifecycle_status TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle_status IN ('active', 'deleted')),
    profile JSONB NOT NULL DEFAULT '{}',
    profile_hash TEXT,
    needs_resolution BOOLEAN NOT NULL DEFAULT true,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ,
    CHECK (origin <> 'user' OR owner_id IS NOT NULL)
);
-- Duplicate detection: one shared (non-user) plant per canonical scientific name.
CREATE UNIQUE INDEX IF NOT EXISTS plant_canonical_key_idx ON plant (canonical_key) WHERE origin <> 'user';
CREATE INDEX IF NOT EXISTS plant_owner_idx ON plant (owner_id, canonical_key, plant_id) WHERE owner_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS plant_needs_resolution_idx ON plant (plant_id) WHERE needs_resolution;

CREATE TABLE IF NOT EXISTS plant_name (
    plant_name_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plant_id UUID NOT NULL REFERENCES plant(plant_id),
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('scientific', 'common', 'synonym')),
    language TEXT NOT NULL DEFAULT '',
    author TEXT,
    source_id UUID NOT NULL REFERENCES data_source(source_id),
    -- Source record that supplied the name (re-imports retract only their own names).
    record_ref TEXT NOT NULL DEFAULT '',
    external_id TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retracted')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    retracted_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS plant_name_unique_idx ON plant_name (plant_id, kind, name_key, language, source_id, record_ref);
CREATE INDEX IF NOT EXISTS plant_name_record_idx ON plant_name (source_id, record_ref);
CREATE INDEX IF NOT EXISTS plant_name_plant_idx ON plant_name (plant_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS plant_name_trgm_idx ON plant_name USING gin (name_key gin_trgm_ops) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS plant_external_id (
    source_id UUID NOT NULL REFERENCES data_source(source_id),
    id_type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    plant_id UUID NOT NULL REFERENCES plant(plant_id),
    dataset_id UUID REFERENCES dataset(dataset_id),
    url TEXT,
    citation TEXT,
    license TEXT,
    license_url TEXT,
    last_update TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, id_type, external_id, plant_id)
);
CREATE INDEX IF NOT EXISTS plant_external_id_plant_idx ON plant_external_id (plant_id);
CREATE INDEX IF NOT EXISTS plant_external_id_lookup_idx ON plant_external_id (id_type, external_id);

CREATE TABLE IF NOT EXISTS plant_distribution (
    plant_id UUID NOT NULL REFERENCES plant(plant_id),
    source_id UUID NOT NULL REFERENCES data_source(source_id),
    region TEXT NOT NULL,
    region_code TEXT NOT NULL DEFAULT '',
    establishment TEXT NOT NULL CHECK (establishment IN ('native', 'introduced', 'doubtful', 'absent', 'extinct')),
    record_ref TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plant_id, source_id, record_ref, establishment, region_code, region)
);
CREATE INDEX IF NOT EXISTS plant_distribution_record_idx ON plant_distribution (source_id, record_ref);

-- Four-dimensional observations: plant x property x source x time (revisions).
-- Source values are never updated in place: a changed value supersedes the previous
-- revision (superseded_at) and is inserted as a new row.
CREATE TABLE IF NOT EXISTS plant_property_observation (
    observation_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plant_id UUID NOT NULL REFERENCES plant(plant_id),
    property_code TEXT NOT NULL REFERENCES plant_property(property_code),
    source_id UUID NOT NULL REFERENCES data_source(source_id),
    dataset_id UUID REFERENCES dataset(dataset_id),
    contribution_id UUID,
    owner_id UUID,
    external_id TEXT NOT NULL DEFAULT '',
    value JSONB NOT NULL,
    unit TEXT,
    original JSONB,
    quality SMALLINT CHECK (quality BETWEEN 0 AND 100),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'pending', 'private', 'rejected', 'retracted')),
    revision INTEGER NOT NULL DEFAULT 1,
    valid_from DATE,
    valid_to DATE,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    superseded_at TIMESTAMPTZ,
    job_id UUID,
    CHECK (valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from)
);
CREATE UNIQUE INDEX IF NOT EXISTS observation_current_idx ON plant_property_observation
    (plant_id, property_code, source_id, external_id, COALESCE(contribution_id, '00000000-0000-0000-0000-000000000000'::uuid))
    WHERE superseded_at IS NULL;
CREATE INDEX IF NOT EXISTS observation_history_idx ON plant_property_observation
    (plant_id, recorded_at DESC, observation_id DESC);
CREATE INDEX IF NOT EXISTS observation_record_idx ON plant_property_observation (source_id, external_id)
    WHERE superseded_at IS NULL;
CREATE INDEX IF NOT EXISTS observation_contribution_idx ON plant_property_observation (contribution_id)
    WHERE contribution_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS observation_owner_idx ON plant_property_observation (owner_id, plant_id)
    WHERE owner_id IS NOT NULL AND superseded_at IS NULL;

-- ---------------------------------------------------------------- Gold
CREATE TABLE IF NOT EXISTS catalog_version (
    catalog_version_id UUID PRIMARY KEY,
    seq BIGINT NOT NULL UNIQUE CHECK (seq > 0),
    label TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('building', 'published', 'failed', 'retired')),
    snapshot_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ,
    retired_at TIMESTAMPTZ,
    job_id UUID,
    created_by UUID,
    dataset_ids UUID[] NOT NULL DEFAULT '{}',
    plant_count BIGINT NOT NULL DEFAULT 0,
    changed_count BIGINT NOT NULL DEFAULT 0,
    removed_count BIGINT NOT NULL DEFAULT 0,
    stats JSONB NOT NULL DEFAULT '{}',
    notes TEXT
);
CREATE INDEX IF NOT EXISTS catalog_version_published_idx ON catalog_version (seq DESC) WHERE status = 'published';

-- Immutable published snapshots without full duplication: a row is visible in every
-- version seq with valid_from_seq <= seq < valid_to_seq (NULL = still current).
-- Building a version closes changed/removed rows and inserts new ones; rows are never
-- modified otherwise (search columns may be rebuilt deterministically by reindex).
CREATE TABLE IF NOT EXISTS plant_version (
    plant_id UUID NOT NULL REFERENCES plant(plant_id),
    valid_from_seq BIGINT NOT NULL,
    valid_to_seq BIGINT,
    profile_hash TEXT NOT NULL,
    scientific_name TEXT NOT NULL,
    name_sort TEXT NOT NULL,
    common_name TEXT,
    family TEXT,
    genus TEXT,
    rank TEXT,
    origin TEXT NOT NULL,
    opt_min_temp_c NUMERIC,
    opt_max_temp_c NUMERIC,
    abs_min_temp_c NUMERIC,
    abs_max_temp_c NUMERIC,
    opt_min_rainfall_mm INTEGER,
    opt_max_rainfall_mm INTEGER,
    abs_min_rainfall_mm INTEGER,
    abs_max_rainfall_mm INTEGER,
    opt_min_ph NUMERIC,
    opt_max_ph NUMERIC,
    abs_min_ph NUMERIC,
    abs_max_ph NUMERIC,
    soil_texture TEXT,
    soil_drainage TEXT,
    soil_salinity TEXT,
    min_sunlight_hours NUMERIC,
    max_sunlight_hours NUMERIC,
    hardiness_zone TEXT,
    light_index INTEGER,
    atmospheric_humidity_index INTEGER,
    soil_humidity_index INTEGER,
    soil_nutrient_index INTEGER,
    soil_salinity_index INTEGER,
    frost_tolerance TEXT,
    avg_height_cm NUMERIC,
    max_height_cm NUMERIC,
    max_width_cm NUMERIC,
    min_root_depth_cm NUMERIC,
    growth_rate TEXT,
    growth_habit TEXT,
    duration TEXT[],
    crop_cycle_min_days INTEGER,
    crop_cycle_max_days INTEGER,
    days_to_harvest INTEGER,
    growth_months SMALLINT[],
    fruit_months SMALLINT[],
    area_m2 NUMERIC,
    stratum TEXT,
    succession_stage TEXT,
    shade_tolerance TEXT,
    nitrogen_fixation TEXT,
    edible BOOLEAN,
    edible_parts TEXT[],
    vegetable BOOLEAN,
    calories_per_kg NUMERIC,
    available_properties TEXT[] NOT NULL,
    source_codes TEXT[] NOT NULL,
    native_region_codes TEXT[] NOT NULL DEFAULT '{}',
    search_names TEXT NOT NULL,
    search_vector TSVECTOR NOT NULL,
    profile JSONB NOT NULL,
    PRIMARY KEY (plant_id, valid_from_seq),
    CHECK (valid_to_seq IS NULL OR valid_to_seq > valid_from_seq)
);
-- Sorted keyset pagination (B-tree; partial index for the current version).
CREATE INDEX IF NOT EXISTS plant_version_sort_idx ON plant_version (name_sort, plant_id) INCLUDE (valid_from_seq, valid_to_seq);
CREATE INDEX IF NOT EXISTS plant_version_current_sort_idx ON plant_version (name_sort, plant_id) WHERE valid_to_seq IS NULL;
CREATE INDEX IF NOT EXISTS plant_version_current_id_idx ON plant_version (plant_id) WHERE valid_to_seq IS NULL;
-- Version visibility as a range (GiST) for historical lookups.
CREATE INDEX IF NOT EXISTS plant_version_validity_idx ON plant_version USING gist (int8range(valid_from_seq, valid_to_seq, '[)'));
-- Search: full text (GIN), typo-tolerant trigram (GIN) and prefix on the sort key.
CREATE INDEX IF NOT EXISTS plant_version_search_idx ON plant_version USING gin (search_vector);
CREATE INDEX IF NOT EXISTS plant_version_names_trgm_idx ON plant_version USING gin (search_names gin_trgm_ops);
CREATE INDEX IF NOT EXISTS plant_version_sort_prefix_idx ON plant_version (name_sort text_pattern_ops);
-- Taxonomic, availability, source and region filters.
CREATE INDEX IF NOT EXISTS plant_version_family_idx ON plant_version (lower(family), name_sort, plant_id);
CREATE INDEX IF NOT EXISTS plant_version_genus_idx ON plant_version (lower(genus), name_sort, plant_id);
CREATE INDEX IF NOT EXISTS plant_version_available_idx ON plant_version USING gin (available_properties);
CREATE INDEX IF NOT EXISTS plant_version_sources_idx ON plant_version USING gin (source_codes);
CREATE INDEX IF NOT EXISTS plant_version_regions_idx ON plant_version USING gin (native_region_codes);
-- Numeric/environmental range filters (partial: unknown values are never indexed).
CREATE INDEX IF NOT EXISTS plant_version_max_height_idx ON plant_version (max_height_cm) WHERE max_height_cm IS NOT NULL;
CREATE INDEX IF NOT EXISTS plant_version_avg_height_idx ON plant_version (avg_height_cm) WHERE avg_height_cm IS NOT NULL;
CREATE INDEX IF NOT EXISTS plant_version_light_idx ON plant_version (light_index) WHERE light_index IS NOT NULL;
CREATE INDEX IF NOT EXISTS plant_version_min_temp_idx ON plant_version (abs_min_temp_c) WHERE abs_min_temp_c IS NOT NULL;
CREATE INDEX IF NOT EXISTS plant_version_ph_range_idx ON plant_version USING gist (numrange(abs_min_ph, abs_max_ph, '[]'))
    WHERE abs_min_ph IS NOT NULL AND abs_max_ph IS NOT NULL AND abs_min_ph <= abs_max_ph;
CREATE INDEX IF NOT EXISTS plant_version_edible_idx ON plant_version (name_sort, plant_id) WHERE edible;
CREATE INDEX IF NOT EXISTS plant_version_nitrogen_idx ON plant_version (nitrogen_fixation) WHERE nitrogen_fixation IS NOT NULL;
CREATE INDEX IF NOT EXISTS plant_version_habit_idx ON plant_version (lower(growth_habit)) WHERE growth_habit IS NOT NULL;

-- Derived search representations: deterministic functions of the published profile,
-- shared by version builds and the search reindex job.
CREATE OR REPLACE FUNCTION catalog_search_names(profile JSONB, scientific_name TEXT) RETURNS TEXT
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT left(lower(concat_ws(' | ', scientific_name, (
        SELECT string_agg(DISTINCT n->>'name', ' | ')
        FROM jsonb_array_elements(COALESCE(profile->'names', '[]'::jsonb)) AS n
        WHERE n->>'kind' IN ('common', 'synonym', 'scientific')))), 20000)
$$;

CREATE OR REPLACE FUNCTION catalog_search_vector(profile JSONB, scientific_name TEXT, family TEXT, genus TEXT) RETURNS TSVECTOR
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT setweight(to_tsvector('simple', COALESCE(scientific_name, '')), 'A')
        || setweight(to_tsvector('simple', COALESCE((
            SELECT string_agg(n->>'name', ' ') FROM jsonb_array_elements(COALESCE(profile->'names', '[]'::jsonb)) AS n
            WHERE n->>'kind' = 'common'), '')), 'B')
        || setweight(to_tsvector('simple', left(COALESCE((
            SELECT string_agg(n->>'name', ' ') FROM jsonb_array_elements(COALESCE(profile->'names', '[]'::jsonb)) AS n
            WHERE n->>'kind' IN ('synonym', 'scientific')), ''), 200000)), 'C')
        || setweight(to_tsvector('simple', COALESCE(family, '') || ' ' || COALESCE(genus, '')), 'D')
$$;

-- ---------------------------------------------------------------- Contributions
CREATE TABLE IF NOT EXISTS plant_contribution (
    contribution_id UUID PRIMARY KEY,
    owner_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('new_plant', 'add_property', 'correction')),
    plant_id UUID REFERENCES plant(plant_id),
    visibility TEXT NOT NULL CHECK (visibility IN ('private', 'public')),
    status TEXT NOT NULL CHECK (status IN ('private', 'pending', 'approved', 'rejected', 'withdrawn')),
    payload JSONB NOT NULL,
    review_note TEXT,
    reviewed_by UUID,
    reviewed_at TIMESTAMPTZ,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((visibility = 'private') = (status = 'private') OR status = 'withdrawn')
);
CREATE INDEX IF NOT EXISTS plant_contribution_owner_idx ON plant_contribution (owner_id, created_at DESC, contribution_id DESC);
CREATE INDEX IF NOT EXISTS plant_contribution_status_idx ON plant_contribution (status, created_at DESC, contribution_id DESC);
CREATE INDEX IF NOT EXISTS plant_contribution_plant_idx ON plant_contribution (plant_id) WHERE plant_id IS NOT NULL;

-- Draw.io `user_contribution`: site/soil data uploaded by contributors. user_id is the
-- Identity UUID (diagram: INT); file_path holds an opaque storage reference only.
CREATE TABLE IF NOT EXISTS user_contribution (
    contribution_id UUID PRIMARY KEY,
    user_id UUID NOT NULL,
    field_name TEXT NOT NULL CHECK (length(field_name) BETWEEN 1 AND 120),
    latitude NUMERIC(9, 6) CHECK (latitude BETWEEN -90 AND 90),
    longitude NUMERIC(9, 6) CHECK (longitude BETWEEN -180 AND 180),
    soil_type TEXT CHECK (soil_type IS NULL OR length(soil_type) <= 120),
    file_path TEXT CHECK (file_path IS NULL OR length(file_path) <= 520),
    review_status TEXT NOT NULL CHECK (review_status IN ('private', 'pending', 'approved', 'rejected', 'withdrawn')),
    visibility TEXT NOT NULL CHECK (visibility IN ('private', 'public')),
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    review_note TEXT,
    reviewed_by UUID,
    reviewed_at TIMESTAMPTZ,
    revision INTEGER NOT NULL DEFAULT 1,
    CHECK ((latitude IS NULL) = (longitude IS NULL))
);
CREATE INDEX IF NOT EXISTS user_contribution_owner_idx ON user_contribution (user_id, uploaded_at DESC, contribution_id DESC);
CREATE INDEX IF NOT EXISTS user_contribution_status_idx ON user_contribution (review_status, uploaded_at DESC, contribution_id DESC);

-- ---------------------------------------------------------------- Outbox
-- Domain events are written in the same transaction as the change (ADR 0002). The
-- delivery worker is not implemented yet; rows remain until a dispatcher exists.
CREATE TABLE IF NOT EXISTS catalog_outbox (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_type TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS catalog_outbox_pending_idx ON catalog_outbox (event_id) WHERE dispatched_at IS NULL;

INSERT INTO catalog_schema_info (key, value) VALUES ('schema_version', '1')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
