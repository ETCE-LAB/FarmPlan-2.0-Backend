# User plants and contributions

[Catalog overview](README.md) · [API](api.md)

The user decision was "both in Catalog": user plants and contributions are owned by the Catalog Service, while user identities and roles stay in Identity. Owners are referenced by the Identity user UUID taken from the signed caller context. Request bodies never carry the owner.

## User plants

- `POST /plants` creates a plant with `origin='user'` that the caller owns. Its values are observations from the `user` source (priority 10).
- **Private** (default): visible only to the owner (and admins), and its values have status `private`. Other callers get 404.
- **Public**: switching `visibility` to `public` (on create or `PATCH`) puts the values in status `pending` and opens a plant-level review contribution: `new_plant` on first submission, `correction` for later edits of a reviewed plant. Switching back to private withdraws an open review.
- `PATCH` uses `expectedRevision` for optimistic concurrency (`409 concurrent_update` on mismatch). Values are never updated in place: each change supersedes the previous observation revision.
- Personal overlay: unversioned reads can show the caller's own `private`/`pending` values (`hasPrivateOverlay`). Values from another contributor never enter a shared user-plant profile. Explicit version selectors suppress all overlays and live fallbacks; live Planning profiles are not labelled as a published snapshot.
- `DELETE /plants/{id}` soft-deletes the plant (`lifecycle_status='deleted'`) and withdraws its open contributions; observations are kept for history.

## Contribution kinds

| Kind | Target | Content |
| --- | --- | --- |
| `new_plant` | New plant (no `plantId`); creates a user plant plus a review | Identity fields and properties |
| `add_property` | Shared catalog plant (`plantId`) | Additional property values |
| `correction` | Shared catalog plant | Corrected values (and optionally identity fields, recorded for moderators) |
| `site_data` | none | Draw.io `user_contribution`: field name, coordinates, soil type, opaque file reference (`media:<id>`) |

`add_property`/`correction` cannot target the caller's own user plant (use `PATCH /plants/{id}`) or another user's plant that is not public and verified (404). Their observations carry `contribution_id`. A **private** contribution acts only as an overlay for its owner, while a **public** one is `pending` until moderated.

## Status lifecycle

```
private ──(visibility public)──▶ pending ──approve──▶ approved
   ▲                               │  └──reject───▶ rejected
   └──────(visibility private)─────┘
pending/private ──DELETE──▶ withdrawn
```

- Owners may edit contributions while they are `private` or `pending` (`expectedRevision` required). Closed contributions return `409 contribution_closed`.
- Pending plant edits rebuild the complete owner-controlled review snapshot and increment its revision. Every moderation decision requires a positive `expectedRevision` identifying the observed contribution; omission/zero cannot bypass concurrency checks. Approval checks both revision and authoritative content; a stale reviewer cannot approve changes they did not see. Historical stale snapshots fail closed until an owner edit/resubmission refreshes them. Withdrawal/private/resubmission retains unchanged owner properties.
- **Approve** (moderator or admin; moderators cannot review their own contributions):
  - Plant-level review: checks that no shared or verified plant already has the same canonical scientific name (`409 duplicate_plant`), promotes the values to the `community` source with status `active`, and marks the plant `verified`.
  - `add_property`/`correction`: promotes only the contribution's intended observations to `community`/`active`. Through priority 60 they override Trefle values (50) but not official data (100).
  - Shared identity `correction`: applies only supplied scientific/common/family/genus fields, preserves the plant UUID and ownership, and records the former scientific name as a community-attributed synonym linked to the contribution. Canonical-name collisions return `409 duplicate_plant` and roll back the entire approval. Changed family/genus text detaches stale taxonomy IDs rather than assuming a provider match.
  - A later import cannot silently undo approved identity fields: conflicting source identities fail with `reviewed_identity_conflict` until explicitly reconciled.
  - `site_data`: marked `approved`.
- **Reject**: values get status `rejected` and stay visible to their owner; a plant-level rejection sets the plant `rejected`.
- Every transition writes a `catalog.contribution.*` outbox event in the same transaction.

Approved changes are written to Silver immediately. They appear in the published catalog with the next version (`POST /reindex {"mode":"full"}` or the next import), so published versions stay immutable.

## Visibility of contributions

| Scope | Returns |
| --- | --- |
| `mine` | All of the caller's contributions (registered users only) |
| `public` | Approved public contributions of everyone |
| `review_queue` | Moderators: `pending` by default, or `approved`/`rejected` via `statuses` |

`GET /contributions/{id}`: the owner and admins can always read it, anyone can read approved public contributions, and moderators can read pending, approved, and rejected ones. Everyone else gets 404.

## Not implemented

- Scientific suitability and taxonomic-provider reconciliation are not inferred by moderation. A textual correction does not automatically identify a replacement external taxonomy node.
- `site_data` file references are not validated against an implemented Media domain service; only the opaque-reference format is checked.
- Public property history excludes rejected/retracted and unapproved user values. Owners/admins and contribution-authorized moderators have explicitly broader access; a plant being public does not make every associated contribution public.
