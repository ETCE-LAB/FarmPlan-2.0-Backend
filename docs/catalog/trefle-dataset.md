# Trefle dataset

[Catalog overview](README.md) · [Data sources](data-sources.md) · [Pipeline](pipeline.md)

The initial reference data is a Trefle export made of two files, which were analyzed in full before implementation:

| File | Size | Structure | Role |
| --- | --- | --- | --- |
| `plants.json` | ~57 MB | JSON array of 50,000 species list entries | `summary` |
| `plant_details.json` | ~978 MB | JSON array of 50,000 plant documents | `detail` |

The files are **not** part of the repository or any image. `.gitignore` and `.dockerignore` exclude them, and Compose mounts them read-only from `CATALOG_DATASET_DIR` (default `data/catalog/`) at `/datasets`.

## Format facts

- Summary `id` is the Trefle species id of the list entry. Detail `id` is the Trefle plant id, and detail `_list_id` equals the summary `id` (1:1).
- `detail.main_species` holds the resolved accepted species: `growth`, `specifications`, `flower`, `foliage`, `fruit_or_seed`, names, synonyms, `distributions`, and upstream `sources`.
- Three summary entries are subspecies autonyms whose detail resolves to the parent species that another entry also covers. They collapse into one plant through duplicate detection by canonical scientific name, and the autonym is kept as a synonym.
- In the full file, three detail records repeat an external id already seen at another position. They are reported as `duplicate_external_id` job failures instead of being dropped silently.
- Images are not imported (licences are mostly "All rights reserved", and binaries belong to the Media service). They remain in the bronze raw records.

The adapter streams both files with `ijson`, so memory use does not depend on file size. The whole dataset normalized in about 6 s in an offline adapter run.

## Field mapping

Values are normalized through the property registry (`properties.py`): unit conversion to the canonical unit, range checks, enum and month normalization. Values that cannot be normalized are reported as issues and stay unknown.

| Registry property | Trefle path (`main_species.…`) |
| --- | --- |
| `abs_min_ph`, `abs_max_ph` | `growth.ph_minimum`, `growth.ph_maximum` |
| `abs_min_temp_c`, `abs_max_temp_c` | `growth.minimum_temperature`, `growth.maximum_temperature` (`deg_c` preferred, `deg_f` converted) |
| `abs_min_rainfall_mm`, `abs_max_rainfall_mm` | `growth.minimum_precipitation.mm`, `growth.maximum_precipitation.mm` |
| `light_index`, `atmospheric_humidity_index`, `soil_humidity_index`, `soil_nutrient_index`, `soil_salinity_index`, `soil_texture_index` | `growth.light`, `growth.atmospheric_humidity`, `growth.soil_humidity`, `growth.soil_nutriments`, `growth.soil_salinity`, `growth.soil_texture` |
| `bloom_months`, `fruit_months`, `growth_months` | `growth.*_months` |
| `days_to_harvest`, `row_spacing_cm`, `max_width_cm`, `min_root_depth_cm` | `growth.days_to_harvest`, `growth.row_spacing.cm`, `growth.spread.cm`, `growth.minimum_root_depth.cm` |
| `avg_height_cm`, `max_height_cm` | `specifications.average_height.cm`, `specifications.maximum_height.cm` |
| `growth_rate`, `growth_habit`, `growth_form`, `biological_type`, `ligneous_type`, `nitrogen_fixation`, `toxicity` | `specifications.*` |
| `duration`, `edible`, `edible_parts`, `vegetable` | `duration`, `edible`, `edible_part`, `vegetable` |
| flower, foliage, fruit attributes | `flower.*`, `foliage.*`, `fruit_or_seed.*` |
| `sowing_notes`, `growth_description`, `distribution_summary` | `growth.sowing`, `growth.description`, `observations` |
| names, synonyms, common names | `scientific_name`, `synonyms`, `common_names` (per language, capped) |
| distributions | `distributions.native` / `introduced` (TDWG codes) |
| external references | `sources` (POWO, WFO, IPNI, GBIF, …; HTTPS URLs only) |

Diagram columns that Trefle does not provide (for example optimum temperature/rainfall/pH, sunlight hours, crop cycle, `area_m2`, `hardiness_zone`) remain unknown until another source or a contribution supplies them.

## Data quality observed

Results of the full import of 50,000 records:

| Issue | Count | Handling |
| --- | --- | --- |
| `value_zero_placeholder` | 2 | A zero where zero is not a real value (for example a height of 0). Stays unknown |
| `value_out_of_range` | 2 | Outside registry bounds. Stays unknown |
| `duplicate_external_id` | 3 | Reported; the first occurrence is kept |
| Autonym collapse | 3 | Merged into the parent species and kept as a synonym |

The issues are visible with `catalog-admin failures <job_id>` and through `GET /api/v1/catalog/imports/{id}`.
