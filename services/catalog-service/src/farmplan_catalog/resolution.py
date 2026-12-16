"""Deterministic conflict resolution and canonical (algorithm-ready) plant profiles.

Several sources may provide a value for the same plant property. The canonical value
is the first observation in this total order:

1. higher source priority (`data_source.priority`; official > community > trefle > user),
2. higher quality/confidence (unknown quality sorts last),
3. more recent `recorded_at`,
4. higher observation id (final, unique tie-breaker).

Only observations in an eligible status participate (`active` for the published
catalog; owner overlays additionally include the owner's `private`/`pending` values).
Source values are never modified; resolution only selects.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from . import properties


@dataclass(frozen=True)
class Observation:
    observation_id: int
    property_code: str
    value: object
    unit: str | None
    source: str
    source_priority: int
    source_kind: str
    quality: int | None
    recorded_at: datetime
    status: str = "active"

    @property
    def verified(self) -> bool:
        return self.source_kind in ("official", "community")


@dataclass(frozen=True)
class Resolved:
    code: str
    value: object
    unit: str | None
    source: str
    observation_id: int
    alternative_count: int
    verified: bool


def order_key(observation: Observation):
    quality = observation.quality if observation.quality is not None else -1
    return (-observation.source_priority, -quality, -observation.recorded_at.timestamp(), -observation.observation_id)


def resolve(observations, eligible_statuses=frozenset({"active"})) -> dict[str, Resolved]:
    grouped: dict[str, list[Observation]] = {}
    for observation in observations:
        if observation.status in eligible_statuses and observation.property_code in properties.PROPERTIES:
            grouped.setdefault(observation.property_code, []).append(observation)
    resolved = {}
    for code, candidates in grouped.items():
        candidates.sort(key=order_key)
        winner = candidates[0]
        resolved[code] = Resolved(code=code, value=winner.value, unit=winner.unit, source=winner.source,
                                  observation_id=winner.observation_id, alternative_count=len(candidates) - 1,
                                  verified=winner.verified)
    return resolved


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def build_profile(identity: dict, resolved: dict[str, Resolved], names=(), references=(), distributions=()) -> tuple[dict, str]:
    """Return the canonical profile document and its content hash.

    The hash covers everything that is published in a catalog version (identity,
    resolved properties with provenance, names, references and distribution) but no
    timestamps, so unchanged plants are not duplicated into new versions.
    """
    props = {}
    for definition in properties.PROPERTIES.values():
        item = resolved.get(definition.code)
        if item is not None:
            props[definition.code] = {
                "value": item.value, "unit": definition.unit, "source": item.source,
                "observation_id": item.observation_id, "alternatives": item.alternative_count,
                "verified": item.verified,
            }
    unknown = [code for code in properties.PROPERTIES if code not in props]
    profile = {
        "schema": 1,
        "identity": {key: identity.get(key) for key in (
            "scientific_name", "common_name", "family", "family_common_name", "genus", "rank", "author",
            "publication_year", "bibliography", "origin")},
        "properties": props,
        "unknown": unknown,
        "sources": sorted({item.source for item in resolved.values()} | {n.get("source") for n in names if n.get("source")}),
        "names": sorted(names, key=lambda n: (n["kind"], n.get("language") or "", n["name"], canonical_json(n))),
        "references": sorted(references, key=lambda r: (r["source"], r["id_type"], r["external_id"], canonical_json(r))),
        "distributions": sorted(distributions, key=lambda d: (
                    d["establishment"], d.get("region_code") or "", d["region"], canonical_json(d))),
    }
    digest = hashlib.sha256(canonical_json(profile).encode("utf-8")).hexdigest()
    return profile, digest


def column_values(resolved: dict[str, Resolved]) -> dict[str, object]:
    """Typed column values for `plant`/`plant_version` (None = unknown)."""
    values = {}
    for definition in properties.COLUMN_PROPERTIES:
        item = resolved.get(definition.code)
        value = item.value if item is not None else None
        if isinstance(value, list):
            value = list(value)
        values[definition.code] = value
    return values
