# Catalog review follow-up

[Catalog overview](README.md) · [ADR 0008](../decisions/0008-catalog-publication-safety.md) · [Testing](testing.md)

This records the bounded implementation following the December 2026 Catalog review. Implemented does not mean deployed, independently reviewed, or legacy-parity verified.

## Implemented

| Concern | Implementation and regression evidence |
| --- | --- |
| Private/rejected observations | Service history authorization, owner-specific live overlays, active-only shared resolution; `test_security_regressions.py` |
| Stale moderation | Complete review snapshots and revision/content checks, owner-scoped promotion, withdrawal/resubmission; `test_security_regressions.py` |
| Private plants in Planning reads | Authorized unversioned get/batch/properties/profile reads, matching content hashes, no false Gold labels; explicit pins bypass mutable state |
| Failed imports leaking through reindex | Job-local staging; atomic promotion/resolution/publication/job success; `test_pipeline_safety.py` |
| Concurrent publication, cancellation and leases | Shared lock order, statement triggers, fenced claims, terminal-state protection, actual PostgreSQL lock-wait regressions |
| Checksums/progress | Revalidation on resume, supplied checksum/size preservation through HTTP/gRPC, Bronze rejection accounting, rollback-consistent counters and per-role counts |
| Stable identities and revisions | Source-ID rename reconciliation; collision rejection; monotonic revisions across removal/reappearance; no-change dataset evidence |
| Approved identity correction | Supplied fields applied after approval, UUID retained, former name recorded, immutable prior Gold; conflicting imports fail closed; `test_identity_corrections.py` |
| Concrete API bugs | Site-plus-plant filter validation; malformed Unicode tokens rejected; total-order profile hashing |
| Missing Catalog reads | Overview, dataset-wide filter options, completeness, exact external-ID lookup and bounded published-version diff; `read_models.py`, `test_read_models.py`, Gateway integration tests |
| CSV support | Streaming Treeline fixture adapter and PostgreSQL pipeline coverage; real legacy parity remains unverified |
| Licensing metadata | Automatic redistribution checks were removed by explicit operator request on December 17; source/dataset flags and attribution remain metadata. Licensing responsibility belongs to operators; tests use synthetic fixtures only |
| Anonymous abuse protection | Per-process peer/global token buckets, bounded state, 429/Retry-After; no forwarded-header trust; `test_catalog_rate_limit.py` |

## Intentionally outstanding

1. **Legacy verification and cutover:** supply the source revision, approved assets and real consumer fixtures. Category mapping, multi-zone membership, page-number compatibility, full required detail coverage and reconciliation remain open. No legacy capability is declared complete or dropped.
2. **Licensing:** a human must verify real Trefle/Treeline terms. Permission flags are metadata only, not enforcement inputs or evidence of rights. Existing historical publications are not automatically withdrawn or repaired.
3. **Outbox delivery:** agree event versions, consumers and delivery/acknowledgment behavior before adding a dispatcher. Planning, Analysis and Media domain consumers are not implemented. Empty delivery that marks events processed would lose legitimate work and is not a replacement.
4. **Media and end-to-end Planning:** implement the responsible services and authorized contracts. Catalog now exposes private profiles, but the Planning service must decide how it persists authorized input snapshots. Opaque media references cannot yet be validated against a real Media service.
5. **Operations:** distributed edge quotas, internal TLS/service identities, shared telemetry/correlation, backups/restores and staging/Bronze retention need operational design and acceptance. The local limiter is not a cross-replica guarantee and does not limit Identity verification or authenticated callers.
6. **Streams and retention:** active streams are not yet protected against retiring their pinned version; callers must restart on a retained version if necessary.
7. **Scale acceptance:** rebenchmark large-dataset atomic promotion on native hardware; prior timings do not establish the performance of this changed transaction boundary.
8. **Release validation:** GitHub CI, Bruno CLI and rebuilt deployed-stack acceptance have not been executed for this follow-up. No deployment, branch, commit or push was performed.

## Rollout warnings

Apply migration `003_import_safety.sql` before the updated server and worker. Stop old workers during the transition. Do not reset data or delete volumes. Reconcile any previously unfinished/skip-publish in-place imports; the new safety check deliberately blocks unsafe publication rather than guessing which historical changes to undo.

Reindexing after the total-order hash correction can legitimately replace hashes previously influenced by SQL row order. Existing stale review payloads fail closed until refreshed by an owner edit/resubmission. Moderation clients must send a positive observed `expectedRevision`; missing/zero revisions are now rejected rather than bypassing concurrency protection. Explicit `version` now means snapshot-only, not a mutable private overlay; `scope=mine` rejects a version selector.
