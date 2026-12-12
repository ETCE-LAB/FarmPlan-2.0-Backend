"""Dataset registration shared by the gRPC API and the admin CLI."""
from __future__ import annotations

import re
import uuid
from pathlib import PurePosixPath

import asyncpg

from . import db
from .adapters import ADAPTERS, get_adapter
from .errors import AlreadyExists, InvalidArgument, NotFound

_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ROLE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
DATASET_COLUMNS = ("d.dataset_id, s.code AS source, d.adapter, d.name, d.version_label, d.status, d.files, d.checksum, "
                   "d.record_counts, d.license, d.license_url, d.attribution, d.redistribution_allowed, d.registered_at, "
                   "d.validated_at, d.registered_by")


def validate_files(adapter_name: str, files: list[dict]) -> list[dict]:
    if adapter_name not in ADAPTERS:
        raise InvalidArgument("adapter", "unknown_adapter")
    adapter = get_adapter(adapter_name)
    result, roles = [], set()
    for index, entry in enumerate(files):
        role, path = (entry.get("role") or "").strip(), (entry.get("path") or "").strip()
        if not _ROLE.fullmatch(role) or role in roles:
            raise InvalidArgument(f"files[{index}].role", "invalid_role")
        parts = PurePosixPath(path).parts
        if (not path or len(path) > 500 or path.startswith("/") or "\\" in path or ".." in parts
                or any(p.startswith(".") for p in parts)):
            # Only paths relative to the operator-configured dataset root are accepted.
            raise InvalidArgument(f"files[{index}].path", "invalid_path")
        roles.add(role)
        clean = {"role": role, "path": path}
        if entry.get("sha256") is not None:
            digest = entry["sha256"]
            if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
                raise InvalidArgument(f"files[{index}].sha256", "invalid_checksum")
            clean["sha256"] = digest.lower()
        if entry.get("size_bytes") is not None:
            size = entry["size_bytes"]
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise InvalidArgument(f"files[{index}].size_bytes", "invalid_size")
            clean["size_bytes"] = size
        result.append(clean)
    missing = [role for role in adapter.roles if role not in roles]
    if missing:
        raise InvalidArgument("files", "missing_role", f"Missing file roles: {', '.join(missing)}")
    return result


async def register(conn, *, source: str, adapter: str, name: str, version_label: str, files: list[dict],
                   license=None, license_url=None, attribution=None, redistribution_allowed=False, registered_by=None):
    name = (name or "").strip()
    if not 1 <= len(name) <= 200:
        raise InvalidArgument("name", "invalid_name")
    if not _LABEL.fullmatch(version_label or ""):
        raise InvalidArgument("version_label", "invalid_version_label")
    for field, value in (("license", license), ("license_url", license_url), ("attribution", attribution)):
        if value is not None and len(value) > 1000:
            raise InvalidArgument(field, "too_long")
    if license_url and not license_url.startswith("https://"):
        raise InvalidArgument("license_url", "invalid_url")
    clean_files = validate_files(adapter, files)
    source_id = await db.fetchval(conn, "source_by_code", "SELECT source_id FROM data_source WHERE code = $1", source)
    if source_id is None:
        raise InvalidArgument("source", "unknown_source")
    dataset_id = uuid.uuid4()
    try:
        async with conn.transaction():
            await db.execute(conn, "dataset_insert",
                "INSERT INTO dataset (dataset_id, source_id, adapter, name, version_label, files, license, license_url, "
                "attribution, redistribution_allowed, registered_by) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
                dataset_id, source_id, adapter, name, version_label, clean_files, license or None, license_url or None,
                attribution or None, bool(redistribution_allowed), registered_by)
    except asyncpg.UniqueViolationError:
        raise AlreadyExists("a dataset with this source and version label is already registered",
                            reason="dataset_exists") from None
    return await get(conn, dataset_id)


async def get(conn, dataset_id):
    row = await db.fetchrow(conn, "dataset_get",
        f"SELECT {DATASET_COLUMNS} FROM dataset d JOIN data_source s ON s.source_id = d.source_id WHERE d.dataset_id = $1",
        dataset_id)
    if row is None:
        raise NotFound("dataset not found")
    return row


async def find(conn, reference: str):
    """Accept a dataset UUID or `<source>:<version_label>`."""
    try:
        return await get(conn, uuid.UUID(reference))
    except ValueError:
        pass
    if ":" in reference:
        source, label = reference.split(":", 1)
        row = await db.fetchrow(conn, "dataset_find",
            f"SELECT {DATASET_COLUMNS} FROM dataset d JOIN data_source s ON s.source_id = d.source_id "
            "WHERE s.code = $1 AND d.version_label = $2", source, label)
        if row is not None:
            return row
    raise NotFound("dataset not found")
