# Catalog API

[Catalog overview](README.md) · [Contributions](contributions.md) · [ADR 0007](../decisions/0007-catalog-database-and-internal-caller-context.md)

Contract: [`packages/api-contracts/proto/catalog/v1/catalog.proto`](../../packages/api-contracts/proto/catalog/v1/catalog.proto) (`farmplan.catalog.v1.CatalogService`). The REST mapping lives in [`routes/v1/catalog.py`](../../services/api-gateway/src/farmplan_gateway/routes/v1/catalog.py), and the interactive OpenAPI documentation is at `/docs` (tag `catalog`) in development mode. Bruno requests are in `bruno/gateway/catalog/`.

## Authentication and authorization

The published catalog can be read **without an account**: requests without a bearer token are signed by the Gateway as the caller `anonymous` (`typ=anonymous`, `role=anonymous`). An invalid or expired token is still rejected with 401 rather than downgraded. Anonymous access follows the guest module switch (`catalog` must be in `GUEST_ENABLED_MODULES`). Writes, `scope=mine`, and administration require an account.

Every RPC requires the `x-farmplan-caller` metadata: `v1.<base64url claims>.<base64url HMAC-SHA256>`, signed with `INTERNAL_AUTH_SECRET`. The claims are `sub`, `typ` (`user`/`guest`/`service`/`anonymous`), `role`, `svc`, `aud="farmplan-internal"`, `iat`, and `exp`, with a lifetime of at most 300 s and 30 s clock leeway. The Gateway signs a fresh context for each call from the Identity-verified user, and guests are always signed with role `guest`. Catalog verifies the context locally and never trusts user ids or roles in request bodies. See [ADR 0007](../decisions/0007-catalog-database-and-internal-caller-context.md).

| Operation | Allowed callers |
| --- | --- |
| Read published catalog, properties, versions, profiles, approved public contributions | anyone, including anonymous callers without an account |
| Create/update/delete user plants, create/edit/withdraw contributions | registered users (not guests) for their own resources |
| Read private plants/contributions | owner, or admin |
| List review queue, review contributions | `moderator` or `admin`; moderators cannot review their own contributions |
| Datasets, imports, reindex | `admin` |

