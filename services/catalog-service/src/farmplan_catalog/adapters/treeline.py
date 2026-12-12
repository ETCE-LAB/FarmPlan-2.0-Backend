"""Treeline CSV fixture contract for Catalog portions of LEG-03/04/15.

This is NOT verified legacy parity: the legacy source/revision, approved CSV assets,
licensing and consumer fixtures are unavailable. Only ``Typical share %`` is an
inventory-confirmed literal header; HEADER_ALIASES defines the supported fixture
synonyms, not a claim about other legacy spellings. Header matching ignores case,
BOM, whitespace and punctuation. Comma and semicolon CSV delimiters are recognized
from the explicit ID header, without sniffing or buffering data rows.

Raw payload keys are normalized headers (known aliases resolve to the keys below).
Values are exact CSV cells; ``_headers`` retains original named headers and
``_unnamed`` retains ignored empty/Unnamed columns and their cells. Unknown named
columns remain raw-only. Measurement headers must state units: lengths are m/cm,
lifespans years, energy kcal/kg or kcal/100g, shares percent. No unit is inferred
from a bare height/spacing/calories column. Numeric ranges yield midpoints; height
ranges also provide minimum/maximum. Names are never translated; German is the
preferred display name, then English. The explicit ID is kept case-sensitively as
record_ref and treeline_source_id, independently of the registered dataset source.

Category has no approved registry counterpart and stays in Bronze with an issue.
Hardiness lists are stored as COMPLETE semicolon-joined text, never just one zone;
original contains the parsed list/count. The scalar registry cannot support zone
membership filtering; an issue makes this limitation explicit. No temperatures
are inferred. Source approval, path confinement, authorization, duplicate-ID
rejection and upserts belong to registration/pipeline, not this format adapter.
Duplicate IDs are emitted unchanged for that existing pipeline policy, keeping
streaming memory bounded to one row, including when resuming by record position.
"""
from __future__ import annotations

import csv
import re
from decimal import Decimal
from pathlib import Path

from .. import properties
from ..normalize import UNKNOWN, InvalidValue, canonical_key, clean_text, normalize_value
from .base import (DatasetAdapter, DatasetFormatError, Issue, NameEntry, NormalizedPlant,
                   ObservationInput, RawRecord, RecordRejected, Reference)


# Keys and synonyms are normalized spellings. Parenthesized units normalize alike:
# "Mature height (m)" -> mature_height_m, "Typical share %" -> typical_share.
HEADER_ALIASES = {
    "source_id": ("id",),
    "name_de": ("german_name", "name_german", "german", "de"),
    "name_en": ("english_name", "name_english", "english", "en"),
    "name_latin": ("latin_name", "scientific_name", "latin"),
    "category": (),
    "stratum": ("strata",),
    "purpose": (),
    "hardiness_zone": ("hardiness_zones", "hardiness"),
    "height_m": ("mature_height_m", "height_mature_m"),
    "height_cm": ("mature_height_cm", "height_mature_cm"),
    "lifespan_years": ("lifespan",),  # This fixture alias explicitly means years.
    "calories_kcal_kg": ("calories_per_kg", "calories_kcal_per_kg"),
    "calories_kcal_100g": ("calories_per_100g", "calories_kcal_per_100g"),
    "recommended_spacing_m": ("spacing_m",),
    "recommended_spacing_cm": ("spacing_cm",),
    "minimum_spacing_m": ("min_spacing_m",),
    "minimum_spacing_cm": ("min_spacing_cm",),
    "typical_share": ("typical_share_pct",),
}
_ALIASES = {alias: key for key, aliases in HEADER_ALIASES.items() for alias in (key, *aliases)}
_MISSING = frozenset(("", "-", "–", "—", "?", "n/a", "na", "none", "null", "unknown"))
_NUMBER = r"[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)"
_RANGE = re.compile(rf"^({_NUMBER})(?:\s*[-–—]\s*({_NUMBER}))?$")
# (header key, registry property, source unit, scale to that unit)
NUMERIC_FIELDS = (
    ("height_m", "avg_height_cm", "m", 1),
    ("height_cm", "avg_height_cm", "cm", 1),
    ("lifespan_years", "lifespan_years", "years", 1),
    ("calories_kcal_kg", "calories_per_kg", "kcal/kg", 1),
    ("calories_kcal_100g", "calories_per_kg", "kcal/kg", 10),
    ("recommended_spacing_m", "plant_spacing_cm", "m", 1),
    ("recommended_spacing_cm", "plant_spacing_cm", "cm", 1),
    ("minimum_spacing_m", "min_spacing_cm", "m", 1),
    ("minimum_spacing_cm", "min_spacing_cm", "cm", 1),
    ("typical_share", "typical_share_pct", "%", 1),
)
# Multiple columns feeding the same observation must not silently overwrite it.
_EXCLUSIVE = (
    ("height_m", "height_cm"),
    ("calories_kcal_kg", "calories_kcal_100g"),
    ("recommended_spacing_m", "recommended_spacing_cm"),
    ("minimum_spacing_m", "minimum_spacing_cm"),
)


