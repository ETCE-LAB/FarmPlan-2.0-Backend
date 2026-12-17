# ADR 0008 — Catalog publication and review safety

- **Status:** Implemented in the working tree; decision point 6 superseded by the automatic license-check removal supplement below. Human review and deployed acceptance pending.
- **Date:** 2026-12-12
- **Scope:** Catalog persistence, moderation, and public read contracts. Supplements ADR 0007 without changing service boundaries.

## Context

Batch imports previously mutated shared Silver before quality checks completed. A later reindex could publish changes left by a failed import. Publication serialized only publishers, not other Silver writers. Review revisions did not always identify the actual plant content being approved, and private observations could enter shared user-plant profiles.

## Decision

1. Normalize imports into job-local `catalog_import_stage`, not shared Silver. Bronze and staging commit with fenced checkpoints. A successful `skipPublish` job is a validation/staging dry run, not a way to make Silver changes available to an unrelated publication.
2. Promote staged data, resolve profiles, publish Gold, associate the result with the job, and mark success in one transaction. File hashing/parsing happens outside that transaction. A failure rolls back every promoted batch.
3. All Silver mutations, resolution, publication, and retention acquire advisory transaction lock `0x43415441` before row locks. Migration `003_import_safety.sql` additionally installs statement triggers for service-owned Silver/source/evidence tables. This intentionally serializes mutation transactions; public read snapshots remain concurrent.
4. Check job status, lease owner, claim attempt, cancellation, and lease expiration. Publication holds the fenced job row until commit. Cancellation linearizes before that fence or after completion: it is not acknowledged as accepted during a committed publication. Stale workers cannot overwrite exhausted or completed jobs.
5. Store extra dataset evidence in `catalog_observation_dataset` without rewriting an observation's original dataset, revision, or timestamp. Identical imports must not create artificial Gold changes.
6. **Superseded by the automatic license-check removal supplement below; the following is historical, not current enforcement.** Require redistribution permission for participating sources and datasets before a new public publication. For import/reprocess, if the incoming dataset OR source `redistribution_allowed` flag is false, atomically exclude the entire staged dataset before any Silver mutation or reference review. Finish `succeeded` with warnings, zero committed inputs and `referenceReviewCompleted = false`; do not mark the dataset imported or create a new version/outbox event, and preserve the previous allowed catalog. Additive ImportReport HTTP fields `recordsExcluded`/`datasetsExcluded` count staged inputs/datasets; a valid empty denied dataset still counts as one excluded dataset. Each staged record has an admin issue with category/stage `license_exclusion` and reason `redistribution_not_allowed`. The existing shared-provenance/history preflight and final publication license guard remain fail-closed. This is neither partial-field nor whole-Silver filtering and does not grant rights, repair history, or authorize changing flags without evidence. `skipPublish` dry-run behavior is unchanged.
7. A plant-level moderation revision identifies a complete owner-controlled snapshot. Content changes refresh that snapshot and its revision. Approval verifies the current authoritative content and promotes only the intended owner's observations.
8. Shared profiles use active observations only. Personal live overlays are caller-specific and never persisted into Gold. Explicit version selectors, including `latest`, suppress private overlays and live fallbacks. Mutable profiles have no published version label.
9. Stable source identifiers retain plant UUIDs across source renames. Ambiguity and collisions fail closed, never merge automatically. Approved identity corrections take precedence: conflicting imports fail with `reviewed_identity_conflict` until the source and reviewed identity are explicitly reconciled.

## Alternatives

- A single transaction around the entire import would hold locks across large file reads and prevent useful resumable staging.
- A publisher-only lock does not isolate shared Silver or fence a stale worker.
- A full MVCC domain revision/staging model would allow finer-grained concurrent promotions, but is substantially more complex than the current bounded locking design.
- Automatically resetting data or accepting source names over reviewed corrections would destroy provenance and violate review intent.

## Consequences and rollout

Apply all repeatable migrations through `003_import_safety.sql` before starting updated services/workers. Catalog readiness requires schema marker `3`. Back up existing data; do not delete volumes or historical observations. Old unfinished or skip-publish in-place imports require operator reconciliation; publication fails closed when unsafe legacy checkpoints are detected. No automatic historical cleanup is authorized.

The final promotion is larger than a staging batch and holds the Catalog mutation lock. Benchmark this phase on representative native hardware and size leases/timeouts appropriately. Staging/Bronze retention, outbox delivery, transport TLS, shared telemetry, and complete legacy migration remain separate work.

### December 17 operational progress supplement

Migration `004_publication_progress.sql` advances current readiness to schema marker `4`. It adds an opaque per-claim token and an independently committed observation table, deliberately without a job FK that would block on the held fence. A dedicated bounded connection reports completed-batch work and worker heartbeat; only matching running claims are overlaid on status/list reads. Observations never renew leases, accept cancellation, provide resume cursors or assert committed writes. Terminal job state and all domain/outbox changes still commit together. Resume clears stale visible progress and rotates the token, including when a worker name/attempt number is reused. This supplements, rather than replaces, the original locking decision and rollout constraints. See [progress semantics](../catalog/pipeline.md#externally-visible-publication-progress); observation retention and deployed acceptance remain open.

### Automatic license-check removal supplement

This supplement supersedes decision point 6 and its incoming-license exclusion rollout policy. Catalog performs no automatic license checks: no incoming dataset/source exclusion, shared-provenance/history preflight or final publication license gate. False source or dataset `redistribution_allowed` flags do not block import/reprocess, full reindex or publication. Redistribution flags, license and attribution metadata, provenance and source evidence are preserved unchanged, not rewritten to imply permission. Licensing compliance is the operator's responsibility; this decision grants no legal right to use or redistribute data.

Historical ImportReport fields `recordsExcluded`/`datasetsExcluded` and issues with category/stage `license_exclusion` and reason `redistribution_not_allowed` remain compatible and unchanged for older jobs. New imports produce no license exclusions. Previously succeeded excluded jobs remain terminal and require a **new import job** to process their dataset; they must not be resumed automatically or have successful reports rewritten. No historical repair is included.

Only automatic license enforcement is removed. Identity collision/review protections, authentication/authorization, moderation, atomic promotion, transaction locking, lease/cancellation fencing, record-quality thresholds and `skipPublish` dry-run semantics remain unchanged.

Catalog service and worker need rebuilding. This policy adds no migration or dependency; existing migration prerequisites remain applicable. No migration, dependency installation or rollout was performed by this documentation change. Deployed acceptance remains pending.

## Verification

Real PostgreSQL regressions cover partial failures, promotion rollback, lease takeover, cancellation, lock waits, source renames, revision continuity, reviewed-identity conflicts, and repeatable migrations. gRPC/Gateway tests cover privacy, moderation, explicit version pins, and the published read models. See [Catalog testing](../catalog/testing.md) for executed results and remaining acceptance gaps.
