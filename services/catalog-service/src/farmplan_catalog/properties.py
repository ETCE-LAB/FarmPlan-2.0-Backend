"""Plant property registry: the single definition of catalog properties.

Each property has a stable code, category, value type, canonical unit and validation
bounds. The registry drives normalization, validation, conflict resolution, the typed
gold columns (`plant` / `plant_version`), filter validation and the reference-data
migration (`002_reference_data.sql`, generated with
`python -m farmplan_catalog.properties --emit-sql`).

Codes of the Draw.io `plant` table are kept verbatim (e.g. `opt_min_temp_c`). Properties
that are not present in a dataset stay unknown; the registry never supplies defaults.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field

CATEGORIES = ("environment", "growth", "morphology", "syntropic", "production", "distribution")
VALUE_TYPES = ("number", "integer", "text", "boolean", "text_list", "month_list")
SQL_TYPES = {
    "number": "NUMERIC",
    "integer": "INTEGER",
    "text": "TEXT",
    "boolean": "BOOLEAN",
    "text_list": "TEXT[]",
    "month_list": "SMALLINT[]",
}


@dataclass(frozen=True)
class PropertyDefinition:
    code: str
    category: str
    value_type: str
    unit: str | None
    description: str
    min_value: float | None = None
    max_value: float | None = None
    allowed_values: tuple[str, ...] = ()
    filterable: bool = False
    # Draw.io `plant` column: always materialized as a typed column.
    diagram: bool = False
    max_length: int = 500
    max_items: int = 50
    sort_order: int = field(default=0, compare=False)

    @property
    def column(self) -> bool:
        """Typed column in `plant` (head) and `plant_version` (gold)."""
        return self.diagram or self.filterable

    @property
    def sql_type(self) -> str:
        return SQL_TYPES[self.value_type]


def _p(code, category, value_type, unit, description, **kwargs):
    return PropertyDefinition(code, category, value_type, unit, description, **kwargs)


_TEMP = dict(min_value=-70, max_value=60)
_RAIN = dict(min_value=0, max_value=20000)
_PH = dict(min_value=0, max_value=14)
_INDEX10 = dict(min_value=0, max_value=10)

_DEFINITIONS = [
    # Environment: Draw.io EcoCrop-style ranges.
    _p("opt_min_temp_c", "environment", "number", "degC", "Optimal minimum growing temperature.", diagram=True, filterable=True, **_TEMP),
    _p("opt_max_temp_c", "environment", "number", "degC", "Optimal maximum growing temperature.", diagram=True, filterable=True, **_TEMP),
    _p("abs_min_temp_c", "environment", "number", "degC", "Absolute (tolerated) minimum temperature.", diagram=True, filterable=True, **_TEMP),
    _p("abs_max_temp_c", "environment", "number", "degC", "Absolute (tolerated) maximum temperature.", diagram=True, filterable=True, **_TEMP),
    _p("opt_min_rainfall_mm", "environment", "integer", "mm/year", "Optimal minimum annual precipitation.", diagram=True, filterable=True, **_RAIN),
    _p("opt_max_rainfall_mm", "environment", "integer", "mm/year", "Optimal maximum annual precipitation.", diagram=True, filterable=True, **_RAIN),
    _p("abs_min_rainfall_mm", "environment", "integer", "mm/year", "Absolute (tolerated) minimum annual precipitation.", diagram=True, filterable=True, **_RAIN),
    _p("abs_max_rainfall_mm", "environment", "integer", "mm/year", "Absolute (tolerated) maximum annual precipitation.", diagram=True, filterable=True, **_RAIN),
    _p("opt_min_ph", "environment", "number", "pH", "Optimal minimum soil pH.", diagram=True, filterable=True, **_PH),
    _p("opt_max_ph", "environment", "number", "pH", "Optimal maximum soil pH.", diagram=True, filterable=True, **_PH),
    _p("abs_min_ph", "environment", "number", "pH", "Absolute (tolerated) minimum soil pH.", diagram=True, filterable=True, **_PH),
    _p("abs_max_ph", "environment", "number", "pH", "Absolute (tolerated) maximum soil pH.", diagram=True, filterable=True, **_PH),
    _p("soil_texture", "environment", "text", None, "Suitable soil texture class (for example heavy, medium, light, organic).", diagram=True, max_length=120),
    _p("soil_drainage", "environment", "text", None, "Suitable soil drainage class.", diagram=True, max_length=120),
    _p("soil_salinity", "environment", "text", None, "Tolerated soil salinity class.", diagram=True, max_length=120),
    _p("min_sunlight_hours", "environment", "number", "h/day", "Minimum daily sunlight hours.", diagram=True, min_value=0, max_value=24),
    _p("max_sunlight_hours", "environment", "number", "h/day", "Maximum daily sunlight hours.", diagram=True, min_value=0, max_value=24),
    _p("hardiness_zone", "environment", "text", None, "Hardiness zone designation.", diagram=True, filterable=True, max_length=40),
    # Environment: ecological indicator indices (Trefle, Ellenberg-like scales).
    _p("light_index", "environment", "integer", "index", "Light requirement index from 0 (no light) to 10 (very intense insolation).", filterable=True, **_INDEX10),
    _p("atmospheric_humidity_index", "environment", "integer", "index", "Required atmospheric humidity index from 0 to 10.", filterable=True, **_INDEX10),
    _p("soil_humidity_index", "environment", "integer", "index", "Soil moisture indicator; Ellenberg-style moisture scale up to 12 (inundated).", filterable=True, min_value=0, max_value=12),
    _p("soil_nutrient_index", "environment", "integer", "index", "Soil nutrient (nitrogen) requirement index from 0 to 10.", filterable=True, **_INDEX10),
    _p("soil_salinity_index", "environment", "integer", "index", "Salinity tolerance index from 0 (none) to 10.", filterable=True, **_INDEX10),
    _p("soil_texture_index", "environment", "integer", "index", "Soil texture index from 0 (clay) to 10 (rock).", **_INDEX10),
    _p("frost_tolerance", "environment", "text", None, "Frost tolerance class.", filterable=True, max_length=60),
    _p("climate_zones", "environment", "text_list", None, "Compatible climate classes (for example Koeppen codes).", max_items=40, max_length=20),
    _p("water_requirement", "environment", "text", None, "Water requirement class.", max_length=60),
    # Growth characteristics.
    _p("min_height_cm", "growth", "number", "cm", "Minimum mature height.", min_value=0, max_value=15000),
    _p("avg_height_cm", "growth", "number", "cm", "Average mature height.", diagram=True, filterable=True, min_value=0, max_value=15000),
    _p("max_height_cm", "growth", "number", "cm", "Maximum mature height.", filterable=True, min_value=0, max_value=15000),
    _p("max_width_cm", "growth", "number", "cm", "Maximum spread (width) of a mature plant.", filterable=True, min_value=0, max_value=10000),
    _p("min_root_depth_cm", "growth", "number", "cm", "Minimum root depth.", filterable=True, min_value=0, max_value=10000),
    _p("max_root_depth_cm", "growth", "number", "cm", "Maximum root depth.", min_value=0, max_value=10000),
    _p("growth_rate", "growth", "text", None, "Growth rate.", allowed_values=("slow", "moderate", "rapid"), filterable=True),
    _p("growth_habit", "growth", "text", None, "General growth habit (for example tree, shrub, forb/herb).", filterable=True, max_length=120),
    _p("growth_form", "growth", "text", None, "Growth form (for example single stem, rhizomatous).", max_length=120),
    _p("biological_type", "growth", "text", None, "Raunkiaer life form.", max_length=120),
    _p("ligneous_type", "growth", "text", None, "Ligneous type.", max_length=60),
    _p("duration", "growth", "text_list", None, "Life cycle duration.", allowed_values=("annual", "biennial", "perennial"), filterable=True, max_items=3),
    _p("lifespan_years", "growth", "number", "years", "Typical lifespan.", min_value=0, max_value=5000),
    _p("crop_cycle_min_days", "growth", "integer", "days", "Minimum crop cycle length.", diagram=True, min_value=1, max_value=36500),
    _p("crop_cycle_max_days", "growth", "integer", "days", "Maximum crop cycle length.", diagram=True, min_value=1, max_value=36500),
    _p("days_to_harvest", "growth", "integer", "days", "Average days from planting to harvest.", filterable=True, min_value=1, max_value=36500),
    _p("maturity_years", "growth", "number", "years", "Years until maturity.", min_value=0, max_value=500),
    _p("growth_months", "growth", "month_list", None, "Months of active growth (1-12).", diagram=True),
    _p("bloom_months", "growth", "month_list", None, "Flowering months (1-12)."),
    _p("fruit_months", "growth", "month_list", None, "Fruiting months (1-12).", diagram=True),
    _p("harvest_months", "growth", "month_list", None, "Harvest months (1-12)."),
    _p("area_m2", "growth", "number", "m2", "Ground area occupied by one mature plant.", diagram=True, min_value=0, max_value=100000),
    _p("sowing_notes", "growth", "text", None, "Sowing instructions from the source.", max_length=4000),
    _p("growth_description", "growth", "text", None, "Growth description from the source.", max_length=4000),
    # Morphology.
    _p("flower_colors", "morphology", "text_list", None, "Flower colors.", max_length=40),
    _p("flower_conspicuous", "morphology", "boolean", None, "Whether flowers are conspicuous."),
    _p("flower_sexuality", "morphology", "text", None, "Flower sexuality.", max_length=60),
    _p("inflorescence_type", "morphology", "text", None, "Inflorescence type.", max_length=60),
    _p("foliage_texture", "morphology", "text", None, "Foliage texture.", allowed_values=("fine", "medium", "coarse")),
    _p("foliage_colors", "morphology", "text_list", None, "Foliage colors.", max_length=40),
    _p("leaf_retention", "morphology", "boolean", None, "Whether leaves are retained year-round."),
    _p("fruit_colors", "morphology", "text_list", None, "Fruit or seed colors.", max_length=40),
    _p("fruit_conspicuous", "morphology", "boolean", None, "Whether fruits or seeds are conspicuous."),
    _p("fruit_shape", "morphology", "text", None, "Fruit or seed shape.", max_length=60),
    _p("seed_persistence", "morphology", "boolean", None, "Whether seeds persist on the plant."),
    # Syntropic farming.
    _p("stratum", "syntropic", "text", None, "Vertical stratum occupied in a syntropic system.", filterable=True, max_length=60),
    _p("succession_stage", "syntropic", "text", None, "Successional stage.", filterable=True, max_length=60),
    _p("shade_tolerance", "syntropic", "text", None, "Shade tolerance class.", filterable=True, max_length=60),
    _p("canopy_shape", "syntropic", "text", None, "Canopy shape.", max_length=60),
    _p("canopy_density", "syntropic", "text", None, "Canopy density.", max_length=60),
    _p("row_spacing_cm", "syntropic", "number", "cm", "Recommended row spacing.", min_value=0, max_value=10000),
    _p("plant_spacing_cm", "syntropic", "number", "cm", "Recommended in-row plant spacing.", min_value=0, max_value=10000),
    _p("min_spacing_cm", "syntropic", "number", "cm", "Minimum plant spacing.", min_value=0, max_value=10000),
    _p("root_competition", "syntropic", "text", None, "Root competitiveness class.", max_length=60),
    _p("nitrogen_fixation", "syntropic", "text", None, "Nitrogen fixation capacity.", allowed_values=("none", "low", "medium", "high"), filterable=True),
    _p("biomass_production", "syntropic", "text", None, "Biomass production class.", max_length=60),
    _p("ecological_functions", "syntropic", "text_list", None, "Ecological functions (for example pollinator support).", max_length=80),
    _p("typical_share_pct", "syntropic", "number", "%", "Typical share of a planting.", min_value=0, max_value=100),
    # Production.
    _p("edible", "production", "boolean", None, "Whether any part of the plant is edible.", filterable=True),
    _p("edible_parts", "production", "text_list", None, "Edible plant parts.", filterable=True, max_length=40, max_items=20),
    _p("vegetable", "production", "boolean", None, "Whether the plant is grown as a vegetable.", filterable=True),
    _p("expected_yield_kg", "production", "number", "kg/plant/year", "Expected yield per plant and year.", min_value=0, max_value=100000),
    _p("calories_per_kg", "production", "number", "kcal/kg", "Food energy of the edible part.", filterable=True, min_value=0, max_value=9500),
    _p("harvest_frequency", "production", "text", None, "Harvest frequency.", max_length=120),
    _p("productive_lifespan_years", "production", "number", "years", "Productive lifespan.", min_value=0, max_value=5000),
    _p("purpose", "production", "text_list", None, "Uses or purposes of the plant.", max_length=80),
    _p("toxicity", "production", "text", None, "Toxicity class.", max_length=60),
    # Distribution.
    _p("distribution_summary", "distribution", "text", None, "Native range summary as published by the source.", max_length=2000),
]

PROPERTIES: dict[str, PropertyDefinition] = {}
for _order, _definition in enumerate(_DEFINITIONS, start=1):
    object.__setattr__(_definition, "sort_order", _order)
    if _definition.category not in CATEGORIES or _definition.value_type not in VALUE_TYPES:
        raise RuntimeError(f"Invalid property definition {_definition.code}")
    if _definition.code in PROPERTIES:
        raise RuntimeError(f"Duplicate property code {_definition.code}")
    PROPERTIES[_definition.code] = _definition

COLUMN_PROPERTIES = tuple(p for p in PROPERTIES.values() if p.column)
FILTERABLE = {p.code: p for p in PROPERTIES.values() if p.filterable}


def get(code: str) -> PropertyDefinition:
    try:
        return PROPERTIES[code]
    except KeyError:
        raise KeyError(code) from None


def select(categories=(), codes=()) -> list[PropertyDefinition]:
    """Return definitions filtered by categories and codes (both optional)."""
    unknown = [c for c in categories if c not in CATEGORIES] + [c for c in codes if c not in PROPERTIES]
    if unknown:
        raise ValueError(f"Unknown property selector: {', '.join(sorted(unknown))}")
    result = list(PROPERTIES.values())
    if categories:
        result = [p for p in result if p.category in categories]
    if codes:
        result = [p for p in result if p.code in codes]
    return result


def _sql_literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, tuple):
        if not value:
            return "'{}'::text[]"
        return "ARRAY[" + ", ".join(_sql_literal(v) for v in value) + "]::text[]"
    return "'" + str(value).replace("'", "''") + "'"


def emit_reference_sql() -> str:
    """Generate the repeatable reference-data migration."""
    lines = [
        "-- GENERATED by `python -m farmplan_catalog.properties --emit-sql`; do not edit by hand.",
        "-- Repeatable: property definitions and built-in data sources are upserted.",
        "INSERT INTO plant_property (property_code, category, value_type, unit, description, min_value, max_value,",
        "    allowed_values, filterable, diagram_column, sort_order) VALUES",
    ]
    rows = []
    for p in PROPERTIES.values():
        rows.append("    (" + ", ".join(_sql_literal(v) for v in (
            p.code, p.category, p.value_type, p.unit, p.description, p.min_value, p.max_value,
            p.allowed_values, p.filterable, p.diagram, p.sort_order)) + ")")
    lines.append(",\n".join(rows))
    lines.append("ON CONFLICT (property_code) DO UPDATE SET category = EXCLUDED.category, value_type = EXCLUDED.value_type,")
    lines.append("    unit = EXCLUDED.unit, description = EXCLUDED.description, min_value = EXCLUDED.min_value,")
    lines.append("    max_value = EXCLUDED.max_value, allowed_values = EXCLUDED.allowed_values, filterable = EXCLUDED.filterable,")
    lines.append("    diagram_column = EXCLUDED.diagram_column, sort_order = EXCLUDED.sort_order;")
    lines.append("")
    from .sources import BUILTIN_SOURCES
    lines.append("INSERT INTO data_source (source_id, code, name, kind, priority, license, license_url, attribution,")
    lines.append("    homepage_url, redistribution_allowed) VALUES")
    rows = []
    for s in BUILTIN_SOURCES:
        rows.append("    (" + ", ".join(_sql_literal(v) for v in (
            s.source_id, s.code, s.name, s.kind, s.priority, s.license, s.license_url, s.attribution,
            s.homepage_url, s.redistribution_allowed)) + ")")
    lines.append(",\n".join(rows))
    # Operators may tune priorities and licensing later; only fill in missing rows.
    lines.append("ON CONFLICT (code) DO NOTHING;")
    return "\n".join(lines) + "\n"


def emit_column_sql(indent: str = "    ") -> str:
    """Column DDL for typed profile columns (used when writing migrations)."""
    return ",\n".join(f"{indent}{p.code} {p.sql_type}" for p in COLUMN_PROPERTIES)


if __name__ == "__main__":
    if sys.argv[1:] == ["--emit-sql"]:
        sys.stdout.write(emit_reference_sql())
    elif sys.argv[1:] == ["--emit-columns"]:
        sys.stdout.write(emit_column_sql() + "\n")
    else:
        sys.exit("usage: python -m farmplan_catalog.properties --emit-sql | --emit-columns")
