"""Dataset file uploads and import setup: UploadDatasetFile, ListDataSources, upload paths.

The unit tests need no database. The gRPC tests run a loopback server over PostgreSQL
and walk the GUI import flow: upload → register → dry run (validate) → reprocess (publish).
"""
import hashlib
import json
from functools import partial

import grpc
import pytest
import pytest_asyncio
from catalog.v1 import catalog_pb2, catalog_pb2_grpc

from farmplan_catalog import db
from farmplan_catalog.errors import InvalidArgument, ResourceExhausted
from farmplan_catalog.pipeline import ValidationFailed, resolve_dataset_path
from farmplan_catalog.service import CatalogService
from farmplan_catalog.uploads import UploadWriter

import support
from support import ADMIN_ID, ALICE_ID, metadata

ADMIN = partial(metadata, ADMIN_ID, role="admin")
ALICE = partial(metadata, ALICE_ID)


# ----- path resolution and writer (no database) -----

def test_upload_paths_resolve_inside_the_upload_root(tmp_path):
    datasets, uploads = tmp_path / "datasets", tmp_path / "uploads"
    (datasets / "uploads" / "x").mkdir(parents=True)
    (datasets / "uploads" / "x" / "plants.json").write_text("[]")
    (uploads / "x").mkdir(parents=True)
    (uploads / "x" / "plants.json").write_text("[]")
    assert resolve_dataset_path(datasets, "uploads/x/plants.json", uploads) == (uploads / "x/plants.json").resolve()
    # Without a configured upload root the prefix has no special meaning (backward compatible).
    assert resolve_dataset_path(datasets, "uploads/x/plants.json") == (datasets / "uploads/x/plants.json").resolve()
    for bad in ("uploads", "uploads/../datasets/x", "/uploads/x/plants.json"):
        with pytest.raises(ValidationFailed):
            resolve_dataset_path(datasets, bad, uploads)


def test_upload_symlinks_cannot_escape_the_upload_root(tmp_path):
    uploads, outside = tmp_path / "uploads", tmp_path / "outside.json"
    uploads.mkdir()
    outside.write_text("[]")
    (uploads / "link.json").symlink_to(outside)
    with pytest.raises(ValidationFailed) as error:
        resolve_dataset_path(tmp_path / "datasets", "uploads/link.json", uploads)
    assert error.value.code == "invalid_path"


def _writer(root, **overrides):
    options = {"adapter": "trefle", "role": "summary", "file_name": "plants.json", "declared_size": None,
               "max_bytes": 1024}
    options.update(overrides)
    return UploadWriter(root, **options)


def test_writer_publishes_complete_files_atomically(tmp_path):
    writer = _writer(tmp_path, declared_size=6)
    writer.open()
    writer.write(b"[1,")
    assert not list(tmp_path.glob("*/summary.json"))
    writer.write(b"2]\n")
    result = writer.commit()
    stored = tmp_path / result.upload_id / "summary.json"
    assert stored.read_bytes() == b"[1,2]\n"
    assert result.path == f"uploads/{result.upload_id}/summary.json"
    assert result.sha256 == hashlib.sha256(b"[1,2]\n").hexdigest() and result.size_bytes == 6
    assert not list(tmp_path.glob(".*.part"))


@pytest.mark.parametrize("overrides, reason", [
    ({"adapter": "unknown"}, "unknown_adapter"),
    ({"role": "detail_v2"}, "invalid_role"),
    ({"role": "records"}, "invalid_role"),
    ({"file_name": "a/b.json"}, "invalid_file_name"),
    ({"declared_size": -1}, "invalid_size"),
])
def test_writer_rejects_invalid_headers(tmp_path, overrides, reason):
    with pytest.raises(InvalidArgument) as error:
        _writer(tmp_path, **overrides)
    assert error.value.reason == reason


def test_writer_enforces_size_limits_and_discards_partial_data(tmp_path):
    with pytest.raises(ResourceExhausted):
        _writer(tmp_path, declared_size=2048)
    writer = _writer(tmp_path, max_bytes=4)
    writer.open()
    with pytest.raises(ResourceExhausted):
        writer.write(b"[1,2,3]")
    writer.discard()
    assert list(tmp_path.iterdir()) == []
    for declared, data in ((3, b"[1,2]"), (10, b"[1]")):
        writer = _writer(tmp_path, declared_size=declared)
        writer.open()
        with pytest.raises(InvalidArgument) as error:
            writer.write(data)
            writer.commit()
        assert error.value.reason == "size_mismatch"
        writer.discard()
    empty = _writer(tmp_path)
    empty.open()
    with pytest.raises(InvalidArgument) as error:
        empty.commit()
    assert error.value.reason == "empty_upload"
    empty.discard()
    assert list(tmp_path.iterdir()) == []


