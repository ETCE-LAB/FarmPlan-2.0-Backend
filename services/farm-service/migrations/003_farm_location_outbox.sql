-- Computed Farm location and a transactional outbox (repeatable, additive migration).
-- location_lat/location_lon are WGS84 degrees derived from the boundary (or, without a
-- boundary, from independent Fields). They are service-computed, never client input.
ALTER TABLE farms ADD COLUMN IF NOT EXISTS location_lat DOUBLE PRECISION;
ALTER TABLE farms ADD COLUMN IF NOT EXISTS location_lon DOUBLE PRECISION;

-- Events are written in the same transaction as the Farm change (ADR 0002) and
-- delivered at least once by farmplan_farm.outbox_relay. No FK to farms: an event that
-- was committed must stay deliverable even if the Farm is deleted afterwards.
CREATE TABLE IF NOT EXISTS farm_outbox (
    event_id UUID PRIMARY KEY,
    aggregate_id UUID NOT NULL,
    event_type TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'dispatched', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS farm_outbox_pending_idx
    ON farm_outbox (next_attempt_at, created_at) WHERE status = 'pending';
