# Gateway authentication and error contract

Auth, user, and module JSON uses camelCase. Registration accepts `displayName`
(preferred) or the legacy `display_name` input alias. Auth returns only
`accessToken`, `tokenType`, `expiresIn`, and `user`; refresh tokens never appear
in JSON. User timestamps are UTC strings provided by Identity.

`POST /api/v1/auth/refresh` rotates the refresh credential stored in the
`refresh_token` HttpOnly, SameSite=Strict, host-only cookie, scoped to
`/api/v1/auth`. Cookies have Secure set when `APP_ENV=production` and use the
Identity-provided refresh lifetime. Auth responses are marked `Cache-Control:
no-store`. `POST /api/v1/auth/logout` revokes the presented refresh session,
returns 204, and clears the cookie after successful upstream revocation. An
absent cookie is an idempotent successful logout; upstream failures are reported
without pretending revocation succeeded. Existing access tokens expire according
to Identity policy. Guest sessions without refresh credentials clear an existing
refresh cookie rather than retaining another account's session.

## CSRF and deployment policy

All auth POST routes, including login/registration/guest routes which can replace
a cookie, reject `Sec-Fetch-Site: cross-site`. If Origin is present, it must match
the request's public scheme and authority exactly; null, malformed, and foreign
origins are rejected. Requests without Origin are accepted for non-browser clients
unless fetch metadata reports cross-site. This relies on browsers supplying Origin
or fetch metadata for cross-site POST requests and complements SameSite=Strict;
there is no cross-origin credentialed browser flow. Trusted reverse-proxy handling
must preserve the actual public scheme/host and restrict trusted forwarded headers;
do not blindly trust client-supplied forwarding headers. Explicit default ports
are currently compared literally, so clients should use the canonical public URL.

Profile/password/delete routes use bearer authorization only, not the refresh
cookie. Identity owns account and guest authorization. Profile PATCH currently
supports only a nonblank `displayName`. Password changes and account deletion
return an empty 204. Settings are not implemented because no Identity RPC exists.

## Errors and compatibility

All HTTP, request-validation, gRPC, and unexpected application errors use
`{ error: { code, message, details: [{ path, code, message }] } }`.
Messages are deliberately generic and never forward arbitrary upstream details or submitted
validation values. Validation paths identify the input location; detail codes are
Pydantic validation types. Stable top-level codes and response schemas are exposed
through OpenAPI in development/test. Production documentation remains disabled.
Farm responses now use typed direct resources and paginated `items`, with GET,
PATCH, and DELETE 204. Their errors use this global envelope. See the
[Farm guide](../farm-service/README.md) for legacy adapters, mock mode, and
geometry policies and unimplemented Planning capabilities. Consumers must migrate snake_case auth/user/module response reads and
legacy `detail` error reads. These are intentional API compatibility changes.

Gateway tests mock Identity and exercise Farm JSON state; Field service tests also use real loopback gRPC. They do not establish real Identity/database behavior,
refresh concurrency/replay guarantees, browser/proxy acceptance, or legacy parity.
Bruno session requests require its cookie jar enabled; account deletion and password
changes are explicit, destructive requests and should use disposable test accounts.
Set the Bruno `new_password` environment value before running the password request;
after success, update `registered_password` before another login. Refresh stores the
new access token as `user_token`; do not run it against the guest session cookie jar.

## Independent Fields

The gateway exposes typed CRUD under `/api/v1/farms/{farm_id}/fields` and
`/api/v1/fields/{field_id}`, with paginated `{items,total,page,pageSize}` lists.
Create and atomic `fields:bulk` import return 201; delete returns empty 204.
Bulk accepts explicit `items` or GeoJSON `FeatureCollection` documents (1–100 entries).
The [Farm guide](../farm-service/README.md) defines all writable/read-only properties,
null/default behavior, limits, accepted import documents, summary policy, and
WGS84 geometry/metric semantics. Farm boundary Polygon input is now supported.

Gateway schemas reject unknown/read-only properties and invalid transport types;
Farm independently owns topology, containment, metrics, and complete merged PATCH
validation. Verified Identity supplies the sole-owner identity to internal RPCs;
clients cannot select an owner. Guests cannot persist Fields. Foreign Field/Farm
UUIDs return 404. Farm gRPC INVALID_ARGUMENT maps to 422. Only constrained
validation details are forwarded with generic messages, preserving codes such as
`self_intersecting` and `outside_farm_boundary`; arbitrary upstream messages are
never exposed. OpenAPI includes Field request, response, bulk and error models.