# ----- gRPC loopback over PostgreSQL -----

pytestmark_db = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env(tmp_path_factory):
    url = await support.fresh_database("farmplan_catalog_test_uploads")
    root = tmp_path_factory.mktemp("datasets")
    upload_root = tmp_path_factory.mktemp("uploads")
    settings = support.settings_for(url, root, CATALOG_UPLOAD_ROOT=upload_root, CATALOG_UPLOAD_MAX_BYTES=1024 * 1024)
    pool = await db.create_pool(settings, role="service", min_size=1, max_size=8)
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO data_source (source_id, code, name, kind, priority, license, "
            "redistribution_allowed) VALUES (gen_random_uuid(), 'synthetic', "
            "'Authorized synthetic fixtures, not real Trefle data', 'external_dataset', 50, "
            "'Synthetic test fixture permission only', true)")
    servers, channels, stubs = [], [], {}
    disabled = support.settings_for(url, root)
    for name, current in (("stub", settings), ("disabled", disabled)):
        server = grpc.aio.server()
        catalog_pb2_grpc.add_CatalogServiceServicer_to_server(CatalogService(pool, current), server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        servers.append(server)
        channels.append(channel)
        stubs[name] = catalog_pb2_grpc.CatalogServiceStub(channel)
    yield {**stubs, "pool": pool, "settings": settings, "root": root, "upload_root": upload_root}
    for channel in channels:
        await channel.close()
    for server in servers:
        await server.stop(0)
    await pool.close()


async def expect(code, call):
    with pytest.raises(grpc.aio.AioRpcError) as error:
        await call
    assert error.value.code() == code, error.value.details()
    return json.loads(error.value.details())


def _messages(role, data, *, declared=True, chunk=7, adapter="trefle", header=True):
    if header:
        options = {"size_bytes": len(data)} if declared else {}
        yield catalog_pb2.UploadDatasetFileRequest(header=catalog_pb2.UploadDatasetFileHeader(
            adapter=adapter, role=role, file_name=f"{role}.json", **options))
    for start in range(0, len(data), chunk):
        yield catalog_pb2.UploadDatasetFileRequest(chunk=data[start:start + chunk])


def _fixture_bytes(tmp_path):
    support.write_dataset(tmp_path, "source")
    return {"summary": (tmp_path / "source/plants.json").read_bytes(),
            "detail": (tmp_path / "source/plant_details.json").read_bytes()}


async def _run_pending_jobs(env):
    async with env["pool"].acquire() as conn:
        queued = await conn.fetch("SELECT job_id FROM catalog_job WHERE status = 'queued' ORDER BY created_at")
    for row in queued:
        await support.run_claimed(env["pool"], env["settings"], row["job_id"])


@pytestmark_db
async def test_import_setup_lists_sources_and_adapters_for_administrators(env):
    await expect(grpc.StatusCode.PERMISSION_DENIED, env["stub"].ListDataSources(
        catalog_pb2.ListDataSourcesRequest(), metadata=ALICE()))
    response = await env["stub"].ListDataSources(catalog_pb2.ListDataSourcesRequest(), metadata=ADMIN())
    codes = [s.source.code for s in response.sources]
    assert {"official", "trefle", "synthetic"} <= set(codes)
    trefle = next(s for s in response.sources if s.source.code == "trefle")
    assert trefle.dataset_count == 0 and trefle.latest_dataset_id == "" and not trefle.source.redistribution_allowed
    adapters = {a.name: (list(a.roles), a.file_format) for a in response.adapters}
    assert adapters == {"trefle": (["summary", "detail"], "json"), "treeline": (["records"], "csv")}


@pytestmark_db
async def test_uploaded_files_go_through_validation_and_publication(env, tmp_path):
    stub, files = env["stub"], _fixture_bytes(tmp_path)
    uploaded = {}
    for role, data in files.items():
        result = await stub.UploadDatasetFile(_messages(role, data), metadata=ADMIN())
        assert result.role == role and result.size_bytes == len(data)
        assert result.sha256 == hashlib.sha256(data).hexdigest()
        assert result.path == f"uploads/{result.upload_id}/{role}.json"
        assert (env["upload_root"] / result.upload_id / f"{role}.json").read_bytes() == data
        uploaded[role] = result
    dataset = await stub.RegisterDataset(catalog_pb2.RegisterDatasetRequest(
        source="synthetic", adapter="trefle", name="Uploaded", version_label="upload-v1", redistribution_allowed=True,
        files=[catalog_pb2.DatasetFile(role=r, path=u.path, sha256=u.sha256, size_bytes=u.size_bytes)
               for r, u in uploaded.items()]), metadata=ADMIN())
    # Step 2 of the GUI: a dry run validates and stages without publishing.
    dry = await stub.StartDatasetImport(catalog_pb2.StartDatasetImportRequest(
        dataset_id=dataset.id, skip_publish=True), metadata=ADMIN())
    await _run_pending_jobs(env)
    dry = await stub.GetImportStatus(catalog_pb2.GetJobRequest(job_id=dry.id), metadata=ADMIN())
    assert dry.status == "succeeded" and dry.catalog_version == "" and dry.progress.records_failed == 0
    # Step 3: promote from the stored raw records.
    final = await stub.StartDatasetImport(catalog_pb2.StartDatasetImportRequest(
        dataset_id=dataset.id, reprocess=True), metadata=ADMIN())
    await _run_pending_jobs(env)
    final = await stub.GetImportStatus(catalog_pb2.GetJobRequest(job_id=final.id), metadata=ADMIN())
    assert final.status == "succeeded" and final.catalog_version == "v1", final.error_message
    sources = await stub.ListDataSources(catalog_pb2.ListDataSourcesRequest(), metadata=ADMIN())
    synthetic = next(s for s in sources.sources if s.source.code == "synthetic")
    assert synthetic.dataset_count == 1 and synthetic.latest_dataset_id == dataset.id
    assert synthetic.latest_dataset_status == "imported"


@pytestmark_db
async def test_corrupt_upload_fails_validation_without_publishing(env):
    stub = env["stub"]
    uploaded = []
    for role, data in (("summary", b"[]"), ("detail", b'{"not": "an array"}')):
        uploaded.append(await stub.UploadDatasetFile(_messages(role, data), metadata=ADMIN()))
    dataset = await stub.RegisterDataset(catalog_pb2.RegisterDatasetRequest(
        source="synthetic", adapter="trefle", name="Corrupt", version_label="upload-corrupt",
        files=[catalog_pb2.DatasetFile(role=u.role, path=u.path, sha256=u.sha256, size_bytes=u.size_bytes)
               for u in uploaded]), metadata=ADMIN())
    job = await stub.StartDatasetImport(catalog_pb2.StartDatasetImportRequest(
        dataset_id=dataset.id, skip_publish=True), metadata=ADMIN())
    await _run_pending_jobs(env)
    job = await stub.GetImportStatus(catalog_pb2.GetJobRequest(job_id=job.id), metadata=ADMIN())
    assert job.status == "failed" and job.error_code == "invalid_format"


@pytestmark_db
async def test_upload_rejections_leave_no_files(env):
    stub, before = env["stub"], set(env["upload_root"].iterdir())
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.UploadDatasetFile(_messages("summary", b"[]"), metadata=ALICE()))
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT,
                         stub.UploadDatasetFile(_messages("summary", b"[]", header=False), metadata=ADMIN()))
    assert error["reason"] == "header_required"
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT,
                         stub.UploadDatasetFile(_messages("records", b"[]"), metadata=ADMIN()))
    assert error["reason"] == "invalid_role"

    def truncated():
        yield catalog_pb2.UploadDatasetFileRequest(header=catalog_pb2.UploadDatasetFileHeader(
            adapter="trefle", role="summary", size_bytes=10))
        yield catalog_pb2.UploadDatasetFileRequest(chunk=b"[1]")
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.UploadDatasetFile(truncated(), metadata=ADMIN()))
    assert error["reason"] == "size_mismatch"

    def duplicate_header():
        yield from _messages("summary", b"[]")
        yield catalog_pb2.UploadDatasetFileRequest(header=catalog_pb2.UploadDatasetFileHeader(
            adapter="trefle", role="summary"))
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.UploadDatasetFile(duplicate_header(), metadata=ADMIN()))
    assert error["reason"] == "duplicate_header"
    error = await expect(grpc.StatusCode.RESOURCE_EXHAUSTED, stub.UploadDatasetFile(
        _messages("summary", b"x" * (1024 * 1024 + 1), declared=False, chunk=256 * 1024), metadata=ADMIN()))
    assert error["reason"] == "upload_too_large"
    error = await expect(grpc.StatusCode.FAILED_PRECONDITION,
                         env["disabled"].UploadDatasetFile(_messages("summary", b"[]"), metadata=ADMIN()))
    assert error["reason"] == "uploads_disabled"
    assert set(env["upload_root"].iterdir()) == before
