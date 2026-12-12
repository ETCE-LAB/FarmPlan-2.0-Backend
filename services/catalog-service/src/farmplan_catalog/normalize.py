"""Value normalization: units, names, months and registry validation.

`normalize_value` returns `UNKNOWN` for absent values (None, empty strings, empty lists)
so that missing information stays explicitly unknown; it never substitutes zero, false
or any other default. Invalid values raise `InvalidValue` with a stable reason code.
"""
from __future__ import annotations

import math
import re
import unicodedata
from decimal import Decimal

from .properties import PropertyDefinition


class _Unknown:
    __slots__ = ()

    def __repr__(self):
        return "UNKNOWN"

    def __bool__(self):
        return False


UNKNOWN = _Unknown()


class InvalidValue(ValueError):
    def __init__(self, code: str, reason: str, detail: str = ""):
        super().__init__(f"{code}: {reason}{' (' + detail + ')' if detail else ''}")
        self.code = code
        self.reason = reason


_UNIT_ALIASES = {
    "": "", "cm": "cm", "centimeter": "cm", "centimetre": "cm", "mm": "mm", "millimeter": "mm", "millimetre": "mm",
    "m": "m", "meter": "m", "metre": "m", "in": "in", "inch": "in", "inches": "in", "ft": "ft", "feet": "ft", "foot": "ft",
    "degc": "degC", "°c": "degC", "c": "degC", "celsius": "degC", "deg_c": "degC",
    "degf": "degF", "°f": "degF", "f": "degF", "fahrenheit": "degF", "deg_f": "degF",
    "mm/year": "mm", "mm/yr": "mm", "in/year": "in", "cm/year": "cm",
}
_LENGTH_TO_CM = {"mm": Decimal("0.1"), "cm": Decimal(1), "m": Decimal(100), "in": Decimal("2.54"), "ft": Decimal("30.48")}
_LENGTH_TO_MM = {"mm": Decimal(1), "cm": Decimal(10), "m": Decimal(1000), "in": Decimal("25.4"), "ft": Decimal("304.8")}
MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


def clean_text(value: str) -> str:
    """Unicode NFC, trimmed, internal whitespace collapsed."""
    return " ".join(unicodedata.normalize("NFC", value).split())


def canonical_key(scientific_name: str) -> str:
    """Deterministic identity key used for duplicate detection across sources."""
    text = unicodedata.normalize("NFKC", scientific_name).replace("×", " x ").lower()
    return " ".join(text.split())


def sort_key(name: str) -> str:
    return canonical_key(name)


def convert_number(definition: PropertyDefinition, value: Decimal, unit: str | None) -> Decimal:
    raw_unit = (unit or "").strip()
    alias = _UNIT_ALIASES.get(raw_unit.lower())
    target = definition.unit
    if target == "cm":
        source = alias if alias in _LENGTH_TO_CM else ("cm" if alias == "" else None)
        if source is None:
            raise InvalidValue(definition.code, "unsupported_unit", raw_unit)
        return value * _LENGTH_TO_CM[source]
    if target == "mm/year":
        source = alias if alias in _LENGTH_TO_MM else ("mm" if alias == "" else None)
        if source is None:
            raise InvalidValue(definition.code, "unsupported_unit", raw_unit)
        return value * _LENGTH_TO_MM[source]
    if target == "degC":
        if alias in ("", "degC"):
            return value
        if alias == "degF":
            return (value - 32) * Decimal(5) / Decimal(9)
        raise InvalidValue(definition.code, "unsupported_unit", raw_unit)
    # Dimensionless or fixed units: only the canonical unit (or none) is accepted.
    if raw_unit and raw_unit != target and alias != "":
        raise InvalidValue(definition.code, "unsupported_unit", raw_unit)
    return value


