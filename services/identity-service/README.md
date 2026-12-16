# Identity account lifecycle

Apply migrations in filename order, including `002_identity_sessions.sql`, before running the updated service. Existing users receive credential version zero and an updated timestamp at migration time; their original creation timestamps remain intact. Existing versionless access tokens remain valid against version zero until expiry or a password change.

Registration and login return the original auth fields plus a complete profile, access lifetime, and a random 30-day refresh token. Only SHA-256 refresh-token digests are persisted. Refresh atomically consumes the old token and creates a replacement. Reuse is rejected; it does not revoke the replacement session. The gateway must keep refresh tokens out of JSON/logs and use a secure HttpOnly cookie with appropriate SameSite/CSRF protection. Guests remain account-free, expire after 24 hours, and cannot refresh or mutate accounts.

Logout idempotently deletes the supplied refresh token. It does not invalidate already-issued access tokens; they expire within one hour. Password change requires the current password, increments the credential version, and deletes all refresh sessions in the same transaction. `GetUser` checks current persisted credentials, so password changes and self-deletion invalidate old access tokens. Consumers must validate through Identity rather than accepting a signature alone.

Profile updates support optional display-name presence; omitted means unchanged and blank is invalid. Self-deletion deletes only Identity-owned data and refresh sessions through the foreign-key cascade. It does not cascade into Farm or other services. Cross-service retention/cleanup is not implemented. Optional language/theme/base-layer settings are deferred.

Timestamps are ISO 8601 UTC strings. No existing RPC or field number was removed. Expired refresh records are rejected but require an operational cleanup policy; no cleanup worker is implemented.

Tests use an in-memory SQL test double, not PostgreSQL. They cover lifecycle behavior, but do not establish migration execution, transaction rollback, concurrent rotation, or database locking correctness. Real PostgreSQL and gateway integration checks remain required.

AI-assisted implementation and tests: OpenAI GPT-6.1-Sol. Repository-wide documentation and provenance updates are delegated to the coordinating parent because this increment owns only Identity files and its protobuf.

## Platform roles, first-start setup, and registration

Migration `003_user_roles.sql` adds `users.role` (`user` by default, `moderator`, `admin`), and `identity.proto` exposes it as field `role = 7` on the user profile (additive). Migration `004_instance_settings.sql` adds the single-row `identity_instance` table (`setup_completed_at`, `public_registration_enabled`). Installations that already have an administrator are marked as set up.

- `GetSetupStatus` / `CompleteSetup`: while setup is pending, `Register` fails with `FAILED_PRECONDITION setup_required`. `CompleteSetup` creates the first `admin` and returns a session. It runs under a row lock, so concurrent attempts create exactly one admin, and later calls fail with `setup_completed`. If `SETUP_TOKEN` is configured it must match (constant-time comparison); production refuses setup without it (`setup_token_not_configured`).
- `Register` fails with `PERMISSION_DENIED registration_disabled` when an administrator has disabled public registration.
- `ListUsers`, `SetUserRole`, `GetInstanceSettings`, `UpdateInstanceSettings`: require an access token whose stored role is `admin`. Role changes and admin self-deletion are serialized with a transaction-level advisory lock; the last administrator cannot be demoted or deleted (`last_admin`). Roles are read on every `GetUser`, so changes apply immediately.
- New errors carry JSON details `{"reason", "message"}`. The Gateway forwards only the reason code. Logs contain user ids, never email addresses.

There is no CLI for granting roles; the earlier `farmplan_identity.admin` script was removed in favour of GUI setup and the admin API. Setup, roles, settings, locking, and the migration are tested against PostgreSQL (`tests/test_setup_admin_postgres.py`, using `IDENTITY_TEST_DATABASE_URL` or `CATALOG_TEST_DATABASE_URL`).

AI-assisted roles, setup, and administration: Anthropic Claude Opus 5.5 (`claude-opus-5-5`).

## Health and diagnostics

The shared `DiagnosticHealth` registers standard `grpc.health.v1.Health` and
`farmplan.health.v1.DiagnosticsService` once. Standard service `""` is process
liveness, not database readiness. The descriptor-derived name
`farmplan.identity.v1.IdentityService` runs a fresh diagnostic report for readiness.
`DiagnosticsService.Check` returns the same dependency results with uptime and a UTC
check timestamp; it does not return account counts or account data.

- `database`: read-only `SELECT 1` verifies pool acquisition and connectivity.
- `schema`: `LIMIT 0` selects verify all required columns of `users`,
  `identity_refresh_tokens`, and `identity_instance` from migrations **001–004**,
  including credential version, role, and setup/registration settings. No user or
  session records are scanned. A reachable database with missing migrations has an
  `ok` database check and an `error` schema check.
- Fixed details are `storageBackend=postgres` and `persistent=true` (string values).

Checks run independently and concurrently, each with a 0.3-second total deadline
including acquisition; acquisition and individual SQL commands also have explicit
timeouts. Failure reasons are only `check_failed` or `timeout`, never raw database
messages, credentials, or payloads. Readiness does not validate indexes, constraints,
write privileges, setup completion, or end-to-end account workflows. Cancellation
propagates while releasing acquired connections. Shutdown permanently marks both
liveness and readiness `NOT_SERVING` **before** draining RPCs and closing the pool;
later successful probes cannot revive them.

Run `python -m pytest -q services/identity-service/tests/test_identity_health.py`.
The real migration test requires `IDENTITY_TEST_DATABASE_URL` (or
`CATALOG_TEST_DATABASE_URL`) with database-creation privileges on a disposable test
server; it creates and removes only its uniquely named test database. It checks
partial migrations and a missing current column, not production data.
