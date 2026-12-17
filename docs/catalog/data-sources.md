# Data sources and licensing

[Catalog overview](README.md) · [Trefle dataset](trefle-dataset.md)

Every observation references a `data_source`. Its `priority` decides which value becomes canonical when several sources disagree (see [conflict resolution](pipeline.md#conflict-resolution)). Migration `002_reference_data.sql` inserts the built-in sources but never overwrites existing rows, so operators can adjust priorities in the database.

The redistribution column below describes stored metadata, not a technical publication gate or verified legal permission.

| Code | Kind | Priority | Redistribution metadata | Purpose |
| --- | --- | --- | --- | --- |
| `official` | official | 100 | allowed | Curated FarmPlan data maintained by administrators |
| `community` | community | 60 | allowed | Contributions approved by a moderator |
| `trefle` | external_dataset | 50 | **not allowed (unverified)** | Trefle export |
| `user` | user | 10 | not allowed | Private or not yet reviewed user data; only overlaid for its owner |

## Trefle licence status

The Trefle export aggregates upstream sources (POWO, WFO, IPNI, GBIF, TRY, USDA and others) with differing terms, and many images are "All rights reserved". The licence of this specific export **has not been verified**. Therefore:

- `redistribution_allowed` is `false` for the `trefle` source, and datasets register with `redistributionAllowed=false` by default. These flags remain unchanged as metadata, but are no longer checked during import, reprocessing, full reindex or publication. Imports can still run as `skipPublish` dry runs without contaminating Silver.
- Attribution text is stored on the source and returned with every property value (`GetPlantSources`, `/plants/{id}/sources`).
- Images are not imported.

Before public distribution, an authorized operator remains responsible for confirming applicable terms, retaining evidence and maintaining accurate source/dataset licence and attribution metadata. Catalog no longer blocks publication or excludes inputs based on licence metadata; removing the check does not grant redistribution rights. No flag changes, guessed licences or historical data repairs happen automatically. Previously excluded successful jobs keep their original reports; start a new import job after rolling out the updated service and worker. Tests use generated synthetic fixtures and do not establish licensing rights for real exports.

## Adding a source

1. Implement a `DatasetAdapter` in `farmplan_catalog/adapters/` that streams records and returns `NormalizedPlant` objects. Register it in `adapters/__init__.py`.
2. Add the source to `sources.py` with a priority and regenerate `002_reference_data.sql` (`python -m farmplan_catalog.properties --emit-sql > migrations/002_reference_data.sql`).
3. Register a dataset version and import it (see [operations](operations.md#importing-a-dataset)).
