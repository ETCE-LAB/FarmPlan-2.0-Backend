"""Trefle export adapter (`plants.json` + `plant_details.json`).

Format facts verified against the supplied export (50,000 records per file; see
docs/catalog/trefle-dataset.md):

* `summary` (`plants.json`): JSON array of species list entries; `id` is the Trefle
  species id of the list entry.
* `detail` (`plant_details.json`): JSON array of plant documents; `id` is the Trefle
  plant id and `_list_id` equals the `id` of the summary entry (1:1 association).
  `main_species` holds the resolved accepted species with growth, specifications,
  names, synonyms, distribution and upstream source references.
* Three summary entries are subspecies autonyms whose detail resolves to the parent
  species that another entry also covers; they collapse to one plant (duplicate
  detection by canonical scientific name) and the autonym is kept as a synonym.

Images are not imported into the catalog: most are "All rights reserved" and media
belongs to the Media service. They remain available in the bronze raw records.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import ijson

from .. import properties
from ..normalize import InvalidValue, UNKNOWN, canonical_key, clean_text, name_or_none, normalize_value
from .base import (DatasetAdapter, DatasetFormatError, DistributionEntry, Issue, NameEntry, NormalizedPlant,
                   ObservationInput, RawRecord, RecordRejected, Reference)

MAX_COMMON_NAMES_PER_LANGUAGE = 50
MAX_NAMES = 3000
_ID_TYPE = re.compile(r"[^a-z0-9_]+")
_LANGUAGE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8})?$")
ESTABLISHMENTS = ("native", "introduced", "doubtful", "absent", "extinct")

# (property code, path inside main_species, unit key or None)
FIELD_MAP = (
    ("abs_min_ph", ("growth", "ph_minimum"), None),
    ("abs_max_ph", ("growth", "ph_maximum"), None),
    ("light_index", ("growth", "light"), None),
    ("atmospheric_humidity_index", ("growth", "atmospheric_humidity"), None),
    ("soil_humidity_index", ("growth", "soil_humidity"), None),
    ("soil_nutrient_index", ("growth", "soil_nutriments"), None),
    ("soil_salinity_index", ("growth", "soil_salinity"), None),
    ("soil_texture_index", ("growth", "soil_texture"), None),
    ("bloom_months", ("growth", "bloom_months"), None),
    ("fruit_months", ("growth", "fruit_months"), None),
    ("growth_months", ("growth", "growth_months"), None),
    ("days_to_harvest", ("growth", "days_to_harvest"), None),
    ("row_spacing_cm", ("growth", "row_spacing", "cm"), "cm"),
    ("max_width_cm", ("growth", "spread", "cm"), "cm"),
    ("min_root_depth_cm", ("growth", "minimum_root_depth", "cm"), "cm"),
    ("abs_min_rainfall_mm", ("growth", "minimum_precipitation", "mm"), "mm"),
    ("abs_max_rainfall_mm", ("growth", "maximum_precipitation", "mm"), "mm"),
    ("sowing_notes", ("growth", "sowing"), None),
    ("growth_description", ("growth", "description"), None),
    ("avg_height_cm", ("specifications", "average_height", "cm"), "cm"),
    ("max_height_cm", ("specifications", "maximum_height", "cm"), "cm"),
    ("growth_rate", ("specifications", "growth_rate"), None),
    ("growth_habit", ("specifications", "growth_habit"), None),
    ("growth_form", ("specifications", "growth_form"), None),
    ("biological_type", ("specifications", "biological_type"), None),
    ("ligneous_type", ("specifications", "ligneous_type"), None),
    ("nitrogen_fixation", ("specifications", "nitrogen_fixation"), None),
    ("toxicity", ("specifications", "toxicity"), None),
    ("duration", ("duration",), None),
    ("edible", ("edible",), None),
    ("edible_parts", ("edible_part",), None),
    ("vegetable", ("vegetable",), None),
    ("flower_colors", ("flower", "color"), None),
    ("flower_conspicuous", ("flower", "conspicuous"), None),
    ("flower_sexuality", ("flower", "sexuality"), None),
    ("inflorescence_type", ("flower", "inflorescence_type"), None),
    ("foliage_texture", ("foliage", "texture"), None),
    ("foliage_colors", ("foliage", "color"), None),
    ("leaf_retention", ("foliage", "leaf_retention"), None),
    ("fruit_colors", ("fruit_or_seed", "color"), None),
    ("fruit_conspicuous", ("fruit_or_seed", "conspicuous"), None),
    ("fruit_shape", ("fruit_or_seed", "shape"), None),
    ("seed_persistence", ("fruit_or_seed", "seed_persistence"), None),
    ("distribution_summary", ("observations",), None),
)
# Temperatures: deg_c preferred, deg_f converted when only Fahrenheit is present.
TEMPERATURE_MAP = (
    ("abs_min_temp_c", ("growth", "minimum_temperature")),
    ("abs_max_temp_c", ("growth", "maximum_temperature")),
)


def _get(document, path):
    value = document
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _https(url):
    return url if isinstance(url, str) and url.startswith("https://") and len(url) <= 1000 else None


def _short(value, limit):
    text = name_or_none(value, limit)
    return text


class TrefleAdapter(DatasetAdapter):
    name = "trefle"
    roles = ("summary", "detail")
    primary_role = "detail"
    standalone_roles = ("summary",)

    def iter_records(self, role, path: Path, start_position: int = 0):
        if role not in self.roles:
            raise DatasetFormatError(f"unknown role {role}")
        with open(path, "rb") as handle:
            try:
                for position, item in enumerate(ijson.items(handle, "item", use_float=True)):
                    if position < start_position:
                        continue
                    record_id = item.get("id") if isinstance(item, dict) else None
                    if not isinstance(record_id, int) or isinstance(record_id, bool):
                        rejection = RecordRejected("missing_id", f"{role} record has no integer id")
                        rejection.position, rejection.external_id = position, None
                        yield rejection
                        continue
                    link = record_id if role == "summary" else item.get("_list_id")
                    if not isinstance(link, int) or isinstance(link, bool):
                        rejection = RecordRejected("missing_link", "detail record has no integer _list_id")
                        rejection.position, rejection.external_id = position, str(record_id)
                        yield rejection
                        continue
                    yield RawRecord(position=position, external_id=str(record_id), link_key=str(link), payload=item)
            except ijson.common.IncompleteJSONError as error:
                raise DatasetFormatError(f"{role} file is not a complete JSON array") from error
            except ijson.JSONError as error:
                raise DatasetFormatError(f"{role} file is not valid JSON") from error

    def link_keys(self, primary):
        return {"summary": str(primary.get("_list_id"))}

    # ------------------------------------------------------------------ mapping
    def normalize(self, primary, linked):
        summary = linked.get("summary")
        if primary is None:
            if summary is None:
                raise RecordRejected("empty_group", "no records to normalize")
            return self._normalize_summary_only(summary)
        species = primary.get("main_species")
        if not isinstance(species, dict):
            species = {}
        scientific = name_or_none(species.get("scientific_name") or primary.get("scientific_name"))
        if not scientific:
            raise RecordRejected("missing_scientific_name", "record has no scientific name")
        record_ref = str(primary["id"])
        family_doc = primary.get("family") if isinstance(primary.get("family"), dict) else {}
        plant = NormalizedPlant(
            record_ref=record_ref,
            canonical_key=canonical_key(scientific),
            scientific_name=scientific,
            common_name=_short(species.get("common_name") or primary.get("common_name"), 200),
            family=_short(species.get("family") or family_doc.get("name"), 120),
            family_common_name=_short(species.get("family_common_name") or family_doc.get("common_name"), 120),
            genus=_short(species.get("genus"), 120),
            rank=_short(species.get("rank"), 40),
            author=_short(species.get("author") or primary.get("author"), 300),
            bibliography=_short(species.get("bibliography") or primary.get("bibliography"), 1000),
        )
        self._year(plant, species.get("year", primary.get("year")))
        self._names(plant, primary, species, summary)
        self._references(plant, primary, species, family_doc)
        self._observations(plant, species)
        self._distributions(plant, species)
        return plant

    def _normalize_summary_only(self, summary):
        scientific = name_or_none(summary.get("scientific_name"))
        if not scientific:
            raise RecordRejected("missing_scientific_name", "summary record has no scientific name")
        plant = NormalizedPlant(
            record_ref=f"summary:{summary['id']}",
            canonical_key=canonical_key(scientific),
            scientific_name=scientific,
            common_name=_short(summary.get("common_name"), 200),
            family=_short(summary.get("family"), 120),
            family_common_name=_short(summary.get("family_common_name"), 120),
            genus=_short(summary.get("genus"), 120),
            rank=_short(summary.get("rank"), 40),
            author=_short(summary.get("author"), 300),
            bibliography=_short(summary.get("bibliography"), 1000),
        )
        self._year(plant, summary.get("year"))
        plant.names.append(NameEntry(scientific, "scientific"))
        if plant.common_name:
            plant.names.append(NameEntry(plant.common_name, "common", "en"))
        plant.references.append(Reference("trefle_species", str(summary["id"])))
        if isinstance(summary.get("slug"), str):
            plant.references.append(Reference("trefle_slug", summary["slug"][:200]))
        return plant

    @staticmethod
    def _year(plant, year):
        if year is None:
            return
        if isinstance(year, int) and not isinstance(year, bool) and 1500 <= year <= date.today().year + 1:
            plant.publication_year = year
        else:
            plant.issues.append(Issue("out_of_range", "publication_year", str(year)[:20]))

    @staticmethod
    def _names(plant, primary, species, summary):
        seen = set()

        def add(entry):
            key = (entry.kind, entry.language, entry.name.lower())
            if key not in seen and len(plant.names) < MAX_NAMES:
                seen.add(key)
                plant.names.append(entry)

        add(NameEntry(plant.scientific_name, "scientific"))
        if plant.common_name:
            add(NameEntry(plant.common_name, "common", "en"))
        common_names = species.get("common_names")
        if isinstance(common_names, dict):
            for language, names in sorted(common_names.items()):
                language = language.lower() if isinstance(language, str) else ""
                if language and not _LANGUAGE.fullmatch(language):
                    language = ""
                if isinstance(names, list):
                    for name in names[:MAX_COMMON_NAMES_PER_LANGUAGE]:
                        text = _short(name, 200)
                        if text:
                            add(NameEntry(text, "common", language))
        for alternative in (primary.get("scientific_name"), summary.get("scientific_name") if summary else None):
            text = _short(alternative, 300)
            if text and text.lower() != plant.scientific_name.lower():
                add(NameEntry(text, "synonym"))
        synonyms = species.get("synonyms")
        if isinstance(synonyms, list):
            for synonym in synonyms:
                if isinstance(synonym, dict):
                    text = _short(synonym.get("name"), 300)
                    if text:
                        synonym_id = synonym.get("id")
                        add(NameEntry(text, "synonym", "", _short(synonym.get("author"), 300),
                                      str(synonym_id) if isinstance(synonym_id, int) else None))

    @staticmethod
    def _references(plant, primary, species, family_doc):
        def add(id_type, value, **extra):
            if value is None or isinstance(value, bool):
                return
            text = str(value).strip()[:300]
            if text:
                plant.references.append(Reference(id_type, text, **extra))

        add("trefle_plant", primary.get("id"))
        add("trefle_species", species.get("id", primary.get("main_species_id")))
        add("trefle_slug", species.get("slug") or primary.get("slug"))
        add("trefle_genus", species.get("genus_id", primary.get("genus_id")))
        add("trefle_family", family_doc.get("id"))
        sources = species.get("sources") if isinstance(species.get("sources"), list) else []
        for source in sources:
            if not isinstance(source, dict):
                continue
            id_type = _ID_TYPE.sub("_", str(source.get("name") or "").strip().lower()).strip("_")[:40]
            if not id_type:
                continue
            add(id_type, source.get("id"), url=_https(source.get("url")),
                citation=_short(source.get("citation"), 1000), license=_short(source.get("licence"), 100),
                license_url=_https(source.get("licence_url")), last_update=_short(source.get("last_update"), 40))

    @staticmethod
    def _observations(plant, species):
        def add(code, raw, unit, path):
            definition = properties.get(code)
            try:
                value = normalize_value(definition, raw, unit)
            except InvalidValue as error:
                plant.issues.append(Issue(error.reason, code, str(raw)[:40]))
                return
            if value is UNKNOWN:
                return
            if definition.value_type in ("number", "integer") and value == 0 and code in _POSITIVE:
                # A zero spacing, height or depth is a data-entry placeholder, not a fact.
                plant.issues.append(Issue("zero_placeholder", code))
                return
            plant.observations.append(ObservationInput(
                code=code, value=value, unit=definition.unit,
                original={"path": "main_species." + ".".join(path), "value": raw, "unit": unit}))

        for code, path, unit in FIELD_MAP:
            raw = _get(species, path)
            if isinstance(raw, str) and code in ("growth_rate", "nitrogen_fixation", "growth_habit"):
                raw = raw.strip()
            add(code, raw, unit, path)
        for code, path in TEMPERATURE_MAP:
            node = _get(species, path)
            if isinstance(node, dict):
                if node.get("deg_c") is not None:
                    add(code, node["deg_c"], "degC", path + ("deg_c",))
                elif node.get("deg_f") is not None:
                    add(code, node["deg_f"], "degF", path + ("deg_f",))

    @staticmethod
    def _distributions(plant, species):
        seen = set()
        detailed = species.get("distributions")
        if isinstance(detailed, dict):
            for establishment in ESTABLISHMENTS:
                for region in detailed.get(establishment) or []:
                    if isinstance(region, dict) and _short(region.get("name"), 200):
                        code = region.get("tdwg_code") if isinstance(region.get("tdwg_code"), str) else ""
                        key = (establishment, code[:10], clean_text(region["name"])[:200])
                        if key not in seen:
                            seen.add(key)
                            plant.distributions.append(DistributionEntry(key[2], key[1], establishment))
        simple = species.get("distribution")
        if isinstance(simple, dict):
            for establishment in ESTABLISHMENTS:
                for region in simple.get(establishment) or []:
                    name = _short(region, 200)
                    if name and not any(d.region == name and d.establishment == establishment for d in plant.distributions):
                        key = (establishment, "", name)
                        if key not in seen:
                            seen.add(key)
                            plant.distributions.append(DistributionEntry(name, "", establishment))


_POSITIVE = {"row_spacing_cm", "max_width_cm", "min_root_depth_cm", "avg_height_cm", "max_height_cm", "days_to_harvest"}
