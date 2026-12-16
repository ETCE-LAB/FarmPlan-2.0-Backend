"""Dataset adapter interface.

An adapter knows one external dataset format. It streams raw records per file role
(bronze), declares how records of different roles are associated, and maps a group of
associated raw records to a `NormalizedPlant` (silver input). Adding a data source means
adding an adapter; the pipeline, storage, versioning and APIs stay unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator


@dataclass
class NameEntry:
    name: str
    kind: str              # scientific | common | synonym
    language: str = ""
    author: str | None = None
    external_id: str | None = None


@dataclass
class Reference:
    id_type: str
    external_id: str
    url: str | None = None
    citation: str | None = None
    license: str | None = None
    license_url: str | None = None
    last_update: str | None = None


@dataclass
class ObservationInput:
    code: str
    value: object          # canonical value from normalize.normalize_value
    unit: str | None
    original: dict         # source path, value and unit exactly as supplied
    quality: int | None = None


@dataclass
class DistributionEntry:
    region: str
    region_code: str
    establishment: str


@dataclass
class Issue:
    reason: str
    property: str | None = None
    detail: str = ""


@dataclass
class NormalizedPlant:
    record_ref: str        # identifier of the source record that produced this plant
    canonical_key: str
    scientific_name: str
    common_name: str | None = None
    family: str | None = None
    family_common_name: str | None = None
    genus: str | None = None
    rank: str | None = None
    author: str | None = None
    publication_year: int | None = None
    bibliography: str | None = None
    names: list[NameEntry] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)
    observations: list[ObservationInput] = field(default_factory=list)
    distributions: list[DistributionEntry] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


@dataclass
class RawRecord:
    position: int
    external_id: str
    link_key: str | None
    payload: dict


class RecordRejected(Exception):
    """A single record cannot be used; the import continues (error isolation)."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


class DatasetFormatError(Exception):
    """A dataset file is structurally unusable; the import job fails."""


class DatasetAdapter:
    name: str = ""
    roles: tuple[str, ...] = ()
    primary_role: str = ""

    def iter_records(self, role: str, path: Path, start_position: int = 0) -> Iterator[RawRecord | RecordRejected]:
        raise NotImplementedError

    def link_keys(self, primary: dict) -> dict[str, str]:
        """Link keys of associated secondary-role records for a primary record."""
        raise NotImplementedError

    def normalize(self, primary: dict | None, linked: dict[str, dict | None]) -> NormalizedPlant:
        raise NotImplementedError
