# Treeline CSV adapter

[Catalog overview](README.md) · [Pipeline](pipeline.md) · [Legacy inventory](../legacy-feature-parity.md)

The `treeline` adapter implements a **synthetic fixture contract** for Catalog portions of LEG-03/04/15. It is not verified legacy parity: the source revision, real CSV asset, consumer behavior, licensing, and reconciliation counts are unavailable in this environment.

## Registration and safety

Register one relative file with role `records` and `adapter=treeline` through the existing admin-only dataset API or CLI. Choose a registered source whose provenance actually matches the asset. Do not label third-party data `official` merely to bypass licensing. File paths remain confined to `CATALOG_DATASET_ROOT`; optional `sha256` and `sizeBytes` expectations are preserved through REST and gRPC. Publication requires separately verified source and dataset redistribution permissions. `skipPublish=true` stores only Bronze/job-local staging, not shared Silver.

CSV is streamed using the standard library with UTF-8 BOM support, comma or semicolon delimiters, and positional resume. IDs are explicit, trimmed, case-sensitive, and retain leading zeros. Missing IDs and malformed rows are reported; duplicate IDs are emitted for the pipeline's duplicate-ID checks rather than silently removed. A missing ID header, duplicate normalized headers, or conflicting measurement columns rejects the file.

## Supported fixture fields

The complete aliases are declared in `adapters/treeline.py:HEADER_ALIASES`; aliases other than the inventory-confirmed `Typical share %` are fixture assumptions, not verified historical spellings.

| Canonical header | Normalized result |
| --- | --- |
| `source_id` / `ID` | Stable record reference and `treeline_source_id` external reference |
| `name_latin` | Scientific name; required |
| `name_de`, `name_en` | Language-tagged names, German then English display preference |
| `stratum` / `strata`, `purpose` | Registry stratum and semicolon-separated purposes |
| `height_m` / `height_cm` | Mean height; ranges also retain minimum and maximum |
| `lifespan_years` | Lifespan midpoint in years |
| `calories_kcal_kg` / `calories_kcal_100g` | Explicit conversion to kcal/kg |
| `recommended_spacing_m` / `_cm`, `minimum_spacing_m` / `_cm` | Spacing in canonical centimeters |
| `Typical share %` | `typical_share_pct`, including comma decimals and range midpoints |
| `hardiness_zone` | Complete semicolon-joined zone text, with parsed list/count in original observation metadata |
| `category` | Bronze only with an explicit `unmapped_category` issue |

Names and original cells are preserved, not translated. `_headers` keeps original named headers and `_unnamed` keeps ignored unnamed/empty columns. Unknown named columns remain in Bronze. Whitespace, comma decimals, hyphen/en-dash/em-dash ranges, and missing markers have fixture coverage. Both numeric range endpoints must be valid; a plausible midpoint cannot hide an invalid bound. Bare height/spacing/calorie columns do not imply units.

## Remaining compatibility work

- Verify real header names and units against the approved legacy CSV and source revision.
- Approve a category registry mapping and a true hardiness-zone list/membership contract. The current scalar zone property preserves all supplied zones but does not provide equivalent membership filtering or zone counts for multi-zone text.
- Reconcile real IDs, required raw details, multilingual names, source/image references, and numerical meanings before cutover.
- Map old page-number pagination and forgiving integer parsing to the deliberately strict, keyset-based versioned API or provide a separately approved consumer adapter.

Tests: `tests/test_treeline.py` covers parsing/normalization; `tests/test_pipeline_safety.py` covers PostgreSQL CSV ingestion, publication, reprocessing, and stable-ID renames using explicitly authorized synthetic data only.
