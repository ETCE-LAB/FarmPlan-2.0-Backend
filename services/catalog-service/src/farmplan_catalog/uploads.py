"""Streamed dataset file uploads into the Catalog-owned upload area.

Uploads only stage bytes; they never parse or import them. The returned relative path,
SHA-256 and size are registered through `datasets.register` like any operator-supplied
file, so the import job's validation (hash check, adapter format policy, record checks)
remains the single source of truth. A file becomes visible under its final name only
after it was completely written, hashed and flushed.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from .adapters import ADAPTERS
from .errors import FailedPrecondition, InvalidArgument, ResourceExhausted
from .pipeline import UPLOAD_PREFIX

# File format per adapter; it decides the stored file extension.
ADAPTER_FORMATS = {"trefle": "json", "treeline": "csv"}
FREE_SPACE_RESERVE_BYTES = 256 * 1024 * 1024
_FILE_NAME = re.compile(r"^[^\x00-\x1f/\\]{1,255}$")


@dataclass
class UploadResult:
    upload_id: str
    adapter: str
    role: str
    path: str
    sha256: str
    size_bytes: int
    file_name: str


def adapter_format(adapter: str) -> str:
    if adapter not in ADAPTERS:
        raise InvalidArgument("header.adapter", "unknown_adapter")
    try:
        return ADAPTER_FORMATS[adapter]
    except KeyError:
        raise InvalidArgument("header.adapter", "upload_not_supported") from None


class UploadWriter:
    """Writes one upload to a hidden temporary file and publishes it atomically."""

    def __init__(self, root: Path, *, adapter: str, role: str, file_name: str, declared_size: int | None,
                 max_bytes: int):
        adapter, role, file_name = adapter.strip(), role.strip(), file_name.strip()
        fmt = adapter_format(adapter)
        if role not in ADAPTERS[adapter].roles:
            raise InvalidArgument("header.role", "invalid_role")
        if file_name and not _FILE_NAME.fullmatch(file_name):
            raise InvalidArgument("header.file_name", "invalid_file_name")
        if declared_size is not None:
            if declared_size < 0:
                raise InvalidArgument("header.size_bytes", "invalid_size")
            if declared_size > max_bytes:
                raise ResourceExhausted(f"files larger than {max_bytes} bytes are not accepted", reason="upload_too_large",
                                        path="header.size_bytes")
        self.root = root
        self.adapter, self.role, self.file_name = adapter, role, file_name
        self.declared_size, self.max_bytes = declared_size, max_bytes
        self.upload_id = str(uuid.uuid4())
        self.final_name = f"{role}.{fmt}"
        self.size = 0
        self._digest = hashlib.sha256()
        self._handle = None
        self._temp: Path | None = None

    def open(self) -> None:
        """Blocking: prepare the temporary file (run in a worker thread)."""
        if not self.root.is_dir():
            raise FailedPrecondition("the upload area is not available", reason="uploads_unavailable")
        needed = (self.declared_size or 0) + FREE_SPACE_RESERVE_BYTES
        if shutil.disk_usage(self.root).free < needed:
            raise ResourceExhausted("not enough free storage for this upload", reason="insufficient_storage")
        self._temp = self.root / f".{self.upload_id}.part"
        self._handle = open(self._temp, "xb")

    def write(self, chunk: bytes) -> None:
        """Blocking: append and hash one chunk, enforcing the size limits."""
        self.size += len(chunk)
        if self.size > self.max_bytes:
            raise ResourceExhausted(f"files larger than {self.max_bytes} bytes are not accepted",
                                    reason="upload_too_large")
        if self.declared_size is not None and self.size > self.declared_size:
            raise InvalidArgument("chunk", "size_mismatch", "The upload is larger than its declared size.")
        self._digest.update(chunk)
        self._handle.write(chunk)

    def commit(self) -> UploadResult:
        """Blocking: verify completeness, flush and move the file to its final path."""
        if self.declared_size is not None and self.size != self.declared_size:
            raise InvalidArgument("chunk", "size_mismatch", "The upload ended before its declared size.")
        if self.size == 0:
            raise InvalidArgument("chunk", "empty_upload", "The uploaded file is empty.")
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        self._handle = None
        directory = self.root / self.upload_id
        directory.mkdir(mode=0o750)
        os.replace(self._temp, directory / self.final_name)
        self._temp = None
        return UploadResult(upload_id=self.upload_id, adapter=self.adapter, role=self.role,
                            path=f"{UPLOAD_PREFIX}/{self.upload_id}/{self.final_name}", sha256=self._digest.hexdigest(),
                            size_bytes=self.size, file_name=self.file_name)

    def discard(self) -> None:
        """Blocking: remove partial data after any failure or cancellation."""
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        if self._temp is not None:
            self._temp.unlink(missing_ok=True)
            self._temp = None
