"""Built-in catalog data sources and their default conflict-resolution priority.

Priorities decide which observation becomes the canonical value when several sources
provide one (higher wins); see `resolution.py`. Operators can change priorities in the
`data_source` table; the reference migration never overwrites existing rows.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class BuiltinSource:
    source_id: str
    code: str
    name: str
    kind: str
    priority: int
    license: str | None
    license_url: str | None
    attribution: str | None
    homepage_url: str | None
    redistribution_allowed: bool


OFFICIAL = "official"
COMMUNITY = "community"
USER = "user"
TREFLE = "trefle"

BUILTIN_SOURCES = (
    BuiltinSource("00000000-0000-4000-8000-000000000001", OFFICIAL, "FarmPlan curated catalog data", "official", 100,
                  None, None, "FarmPlan catalog administrators", None, True),
    BuiltinSource("00000000-0000-4000-8000-000000000002", COMMUNITY, "Verified community contributions", "community", 60,
                  None, None, "FarmPlan contributors", None, True),
    BuiltinSource("00000000-0000-4000-8000-000000000003", USER, "Private and unverified user data", "user", 10,
                  None, None, None, None, False),
    # Licence terms of the Trefle export are not verified yet: redistribution stays
    # disabled until an operator confirms them (see docs/catalog/data-sources.md).
    BuiltinSource("00000000-0000-4000-8000-000000000004", TREFLE, "Trefle plant dataset export", "external_dataset", 50,
                  None, None, "Trefle (trefle.io) and its upstream sources (POWO, WFO, IPNI, GBIF, TRY, USDA and others)",
                  "https://trefle.io", False),
)

SOURCE_IDS = {source.code: source.source_id for source in BUILTIN_SOURCES}
