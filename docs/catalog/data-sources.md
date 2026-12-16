# Data sources and licensing

[Catalog overview](README.md) · [Trefle dataset](trefle-dataset.md)

Every observation references a `data_source`. Its `priority` decides which value becomes canonical when several sources disagree (see [conflict resolution](pipeline.md#conflict-resolution)). Migration `002_reference_data.sql` inserts the built-in sources but never overwrites existing rows, so operators can adjust priorities in the database.

| Code | Kind | Priority | Redistribution | Purpose |
| --- | --- | --- | --- | --- |
| `official` | official | 100 | allowed | Curated FarmPlan data maintained by administrators |
| `community` | community | 60 | allowed | Contributions approved by a moderator |
| `trefle` | external_dataset | 50 | **not allowed (unverified)** | Trefle export |
| `user` | user | 10 | not allowed | Private or not yet reviewed user data; only overlaid for its owner |

## Trefle licence status

The Trefle export aggregates upstream sources (POWO, WFO, IPNI, GBIF, TRY, USDA and others) with differing terms, and many images are "All rights reserved". The licence of this specific export **has not been verified**. Therefore:

- `redistribution_allowed` is `false` for the `trefle` source, and datasets register with `redistributionAllowed=false` by default. These flags are enforced before every new public publication, including recorded observation-dataset evidence. Imports can run as `skipPublish` dry runs without contaminating Silver.
- Attribution text is stored on the source and returned with every property value (`GetPlantSources`, `/plants/{id}/sources`).
- Images are not imported.

Before public publication, an authorized operator must confirm the terms, retain evidence, update the `data_source` row (`license`, `license_url`, `redistribution_allowed`), and register/authorize datasets with the correct licence metadata. Otherwise publication fails with `redistribution_not_allowed`; no automatic flag change or guessed licence is provided. Existing historical publications are not automatically removed by this new guard. Tests grant permission only to generated synthetic fixtures, never to the real export.

## Adding a source

1. Implement a `DatasetAdapter` in `farmplan_catalog/adapters/` that streams records and returns `NormalizedPlant` objects. Register it in `adapters/__init__.py`.
2. Add the source to `sources.py` with a priority and regenerate `002_reference_data.sql` (`python -m farmplan_catalog.properties --emit-sql > migrations/002_reference_data.sql`).
3. Register a dataset version and import it (see [operations](operations.md#importing-a-dataset)).