Roles are stored by Identity (`users.role`, migration `003_user_roles.sql`). The first administrator is created through first-start setup in the GUI, and administrators then change roles with `PUT /api/v1/admin/users/{userId}/role` (see [Development](../development.md#first-start-registration-and-roles)). `GET /api/v1/users/me` returns `role`. The Gateway also enforces the module switch (`catalog` must be enabled for the account type).

## RPCs and REST endpoints

All REST paths are prefixed with `/api/v1/catalog`.

| RPC | REST | Notes |
| --- | --- | --- |
| `GetCatalogOverview` | `GET /overview` | Published counts, known-only means, first 14 summaries, top 10 positive-calorie entries |
| `GetCatalogFilterOptions` | `GET /filter-options` | Dataset-wide `facet` options, bounded keyset pagination |
| `GetCatalogCompleteness` | `GET /completeness` | Per-property and explicitly defined planning-data availability |
| `GetCatalogVersionDiff` | `GET /versions/diff` | `fromVersion`, `toVersion`; counts and bounded changed-key entries |
| `LookupPlantsByExternalId` | `GET /plants/lookup` | Exact `source`, `idType`, `externalId`; all ambiguous matches, paged |
| `ListPlants` | `GET /plants` | Keyset paging, filters, `scope=catalog|mine`, `view=basic|full`, `version`, `includeTotal` |
| `SearchPlants` | `GET /plants/search?q=` | `mode=auto|fulltext|fuzzy`; same filters and paging |
| `CreatePlant` | `POST /plants` (201) | Creates a user plant owned by the caller |
| `BatchGetPlants` | `POST /plants/batch-get` | Up to `CATALOG_MAX_BATCH_IDS` ids; returns `missingIds` |
| `GetPlant` | `GET /plants/{id}` | `version`, `view` |
| `UpdatePlant` | `PATCH /plants/{id}` | Own user plants only; `expectedRevision` for optimistic concurrency |
| `DeletePlant` | `DELETE /plants/{id}` (204) | Own user plants only |
| `GetPlantProperties` | `GET /plants/{id}/properties` | Canonical values with provenance, `category`/`property` filters |
| `GetPlantPropertyHistory` | `GET /plants/{id}/properties/history` | Authorized observations and revisions, paged; rejected/private values are not public |
| `GetPlantSources` | `GET /plants/{id}/sources` | Sources, datasets, external references, attribution |
| `ListPlantProperties` | `GET /properties` | Property registry |
| `ListCatalogVersions` | `GET /versions` | Paged, `status` filter |
| `GetLatestCatalogVersion` | `GET /versions/latest` | |
| `GetCatalogVersion` | `GET /versions/{version}` | `v12`, `12`, `latest`, or a UUID |
| `RegisterDataset` | `POST /datasets` (201) | Admin; relative paths, optional file `sha256` and `sizeBytes` expectations |
| `ListDatasets` | `GET /datasets` | Admin |
| `StartDatasetImport` | `POST /datasets/{id}/imports` (202) | Admin; `reprocess`, `skipPublish` |
| `ListDatasetImports` | `GET /imports` | Admin |
| `GetImportStatus` | `GET /imports/{id}` | Admin; progress, stage, statistics, failures |
| `CancelDatasetImport` | `POST /imports/{id}/cancel` | Admin |
| `StartReindex` | `POST /reindex` (202) | Admin; `mode=search|full` |
| `GetReindexStatus` | `GET /reindex/{id}` | Admin |
| `ListDataSources` | `GET /data-sources` | Admin; `{"data": [{source, datasetCount, latestDatasetId, latestDatasetStatus, latestRegisteredAt}], "adapters": [{name, roles, fileFormat}]}` |
| `UploadDatasetFile` | `PUT /uploads?adapter=&role=&fileName=` (201) | Admin; client-streaming. Raw request body is the file; returns `uploadId`, `path`, `sha256`, `sizeBytes` for `POST /datasets`. See [ADR 0012](../decisions/0012-catalog-dataset-uploads.md) |
| `CreateContribution` | `POST /contributions` (201) | `new_plant`, `add_property`, `correction`, `site_data` |
| `ListContributions` | `GET /contributions` | `scope=mine|public|review_queue` |
| `GetContribution` | `GET /contributions/{id}` | |
| `UpdateContribution` | `PATCH /contributions/{id}` | Owner; pending or private only |
| `DeleteContribution` | `DELETE /contributions/{id}` (204) | Owner withdraws |
| `ReviewContribution` | `POST /contributions/{id}/review` | Moderator; `approve`/`reject`; positive observed `expectedRevision` required |
| `GetPlantProfile` | `GET /profiles/{id}` | Algorithm-ready profile for Planning |
| `BatchGetPlantProfiles` | `POST /profiles/batch-get` | |
| `StreamPlantProfiles` | gRPC only | Server stream in batches of `CATALOG_PLANNING_BATCH_SIZE` (default 1000), pinned to one version |

## Pagination

All list operations use keyset pagination; there are no offsets.

- `pageSize` defaults to 50, and the server caps it at 200 (`CATALOG_DEFAULT_PAGE_SIZE`, `CATALOG_MAX_PAGE_SIZE`). Planning batches default to 1000.
- The response contains `pagination.nextPageToken` and `hasMore`. `totalCount` is included only with `includeTotal=true`, because counting costs a separate query.
- Tokens are opaque: `base64url(JSON {v, k, b, p, t}).base64url(HMAC-SHA256)` signed with `CATALOG_PAGE_TOKEN_SECRET`. `k` is the operation, `b` a hash of the binding (operation, canonical filter or query, sort, caller authorization scope, and version), `p` the last sort key, and `t` the expiry (`CATALOG_PAGE_TOKEN_TTL_SECONDS`, default 24 h).
- A token used with a different filter, query, sort, scope, or version, or a tampered or expired token, is rejected with HTTP 400 `invalid_page_token`.
- Responses identify the resolved `catalogVersion`. For stable continuations, pass that explicit version with the returned token. Tokens bind the version; a moving `latest` selector after a publication is rejected rather than silently shifting results. Diff tokens bind both resolved version UUIDs.
- Tokens accept only their URL-safe alphabet; malformed Unicode input returns 400, not an internal error.

REST response envelope:

```json
{"data": [...], "pagination": {"pageSize": 50, "nextPageToken": "…", "hasMore": true, "totalCount": 2000}, "catalogVersion": "v1"}
```

## Published read models and private live reads

All five new read models use published Gold only, without private overlays or mutable source/observation joins. They support `version`; no publication returns 404, while an existing empty published version returns zero counts and empty lists. Overview means exclude unknown values and round to two decimals. Metadata is bounded to 200 rows per group, with explicit truncation flags, and never includes dataset filesystem paths. Category/multi-zone legacy parity is not claimed; current overview groups use the approved stratum property.

Filter options accept `facet=family|genus|rank|origin|source|native_region` or a filterable text/boolean/list property such as `stratum` or `edible`. They are independent of any plant search query and page by value. Completeness counts non-null canonical values, including valid zero/false/empty-list values. Its planning groups describe data availability, not scientific suitability or safe planting advice; required property codes and incomplete counts are returned explicitly.

External-ID lookup trims but preserves case and punctuation in all three reference fields. It matches the triple within one frozen reference, returns every match across pages and supplies a total; no match is an empty page, not an arbitrary plant selection. This is a new exact lookup contract, not the legacy case-insensitive combined ID/name search.

`GET /versions/diff?fromVersion=v1&toVersion=v2` compares two retained published snapshots. It returns added/removed/changed counts, a provenance-only subset count, and keyset-paged plant IDs/change types/allowlisted changed identity and property keys. It does not expose raw profiles or values. Provenance-only means property values/units, identity, names and distributions are unchanged while provenance/hash metadata differs. Both version selectors must remain pinned across pages.

For plant get/batch/properties/profile RPCs, **omitting** `version` permits authorized live user plants and caller-specific private overlays. Live profiles have an empty `catalogVersion` and a matching content hash; mixed batches have an empty batch-level label while each item identifies its own snapshot. An explicit selector, including `latest`, means Gold-only, with no live fallback or private overlay. List/search suppress overlays for explicit selectors too. `scope=mine` is live-only and rejects a version selector. Existing Planning consumers must persist authorized live input snapshots if they need future reproducibility; no Planning persistence is implemented here.

Anonymous reads are rate-limited per Gateway process, with peer/global token buckets and HTTP 429 plus `Retry-After`. Identity verification and module authorization occur first. Verified users/guests are not part of this anonymous quota. See [operations](operations.md#anonymous-rate-limits).

## Filters

| Query parameter | Meaning |
| --- | --- |
| `family`, `genus`, `rank`, `source`, `origin`, `nativeRegion` | Repeatable; any value matches |
| `hasProperty`, `missingProperty` | Repeatable registry codes; whether a canonical value is known |
| `range=code:min:max` | Numeric range on a filterable property; either bound may be empty |
| `value=code:a\|b` | Value set for text, boolean, or list properties |

Codes are validated against the registry. Unknown codes return 422 with `unknown_property`. Values are always passed as bind parameters. Filters never match unknown values: `range=max_height_cm:100:` excludes plants without a known height.

## Search

Queries are 2–200 characters long. Each name is matched in four ways, scored, and returned with `score` and `matchType`:

| Match | Implementation | Score |
| --- | --- | --- |
| exact | `name_sort = normalized query` | 100 |
| prefix | `name_sort` range scan (`text_pattern_ops`) | 50 |
| fulltext | `search_document @@ to_tsquery('simple', 'w1:* & w2:*')` | + 10 × `ts_rank` |
| fuzzy | `query <% search_names` (pg_trgm word similarity) | + 10 × `word_similarity` |

Results are ordered by `(score desc, name_sort, plant_id)`, and the keyset token encodes that triple. Search covers scientific names, synonyms, and common names.

## Errors

The gRPC status details carry JSON `{"reason", "message", "details": [{"path", "code"}]}`. The Gateway maps them to its standard envelope `{"error": {"code", "message", "details"}}`:

| gRPC | HTTP | Example reasons |
| --- | --- | --- |
| `INVALID_ARGUMENT` | 422 (400 for `invalid_page_token`) | `unknown_property`, `value_required`, `out_of_range` |
| `NOT_FOUND` | 404 | unknown, private-to-someone-else, or retired resources |
| `ALREADY_EXISTS`, `FAILED_PRECONDITION`, `ABORTED` | 409 | `active_job_exists`, `dataset_exists`, `duplicate_plant`, `contribution_closed`, `concurrent_update`, `review_content_changed`, `reviewed_identity_conflict`, `redistribution_not_allowed` |
| `PERMISSION_DENIED` | 403 | role or ownership missing |
| `UNAUTHENTICATED` | 502 | the Gateway's own signature was rejected (server fault) |
| `UNAVAILABLE` / `DEADLINE_EXCEEDED` / `RESOURCE_EXHAUSTED` | 503 / 504 / 429 | |

Private resources of other users return 404, not 403, so their existence is not revealed.