def _number(definition: PropertyDefinition, value, unit) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        raise InvalidValue(definition.code, "not_a_number")
    try:
        number = Decimal(str(value).strip().replace(",", ".")) if isinstance(value, str) else Decimal(str(value))
    except ArithmeticError:
        raise InvalidValue(definition.code, "not_a_number") from None
    if not number.is_finite() or (isinstance(value, float) and not math.isfinite(value)):
        raise InvalidValue(definition.code, "not_finite")
    number = convert_number(definition, number, unit)
    if definition.min_value is not None and number < Decimal(str(definition.min_value)):
        raise InvalidValue(definition.code, "out_of_range", f"< {definition.min_value}")
    if definition.max_value is not None and number > Decimal(str(definition.max_value)):
        raise InvalidValue(definition.code, "out_of_range", f"> {definition.max_value}")
    return number


def _text(definition: PropertyDefinition, value, lowercase: bool) -> str:
    if not isinstance(value, str):
        raise InvalidValue(definition.code, "not_text")
    text = clean_text(value)
    if lowercase:
        text = text.lower()
    if len(text) > definition.max_length:
        raise InvalidValue(definition.code, "too_long")
    if definition.allowed_values and text.lower() not in definition.allowed_values:
        raise InvalidValue(definition.code, "not_allowed", text[:40])
    return text.lower() if definition.allowed_values else text


def _month(definition: PropertyDefinition, value) -> int:
    if isinstance(value, str):
        key = value.strip().lower()[:3]
        if key in MONTHS:
            return MONTHS[key]
        if value.strip().isdigit():
            value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 12:
        raise InvalidValue(definition.code, "invalid_month")
    return value


def normalize_value(definition: PropertyDefinition, value, unit: str | None = None):
    """Validate and convert a source value into the canonical representation.

    Returns UNKNOWN for absent values. Numbers are returned as Decimal (exact), lists
    as tuples with duplicates removed in source order (months sorted).
    """
    if value is None or (isinstance(value, str) and not value.strip()) or (isinstance(value, (list, tuple)) and not value):
        return UNKNOWN
    kind = definition.value_type
    if kind == "number":
        return _number(definition, value, unit)
    if kind == "integer":
        number = _number(definition, value, unit)
        rounded = number.to_integral_value()
        if number != rounded and definition.unit not in ("mm/year",):
            raise InvalidValue(definition.code, "not_an_integer")
        return int(rounded)
    if kind == "boolean":
        if not isinstance(value, bool):
            raise InvalidValue(definition.code, "not_boolean")
        return value
    if kind == "text":
        return _text(definition, value, lowercase=False)
    if kind == "text_list":
        if not isinstance(value, (list, tuple)):
            raise InvalidValue(definition.code, "not_a_list")
        items = []
        for item in value:
            text = _text(definition, item, lowercase=True)
            if text and text not in items:
                items.append(text)
        if len(items) > definition.max_items:
            raise InvalidValue(definition.code, "too_many_items")
        return tuple(items) if items else UNKNOWN
    if kind == "month_list":
        if not isinstance(value, (list, tuple)):
            raise InvalidValue(definition.code, "not_a_list")
        return tuple(sorted({_month(definition, item) for item in value}))
    raise InvalidValue(definition.code, "unsupported_type")


def to_json_value(value):
    """JSON-safe canonical value (Decimal -> int/float, tuples -> lists)."""
    if isinstance(value, Decimal):
        integral = value == value.to_integral_value()
        return int(value) if integral and abs(value) < 10 ** 15 else float(value)
    if isinstance(value, tuple):
        return [to_json_value(v) for v in value]
    return value


def name_or_none(value, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    text = clean_text(value)
    return text[:limit] if text else None


_SAFE_REFERENCE = re.compile(r"^[a-z][a-z0-9+.-]{1,20}:[A-Za-z0-9._~/-]{1,500}$")


def storage_reference(value: str) -> str:
    """Validate an opaque storage reference such as `media:<id>`; reject server paths."""
    text = value.strip()
    if not _SAFE_REFERENCE.fullmatch(text) or ".." in text or text.startswith(("file:", "/")):
        raise InvalidValue("file_path", "invalid_reference")
    return text
