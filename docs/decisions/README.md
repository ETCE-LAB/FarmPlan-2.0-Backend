# Architecture decisions

[Index](../README.md) · [Architecture](../architecture.md) · [Roadmap](../roadmap.md)

| ADR | Status | Subject |
| --- | --- | --- |
| [0001 – Service boundaries](0001-service-boundaries.md) | Existing service split documented; target rules recorded | Responsibilities, data ownership, and worker boundaries |
| [0002 – Persistence and reliable workers](0002-persistence-and-reliable-workers.md) | Accepted target policy; implementation outstanding | Service-owned PostgreSQL, atomic outboxes, at-least-once delivery, idempotency, and bounded retries |
| [0003 – Gateway, contracts, and security](0003-gateway-contracts-and-security.md) | Accepted target policy; partially implemented | Public FastAPI boundary, versioned gRPC, and service-enforced authorization |
| [0004 – Storage, cache, and adapters](0004-storage-cache-and-adapter-ownership.md) | Accepted target policy; implementation outstanding | Object storage for binaries, non-authoritative Redis, and domain adapter ownership |
| [0005 – Legacy parity and secure compatibility](0005-legacy-parity-and-secure-compatibility.md) | Accepted migration policy; parity unverified | Mandatory capability coverage, explicit compatibility, secure corrections, and completion gates |
| [0006 – Contribution, promotion, and release](0006-contribution-promotion-and-release.md) | Accepted policy; enforcement outstanding | Feature → develop → main, full test gates, exact AI attribution, and trusted main-only semantic-release |
| [0007 – Catalog database and internal caller context](0007-catalog-database-and-internal-caller-context.md) | Accepted; implemented for Catalog and Gateway | Dedicated Catalog database and role, versioned Bronze/Silver/Gold data, HMAC-signed caller context, Identity roles, jobs outside the API |
| [0008 – Catalog publication and review safety](0008-catalog-publication-safety.md) | Implemented in working tree; review/deployed acceptance pending | Job-local staging, atomic fenced promotion, shared lock order, private overlays, reviewed identity precedence, licensing guards |
| [0010 – Weather archive and Farm outbox](0010-weather-archive-and-farm-outbox.md) | Accepted; implemented for Farm and Analysis | Farm location + transactional `farm_outbox`, relay, grid-deduplicated monthly Bright Sky/DWD archive in Analysis |
| [0011 – Field hardiness zone](0011-field-hardiness-zone.md) | Accepted; implemented for Farm, Analysis and Gateway | coords.zone lookup cached per 0.01° cell, quota-aware relay write-back into read-only Field properties |
| [0012 – Catalog dataset uploads](0012-catalog-dataset-uploads.md) | Accepted; implemented for Catalog and Gateway | Streamed admin uploads into a Catalog-owned upload volume, `ListDataSources`, GUI validate/import flow |

ADRs distinguish verified current behavior, accepted policy, implementation outstanding, and unresolved technical details. Acceptance of a policy is not evidence of deployed enforcement or functional completion. Gateway, Identity, Farm, and Catalog have domain runtime code; Planning, Analysis, and Media remain health placeholders, a Catalog-owned job worker is implemented, while generic cross-domain outbox delivery remains unimplemented.

ADRs 0002–0005 elaborate established target policies without replacing ADR 0001 or choosing a broker, physical database topology, storage/provider product, or other unresolved infrastructure. ADR 0006 adds the explicit user requirement that feature PRs target only `develop`, promotion PRs to `main` come only from green `develop` with full checks/review, neither branch accepts direct pushes, and develop never releases. The contribution guide, roadmap, agent instructions, and skills must remain aligned with this policy.

The [legacy inventory](../legacy-feature-parity.md) now exists as a source-inspected baseline, but its required capabilities remain parity-unverified. Older references calling the inventory pending do not establish either its absence or completed parity.

New ADRs should include context, status, decision, alternatives, consequences, open questions, and verification expectations. Continue the numbering; later changes should explicitly supersede decisions rather than silently rewrite their history. Maintain all ADRs in clear English.

AI assistance for these records is documented in [the provenance record](../ai-contributions.md). See [CONTRIBUTING.md](../../CONTRIBUTING.md) for commit and PR attribution rules.
