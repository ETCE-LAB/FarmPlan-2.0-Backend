-- Plant hardiness zone cache (repeatable migration). Keyed by a 0.01° WGS84 grid cell,
-- never by Field, Farm or user; one provider lookup serves every Field in the cell.
CREATE TABLE IF NOT EXISTS hardiness_zone_cell (
    cell_id TEXT PRIMARY KEY,
    grid_degrees DOUBLE PRECISION NOT NULL CHECK (grid_degrees > 0),
    lat_index INTEGER NOT NULL,
    lon_index INTEGER NOT NULL,
    center_lat DOUBLE PRECISION NOT NULL CHECK (center_lat > -90 AND center_lat < 90),
    center_lon DOUBLE PRECISION NOT NULL CHECK (center_lon > -180 AND center_lon < 180),
    provider TEXT NOT NULL DEFAULT 'coords.zone',
    -- available: provider returned a USDA zone; no_coverage: provider returned none.
    status TEXT NOT NULL CHECK (status IN ('available', 'no_coverage')),
    usda_zone TEXT CHECK (usda_zone IS NULL OR usda_zone ~ '^([1-9]|1[0-3])[ab]$'),
    local_zone TEXT CHECK (local_zone IS NULL OR length(local_zone) <= 16),
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (grid_degrees, lat_index, lon_index)
);

-- Provider-wide back-off after a quota refusal, so no further calls are made until reset.
CREATE TABLE IF NOT EXISTS provider_quota (
    provider TEXT PRIMARY KEY,
    blocked_until TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO analysis_schema_info (key, value) VALUES ('schema_version', '2')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
