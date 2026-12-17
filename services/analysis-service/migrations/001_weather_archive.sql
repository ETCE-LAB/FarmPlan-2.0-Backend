-- Analysis-owned monthly weather archive (repeatable migration).
-- Archives are keyed by a fixed WGS84 grid cell, not by Farm or user: nearby Farms share
-- one archive, and no Farm id, owner id or exact Farm coordinate is stored here.
CREATE TABLE IF NOT EXISTS analysis_schema_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_cell (
    cell_id TEXT PRIMARY KEY,
    grid_degrees DOUBLE PRECISION NOT NULL CHECK (grid_degrees > 0),
    lat_index INTEGER NOT NULL,
    lon_index INTEGER NOT NULL,
    center_lat DOUBLE PRECISION NOT NULL CHECK (center_lat > -90 AND center_lat < 90),
    center_lon DOUBLE PRECISION NOT NULL CHECK (center_lon > -180 AND center_lon < 180),
    provider TEXT NOT NULL DEFAULT 'brightsky',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'complete', 'no_coverage', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    archive_start DATE NOT NULL CHECK (EXTRACT(DAY FROM archive_start) = 1),
    fetched_through DATE CHECK (fetched_through IS NULL OR EXTRACT(DAY FROM fetched_through) = 1),
    last_error TEXT,
    provider_requests INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    UNIQUE (grid_degrees, lat_index, lon_index)
);

-- Claim path: due pending/complete (monthly refresh) cells and expired running leases.
CREATE INDEX IF NOT EXISTS weather_cell_due_idx
    ON weather_cell (next_attempt_at) WHERE status IN ('pending', 'complete');
CREATE INDEX IF NOT EXISTS weather_cell_lease_idx
    ON weather_cell (lease_expires_at) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS weather_month (
    cell_id TEXT NOT NULL REFERENCES weather_cell(cell_id) ON DELETE CASCADE,
    month DATE NOT NULL CHECK (EXTRACT(DAY FROM month) = 1),
    hours_in_month INTEGER NOT NULL CHECK (hours_in_month BETWEEN 672 AND 744),
    coverage JSONB NOT NULL CHECK (jsonb_typeof(coverage) = 'object'),
    temperature_mean_c DOUBLE PRECISION,
    temperature_min_c DOUBLE PRECISION,
    temperature_max_c DOUBLE PRECISION,
    daily_min_mean_c DOUBLE PRECISION,
    daily_max_mean_c DOUBLE PRECISION,
    temperature_days INTEGER NOT NULL DEFAULT 0,
    frost_days INTEGER NOT NULL DEFAULT 0,
    ice_days INTEGER NOT NULL DEFAULT 0,
    summer_days INTEGER NOT NULL DEFAULT 0,
    hot_days INTEGER NOT NULL DEFAULT 0,
    growing_degree_days_base5 DOUBLE PRECISION,
    growing_degree_days_base10 DOUBLE PRECISION,
    precipitation_mm DOUBLE PRECISION,
    precipitation_days INTEGER NOT NULL DEFAULT 0,
    precipitation_max_day_mm DOUBLE PRECISION,
    sunshine_hours DOUBLE PRECISION,
    solar_kwh_m2 DOUBLE PRECISION,
    relative_humidity_mean_pct DOUBLE PRECISION,
    dew_point_mean_c DOUBLE PRECISION,
    pressure_msl_mean_hpa DOUBLE PRECISION,
    cloud_cover_mean_pct DOUBLE PRECISION,
    wind_speed_mean_kmh DOUBLE PRECISION,
    wind_gust_max_kmh DOUBLE PRECISION,
    wind_direction_prevailing_deg DOUBLE PRECISION,
    dwd_station_ids TEXT[] NOT NULL DEFAULT '{}',
    max_station_distance_m DOUBLE PRECISION,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (cell_id, month)
);

INSERT INTO analysis_schema_info (key, value) VALUES ('schema_version', '1')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