def _header(value: str) -> str:
    key = re.sub(r"[^\w]+", "_", value.lstrip("\ufeff").strip().lower()).strip("_")
    return _ALIASES.get(key, key)


def _ignored(header: str) -> bool:
    return not header or bool(re.fullmatch(r"unnamed(?:_\d+)*", header))


def _columns(headers: list[str]) -> list[str | None]:
    keys, seen = [], set()
    for header in headers:
        if "\x00" in header:
            raise DatasetFormatError("CSV header contains an invalid character")
        key = _header(header)
        if _ignored(key):
            keys.append(None)
            continue
        if key in seen:
            raise DatasetFormatError("CSV contains duplicate normalized/alias headers")
        keys.append(key)
        seen.add(key)
    if "source_id" not in seen:
        raise DatasetFormatError("CSV requires an explicit source_id (or ID) header")
    if any(len(seen.intersection(group)) > 1 for group in _EXCLUSIVE):
        raise DatasetFormatError("CSV contains conflicting measurement columns")
    return keys


def _absent(value: str | None) -> bool:
    return value is None or value.strip().lower() in _MISSING


def _source_id(primary: dict) -> str:
    value = primary.get("source_id")
    if not isinstance(value, str) or _absent(value):
        raise RecordRejected("missing_id", "CSV record requires an explicit source_id")
    # Do not generate IDs from row positions/names, change case or drop leading zeros.
    return value.strip()


def _rejection(reason, position, external_id=None):
    error = RecordRejected(reason, f"CSV record rejected: {reason}")
    error.position, error.external_id = position, external_id
    return error


