# ADR 0007: Catalog database isolation, versioned gold data, and signed internal caller context

- Date: December 12, 2026 (amended the same day: GUI first-start setup, admin API, anonymous catalog reads)
- Status: accepted; implemented for the Catalog Service and the Gateway; not yet adopted by Farm or Identity
- References: [ADR 0001](0001-service-boundaries.md), [ADR 0002](0002-persistence-and-reliable-workers.md), [ADR 0003](0003-gateway-contracts-and-security.md), [Catalog documentation](../catalog/README.md)

## Context

The Catalog Service is the first service with large reference datasets (about 1 GB of Trefle JSON), long-running import jobs, user-owned data, and role-based moderation. ADR 0002 requires service-owned persistence but leaves the physical topology open. ADR 0003 requires services to enforce their own authorization, but Farm currently receives the user id in request messages from the Gateway. Catalog needs the caller's identity and role (user, moderator, admin, guest, internal service) without calling Identity on every request.

## Decision

1. **Database isolation.** Catalog uses a dedicated database (`farmplan_catalog`) and login role on the shared PostgreSQL instance. `scripts/init_catalog_db.sh` (Compose job `catalog-db-init`) creates both idempotently, revokes `PUBLIC` privileges, and enables `pg_trgm`. Only the Catalog role owns the schema, and other services have no access. A separate PostgreSQL instance remains possible without code changes.
2. **Layered, versioned data.** Bronze (raw records), Silver (normalized observations with provenance and revisions), and Gold (immutable published versions as SCD2 validity ranges). Reads only use published Gold versions. Publication is atomic under an advisory lock, and retention keeps a configurable number of versions.
3. **Signed caller context.** Every Catalog RPC carries the metadata `x-farmplan-caller: v1.<claims>.<HMAC-SHA256>`, signed with the shared secret `INTERNAL_AUTH_SECRET` (at least 32 bytes; production rejects the development value). The claims are `sub`, `typ`, `role`, `svc`, `aud=farmplan-internal`, `iat`, and `exp`, with a lifetime of at most 300 s. The Gateway signs a fresh context per call from the Identity-verified user, and guests are always signed with role `guest`. Internal services sign service contexts (`typ=service`). Catalog verifies the context locally and ignores identity or role fields in request bodies.
4. **Roles in Identity.** Identity stores `users.role` (`user`, `moderator`, `admin`; migration `003_user_roles.sql`) and exposes it in the profile (`role = 7` in `identity.proto`). The first administrator is created once through first-start setup (`CompleteSetup`, optionally protected by `SETUP_TOKEN`, which is required in production). Administrators change roles and toggle public registration through Identity's admin RPCs, and the last administrator cannot be removed. Catalog only consumes roles.
5. **Jobs outside the API.** Imports and reindexes are queued in the Catalog database and executed by `catalog-worker` (or the admin CLI) with leases, checkpoints, and partial unique indexes against duplicate jobs. Dataset files are mounted read-only and never copied into images.
6. **Anonymous catalog reads.** Requests without a bearer token are signed by the Gateway as `typ=anonymous`, `role=anonymous`, `sub=anonymous`. Catalog accepts this caller for published reads only.

## Alternatives considered

- **Separate schema in the shared database:** simpler, but a misconfigured grant could expose catalog tables to other service roles, and the database size and maintenance (`VACUUM`, `REINDEX` of large GIN indexes) would be coupled.
- **Separate PostgreSQL container:** strongest isolation, but it adds operational cost in local development; it remains an option for production.
- **Forwarding the user JWT to Catalog:** Catalog would need Identity's signing keys or an introspection call per request, and guests and internal services would need different token types.
- **mTLS with identity in certificates:** the target for production transport security (ADR 0003), but it does not carry per-request user and role information by itself.
- **Full copy per catalog version:** about 280 MB per version for 50,000 plants; SCD2 rows store only changes.

## Consequences

- The Gateway and Catalog must share `INTERNAL_AUTH_SECRET`. Rotating it requires a coordinated restart; key ids for overlapping rotation are not implemented.
- A compromised Gateway can sign any user context. That is the same trust level as today, where the Gateway passes user ids to Farm.
- Role changes take effect with the next access token or profile lookup the Gateway performs. Contexts live at most 300 s.
- Approved contributions reach the published catalog only with the next version, which keeps versions immutable and reproducible.
- Internal gRPC is still unencrypted in Compose. The HMAC protects integrity, not confidentiality.

## Open questions

- Rate limiting for anonymous catalog reads and for setup/registration endpoints.
- Should Farm adopt the signed caller context instead of user ids in messages?
- Key rotation with key ids (`kid`) and a separate signing key per calling service.
- An outbox dispatcher and broker choice (ADR 0002) for `catalog_outbox` events.
- Verification of the Trefle licence before redistribution.

## Verification and outstanding work

- Verified: unit tests for signing, expiry, audience, tampering, and role rules; gRPC tests for unauthenticated, guest, user, moderator, admin, and service callers; Gateway tests for signing and error mapping; a live Compose run with a dedicated database and role, migrations run twice, and first-start setup, role changes, and the last-admin guard against PostgreSQL and a fresh Compose stack; anonymous reads through the Gateway.
- Outstanding: GitHub CI run, production transport security, key rotation, and the outbox dispatcher.