AI-assisted Field increment: OpenAI GPT-6.1-Sol. Shared provenance is maintained
by the parent task; this increment creates no Git commits.

## Catalog routes

`/api/v1/catalog/*` maps the Catalog gRPC service to REST (see [Catalog API](../../docs/catalog/api.md)). Published catalog reads also work without a bearer token: the Gateway then signs an `anonymous` caller context, while an invalid token still yields 401. The Gateway enforces the `catalog` module switch (anonymous callers follow the guest switch) and signs a short-lived caller context (`x-farmplan-caller`, HMAC-SHA256 with `INTERNAL_AUTH_SECRET`; [ADR 0007](../../docs/decisions/0007-catalog-database-and-internal-caller-context.md)) from the Identity-verified user for every call. Guests are always signed with role `guest`. Catalog errors arrive as structured gRPC details and are mapped to the shared envelope: validation → 422 (`invalid_page_token` → 400), conflicts → 409 with the reason code, permission → 403, missing → 404, and a rejected caller context → 502. `GET /api/v1/users/me` now includes `role` (`user`, `moderator`, `admin`, or `guest`); this is an additive change.

## Setup and administration routes

`GET/POST /api/v1/setup` (first-start setup, public; POST sets the refresh cookie and is protected by the same origin checks as login) and `/api/v1/admin/users`, `/api/v1/admin/users/{user_id}/role`, `/api/v1/admin/settings` (bearer token forwarded to Identity, which requires the stored `admin` role). Upstream errors with structured details are forwarded as `{"path": "", "code": "<reason>"}`. Free-text upstream messages are never exposed. Identity `FAILED_PRECONDITION` now maps to 409 instead of 502.

AI-assisted Catalog, setup, and administration routes: Anthropic Claude Opus 5.5 (`claude-opus-5-5`).

## Health diagnostics

Public `GET /health` retains `status`, `service` and the existing `services` map
(`ok`, `not_serving`, `unavailable`). The additive `details` map covers Identity,
Farm and Catalog. For example, a running Identity process with a missing migration
returns HTTP 503 and includes:

```json
{
  "status": "not_serving",
  "liveness": "ok",
  "readiness": "error",
  "latencyMs": 5.2,
  "uptimeSeconds": 120.5,
  "checkedAt": "2026-12-12T12:00:00+00:00",
  "checks": {
    "database": {"status": "ok", "latencyMs": 1.1},
    "schema": {"status": "error", "latencyMs": 2.0, "reason": "check_failed"}
  },
  "storageBackend": "postgres",
  "persistent": true
}
```

This is the `details.identity` object, not the complete response. `latencyMs` at
service level includes both internal RPCs; component latency includes pool
acquisition and the read-only probe. Uptime starts when diagnostics initialize
and resets with the process; `checkedAt` is the service's UTC completion time.
Each service's liveness and diagnostics RPCs run concurrently inside a single
one-second deadline. Each dependency check has a 300 ms whole-check budget.

- Database errors/timeouts: inspect connectivity, database load and pool pressure.
- Schema errors: check the owning service's migrations; never delete volumes as a
  migration workaround. Catalog additionally requires schema marker `3`.
- `liveness: ok`, `readiness: error`: process alive, dependencies not ready.
- `readiness: unavailable`: diagnostics could not be collected; `reason` is
  `timeout`, `unavailable`, `diagnostics_unsupported` or `invalid_response`.
  Rebuild Gateway, Identity, Farm and Catalog together; older service images
  without diagnostics are deliberately not treated as ready.
- Farm JSON development mode reports `storageBackend: json`, `persistent: false`,
  a `storage` check and `schema: skipped`; this is not durable PostgreSQL storage.

HTTP 200 requires every configured service to be healthy; any failed readiness,
non-serving process or unavailable diagnostics yields 503. Planning, Analysis and
Media still have process-only checks, regardless of module flags. The response is
`Cache-Control: no-store`. Only whitelisted operational fields and safe reason
codes are exposed: no internal addresses, DSNs, exception text, user/plant counts
or domain data. These probes do not verify writes, business workflows, worker
progress, backup recovery or legacy parity.