class TreelineAdapter(DatasetAdapter):
    name = "treeline"
    roles = ("records",)
    primary_role = "records"

    def iter_records(self, role, path: Path, start_position: int = 0):
        if role not in self.roles:
            raise DatasetFormatError(f"unknown role {role}")
        if isinstance(start_position, bool) or not isinstance(start_position, int) or start_position < 0:
            raise DatasetFormatError("start_position must be a nonnegative integer")
        try:
            with open(path, encoding="utf-8-sig", newline="") as handle:
                # Try only the two documented dialects, consuming headers, never rows.
                for delimiter in (",", ";"):
                    handle.seek(0)
                    reader = csv.reader(handle, delimiter=delimiter, strict=True)
                    try:
                        headers = next(reader, [])
                    except csv.Error:
                        continue
                    if "source_id" in {_header(h) for h in headers}:
                        break
                else:
                    raise DatasetFormatError("CSV requires an explicit source_id (or ID) header")
                keys = _columns(headers)
                for position, cells in enumerate(reader):
                    if position < start_position or not cells or all(not c.strip() for c in cells):
                        continue
                    if len(cells) != len(keys):
                        yield _rejection("column_count", position)
                        continue
                    if any("\x00" in cell for cell in cells):
                        yield _rejection("invalid_character", position)
                        continue
                    payload = {key: cell for key, cell in zip(keys, cells) if key is not None}
                    payload["_headers"] = {key: h for key, h in zip(keys, headers) if key is not None}
                    payload["_unnamed"] = [{"header": h, "value": c}
                                           for key, h, c in zip(keys, headers, cells) if key is None]
                    try:
                        external_id = _source_id(payload)
                    except RecordRejected as error:
                        yield _rejection(error.reason, position)
                        continue
                    yield RawRecord(position, external_id, external_id, payload)
        except (csv.Error, UnicodeError) as error:
            # Parser messages may contain source content; do not copy them into job logs.
            raise DatasetFormatError("CSV is malformed, exceeds the CSV field limit or is not UTF-8") from error

    def link_keys(self, primary):
        return {}

    def normalize(self, primary, linked):
        if not isinstance(primary, dict):
            raise RecordRejected("empty_group", "no CSV record to normalize")
        source_id = _source_id(primary)
        scientific = self._name(primary.get("name_latin"), 300)
        if scientific is None:
            raise RecordRejected("missing_scientific_name", "CSV record requires a Latin/scientific name")
        german = self._name(primary.get("name_de"), 200)
        english = self._name(primary.get("name_en"), 200)
        plant = NormalizedPlant(source_id, canonical_key(scientific), scientific, german or english)
        plant.names.append(NameEntry(scientific, "scientific"))
        for name, language in ((german, "de"), (english, "en")):
            if name is not None:
                plant.names.append(NameEntry(name, "common", language))
        plant.references.append(Reference("treeline_source_id", source_id))
        if not _absent(primary.get("category")):
            plant.issues.append(Issue("unmapped_category", "category", "retained in Bronze; no registry property"))
        self._text_observation(plant, primary, "stratum", "stratum")
        self._text_observation(plant, primary, "purpose", "purpose", split=True)
        self._hardiness(plant, primary)
        if any(sum(key in primary for key in group) > 1 for group in _EXCLUSIVE):
            raise RecordRejected("conflicting_columns", "CSV record has conflicting measurement columns")
        for key, code, unit, scale in NUMERIC_FIELDS:
            self._numeric_observation(plant, primary, key, code, unit, scale)
        return plant

    @staticmethod
    def _name(raw, limit):
        if _absent(raw):
            return None
        value = clean_text(raw)
        if len(value) > limit:
            raise RecordRejected("name_too_long", "CSV name exceeds the catalog limit; retained in Bronze")
        return value

    @staticmethod
    def _original(primary, key, unit=None):
        return {"path": key, "header": primary.get("_headers", {}).get(key, key),
                "value": primary.get(key), "unit": unit}

    @staticmethod
    def _add(plant, code, value, original, unit=None):
        definition = properties.get(code)
        try:
            normalized = normalize_value(definition, value, unit)
        except InvalidValue as error:
            plant.issues.append(Issue(error.reason, code, "source value retained in Bronze"))
            return
        if normalized is not UNKNOWN:
            plant.observations.append(ObservationInput(code, normalized, definition.unit, original))

    def _text_observation(self, plant, primary, key, code, split=False):
        raw = primary.get(key)
        if _absent(raw):
            return
        value = [item.strip() for item in raw.split(";") if item.strip()] if split else raw
        self._add(plant, code, value, self._original(primary, key))

    def _hardiness(self, plant, primary):
        raw = primary.get("hardiness_zone")
        if _absent(raw):
            return
        zones = list(dict.fromkeys(clean_text(z).lower() for z in raw.split(";") if z.strip()))
        if any(_absent(zone) for zone in zones):
            plant.issues.append(Issue("unknown_hardiness_zone", "hardiness_zone", "retained in Bronze"))
            return
        original = self._original(primary, "hardiness_zone")
        original.update(zones=zones, zone_count=len(zones))
        self._add(plant, "hardiness_zone", "; ".join(zones), original)
        if len(zones) > 1:
            plant.issues.append(Issue("hardiness_list_as_text", "hardiness_zone",
                                      "all zones retained; scalar registry cannot filter list membership"))

    def _numeric_observation(self, plant, primary, key, code, unit, scale):
        raw = primary.get(key)
        if _absent(raw):
            return
        text = raw.strip()
        if unit == "%":
            text = text.removesuffix("%").strip()
        match = _RANGE.fullmatch(text)
        if match is None:
            plant.issues.append(Issue("invalid_number", code, "source value retained in Bronze"))
            return
        low = Decimal(match[1].replace(",", ".")) * scale
        high = Decimal((match[2] or match[1]).replace(",", ".")) * scale
        definition = properties.get(code)
        try:
            if low > high:
                raise InvalidValue(code, "reversed_range")
            # Validate BOTH endpoints: a plausible midpoint must not hide an invalid bound.
            for bound in (low, high):
                normalize_value(definition, bound, unit)
            if low == 0 and code in ("avg_height_cm", "lifespan_years", "plant_spacing_cm", "min_spacing_cm"):
                raise InvalidValue(code, "zero_placeholder")
        except InvalidValue as error:
            plant.issues.append(Issue(error.reason, code, "source value retained in Bronze"))
            return
        original = self._original(primary, key, "kcal/100g" if scale == 10 else unit)
        self._add(plant, code, (low + high) / 2, original, unit)
        if code == "avg_height_cm" and match[2] is not None:
            self._add(plant, "min_height_cm", low, original.copy(), unit)
            self._add(plant, "max_height_cm", high, original.copy(), unit)
