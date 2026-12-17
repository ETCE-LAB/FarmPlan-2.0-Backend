# ADR 0012: Catalog dataset uploads through the Gateway

- Date: December 17, 2026
- Status: accepted; implemented for Catalog and Gateway, frontend import screens pending
- References: [ADR 0003](0003-gateway-contracts-and-security.md), [ADR 0004](0004-storage-cache-and-adapter-ownership.md), [ADR 0007](0007-catalog-database-and-internal-caller-context.md), [ADR 0008](0008-catalog-publication-safety.md), [Catalog pipeline](../catalog/pipeline.md), [Catalog operations](../catalog/operations.md)

## Context

The catalog editor design (`Import data`) lets an administrator choose a source, select its files in the browser, validate them, and import them. Until now, datasets could only reference files an operator had already placed below the read-only `CATALOG_DATASET_ROOT` mount, and the `catalog-service` container had no dataset volume at all. Trefle exports are large: `plant_details.json` is about 1 GB. Buffering such a body in the Gateway, or letting the Gateway write into Catalog storage, would violate ADR 0003 (the Gateway does not own domain persistence).

## Decision

1. **Catalog owns uploads.** A new client-streaming RPC `UploadDatasetFile` accepts a header (`adapter`, `role`, optional `file_name` and declared `size_bytes`) followed by byte chunks. Only administrators may call it. The service writes the stream to a hidden temporary file in `CATALOG_UPLOAD_ROOT`, hashes it on the fly, enforces `CATALOG_UPLOAD_MAX_BYTES` and the declared size, flushes it, and only then publishes it atomically as `uploads/<upload_id>/<role>.<format>`. Any failure or cancellation deletes the partial file. Concurrent uploads are capped by `CATALOG_UPLOAD_MAX_CONCURRENT`, and the free-space check keeps a 256 MiB reserve.
2. **Uploads only stage bytes.** The RPC returns `path`, `sha256` and `size_bytes`, which the client passes unchanged to the existing `RegisterDataset`. Format, record and licence checks stay in the existing import job (ADR 0008). The GUI's *Validate* step is a dry run (`skipPublish=true`), and *Import* is a reprocess of the stored Bronze records.
3. **Path resolution.** When `CATALOG_UPLOAD_ROOT` is configured, registered paths starting with `uploads/` resolve inside it, with the same traversal and symlink-escape checks as the dataset root. Without it, paths behave exactly as before, so existing registrations are unaffected.
4. **Gateway streams, it does not store.** `PUT /api/v1/catalog/uploads?adapter=&role=&fileName=` forwards the raw request body in 1 MiB gRPC messages (below Catalog's 4 MiB receive limit). It never buffers the whole file and has an idle timeout per chunk and an overall `CATALOG_UPLOAD_TIMEOUT_SECONDS` deadline (default 3600). `GET /api/v1/catalog/data-sources` (RPC `ListDataSources`) returns registered sources with dataset counts and the adapters with their required file roles, so the frontend does not hard-code them.
5. **Storage.** Compose mounts a named volume `catalog_uploads` read-write only into `catalog-service`, and read-only into `catalog-worker` and `catalog-admin`. The image creates `/uploads` owned by `nobody`.

## Alternatives considered

- **Multipart upload (`UploadFile`):** needs the new `python-multipart` dependency and spools the file to Gateway disk first. Rejected in favour of a raw streamed body.
- **Gateway writes to a shared volume:** this would make the Gateway persist Catalog-owned data. Rejected (ADR 0003).
- **Object storage now:** the right long-term target (ADR 0004), but no object store exists in the stack yet. The upload area is a local, service-owned volume behind one module (`uploads.py`), so it can later be replaced by object storage without changing the contract.
- **Writable dataset root:** would let uploads overwrite operator-provided files. Rejected; operator files stay read-only.

## Consequences

- Administrators can import a dataset from the browser without shell access. Files placed by operators keep working.
- Uploaded files are kept until an operator removes them; there is **no automatic cleanup** of unregistered or superseded uploads yet. Disk usage must be monitored.
- One upload holds a Gateway worker thread for its duration; uploads are admin-only and capped in concurrency.
- A reverse proxy in front of the Gateway must allow large request bodies and should not buffer them (the frontend nginx configuration must be adapted accordingly).
- Uploads are a single file system volume: multiple `catalog-service` replicas would need shared storage or object storage.

## Open questions

- Retention and cleanup policy for uploads, Bronze and failed staging.
- Resumable uploads (currently a failed upload must be restarted).
- Migration to object storage once Media introduces one.

## Verification

`services/catalog-service/tests/test_uploads.py` covers path resolution, symlink escape, atomic publication, size limits, header validation, permission, disabled uploads, and the full upload → register → dry run → reprocess flow over PostgreSQL. `services/api-gateway/tests/test_catalog.py` covers streaming, chunking, error mapping, authentication, and the same flow end to end through the real Gateway transport and Catalog gRPC server.
