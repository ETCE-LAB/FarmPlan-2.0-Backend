-- Instance-wide Identity settings and first-start setup state (single row, id = 1).
-- Repeatable: safe to rerun against existing volumes.
-- setup_completed_at IS NULL means the first administrator has not been created yet;
-- existing installations that already have an administrator are marked as set up.
CREATE TABLE IF NOT EXISTS identity_instance (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    setup_completed_at TIMESTAMPTZ,
    public_registration_enabled BOOLEAN NOT NULL DEFAULT true,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO identity_instance (id, setup_completed_at)
SELECT 1, CASE WHEN EXISTS (SELECT 1 FROM users WHERE role = 'admin') THEN now() END
ON CONFLICT (id) DO NOTHING;
CREATE INDEX IF NOT EXISTS users_admin_idx ON users (id) WHERE role = 'admin';
