"""User plants, contributions and moderation (all inside the caller's transaction).

Model (see docs/catalog/contributions.md):

* A user plant (`plant.origin = 'user'`) belongs to its owner. Its observations use the
  `user` source with status `private` (visibility private), `pending` (submitted for
  review) or are promoted to the `community` source with status `active` on approval.
* Publishing a user plant (visibility `public`) opens a plant-level review contribution
  (`new_plant` first, `correction` for later edits). Approval verifies the plant, so the
  next catalog version includes it.
* `add_property` / `correction` contributions on shared catalog plants carry their own
  observations (`contribution_id`). Private ones are only overlaid for their owner;
  public ones wait for moderation and are promoted to `community` on approval.
* Values are never updated in place: changes supersede the previous revision.
"""
from __future__ import annotations

import uuid

from . import db, properties, sources
from .auth import Caller
from .errors import Aborted, FailedPrecondition, InvalidArgument, NotFound, PermissionDeniedError
from .normalize import UNKNOWN, InvalidValue, canonical_key, clean_text, normalize_value, storage_reference, to_json_value
from .resolver import resolve_plants

USER_SOURCE = uuid.UUID(sources.SOURCE_IDS[sources.USER])
COMMUNITY_SOURCE = uuid.UUID(sources.SOURCE_IDS[sources.COMMUNITY])
MAX_PROPERTIES = 100
VISIBILITIES = ("private", "public")

PLANT_CONTRIBUTION_SELECT = (
    "SELECT contribution_id, 'plant' AS type, kind, owner_id, plant_id, visibility, status, payload, review_note, "
    "reviewed_by, reviewed_at, created_at, updated_at, revision FROM plant_contribution")
SITE_CONTRIBUTION_SELECT = (
    "SELECT contribution_id, 'site' AS type, 'site_data' AS kind, user_id AS owner_id, NULL::uuid AS plant_id, "
    "visibility, review_status AS status, jsonb_build_object('field_name', field_name, 'latitude', latitude, "
    "'longitude', longitude, 'soil_type', soil_type, 'file_path', file_path) AS payload, review_note, reviewed_by, "
    "reviewed_at, uploaded_at AS created_at, updated_at, revision FROM user_contribution")


# ----- Validation -----

def text_field(value: str | None, path: str, *, required=False, limit=300) -> str | None:
    text = clean_text(value or "")
    if not text:
        if required:
            raise InvalidArgument(path, "required", "This field is required.")
        return None
    if len(text) > limit:
        raise InvalidArgument(path, "too_long")
    return text


def visibility(value: str, path: str = "visibility", default: str = "private") -> str:
    value = (value or default).strip().lower()
    if value not in VISIBILITIES:
        raise InvalidArgument(path, "invalid_visibility")
    return value


def parse_properties(inputs, path: str) -> list[dict]:
    from .convert import property_input_value
    items, seen = [], set()
    if len(inputs) > MAX_PROPERTIES:
        raise InvalidArgument(path, "too_many_items")
    for index, item in enumerate(inputs):
        definition = properties.PROPERTIES.get(item.code)
        if definition is None:
            raise InvalidArgument(f"{path}[{index}].code", "unknown_property")
        if item.code in seen:
            raise InvalidArgument(f"{path}[{index}].code", "duplicate_property")
        seen.add(item.code)
        raw = property_input_value(item)
        unit = item.unit.strip() or None
        if unit is not None and len(unit) > 20:
            raise InvalidArgument(f"{path}[{index}].unit", "invalid_unit")
        if isinstance(raw, float) and definition.value_type == "integer" and raw.is_integer():
            raw = int(raw)
        try:
            value = normalize_value(definition, raw, unit)
        except InvalidValue as error:
            raise InvalidArgument(f"{path}[{index}]", error.reason) from None
        if value is UNKNOWN:
            # Unknown is expressed by omitting the property, never by an empty value.
            raise InvalidArgument(f"{path}[{index}]", "value_required")
        items.append({"code": definition.code, "value": to_json_value(value), "unit": definition.unit,
                      "original": {"value": raw, "unit": unit}})
    return items


def parse_codes(codes, path: str) -> list[str]:
    result = []
    for index, code in enumerate(codes):
        if code not in properties.PROPERTIES:
            raise InvalidArgument(f"{path}[{index}]", "unknown_property")
        if code not in result:
            result.append(code)
    return result


def payload_from_plant_message(message, items, *, partial_identity=False) -> dict:
    payload = {"scientific_name": text_field(message.scientific_name, "plant.scientific_name"),
            "common_name": text_field(message.common_name, "plant.common_name"),
            "family": text_field(message.family, "plant.family", limit=120),
            "genus": text_field(message.genus, "plant.genus", limit=120),
            "note": text_field(message.note, "plant.note", limit=2000),
            "reference": text_field(message.reference, "plant.reference", limit=1000),
            "properties": [{"code": i["code"], "value": i["value"], "unit": i["unit"]} for i in items]}
    if partial_identity:
        # These proto3 strings have no presence; empty values cannot express a clear.
        for field in ("scientific_name", "common_name", "family", "genus"):
            if payload[field] is None:
                del payload[field]
    return payload


def site_payload(message) -> dict:
    field_name = text_field(message.field_name, "site.field_name", required=True, limit=120)
    has_lat, has_lon = message.HasField("latitude"), message.HasField("longitude")
    if has_lat != has_lon:
        raise InvalidArgument("site.latitude", "coordinates_incomplete")
    latitude = longitude = None
    if has_lat:
        latitude, longitude = message.latitude, message.longitude
        if not -90 <= latitude <= 90:
            raise InvalidArgument("site.latitude", "out_of_range")
        if not -180 <= longitude <= 180:
            raise InvalidArgument("site.longitude", "out_of_range")
        latitude, longitude = round(latitude, 6), round(longitude, 6)
    file_path = None
    if message.file_path.strip():
        try:
            file_path = storage_reference(message.file_path)
        except InvalidValue:
            raise InvalidArgument("site.file_path", "invalid_reference",
                                  "file_path must be an opaque storage reference such as media:<id>.") from None
    return {"field_name": field_name, "latitude": latitude, "longitude": longitude,
            "soil_type": text_field(message.soil_type, "site.soil_type", limit=120), "file_path": file_path}


def check_revision(row, expected: int) -> None:
    if expected and row["revision"] != expected:
        raise Aborted("the resource was modified concurrently", reason="revision_mismatch")


async def outbox(conn, event_type: str, aggregate_type: str, aggregate_id, payload: dict) -> None:
    await db.execute(conn, "outbox_insert",
        "INSERT INTO catalog_outbox (event_type, aggregate_type, aggregate_id, payload) VALUES ($1, $2, $3, $4)",
        event_type, aggregate_type, str(aggregate_id), payload)


# ----- Observations -----

async def write_observation(conn, plant_id, owner_id, item: dict, status: str, *, source_id=USER_SOURCE,
                            contribution_id=None) -> None:
    previous = await db.fetchrow(conn, "obs_supersede",
        "UPDATE plant_property_observation SET superseded_at = now() WHERE plant_id = $1 AND property_code = $2 "
        "AND source_id = $3 AND external_id = '' AND contribution_id IS NOT DISTINCT FROM $4 AND superseded_at IS NULL "
        "RETURNING revision", plant_id, item["code"], source_id, contribution_id)
    await db.execute(conn, "obs_insert",
        "INSERT INTO plant_property_observation (plant_id, property_code, source_id, contribution_id, owner_id, "
        "external_id, value, unit, original, status, revision) VALUES ($1, $2, $3, $4, $5, '', $6, $7, $8, $9, $10)",
        plant_id, item["code"], source_id, contribution_id, owner_id, item["value"], item["unit"],
        item.get("original"), status, (previous["revision"] + 1) if previous else 1)


async def retract_observations(conn, plant_id, codes, *, contribution_id=None, source_id=USER_SOURCE) -> None:
    await db.execute(conn, "obs_retract",
        "UPDATE plant_property_observation SET superseded_at = now() WHERE plant_id = $1 AND source_id = $2 "
        "AND contribution_id IS NOT DISTINCT FROM $3 AND superseded_at IS NULL "
        "AND ($4::text[] IS NULL OR property_code = ANY($4::text[]))",
        plant_id, source_id, contribution_id, None if codes is None else list(codes))


async def set_user_status(conn, plant_id, status: str, *, contribution_id=None, from_statuses=("private", "pending")):
    """Workflow transition of current user observations (values are unchanged)."""
    await db.execute(conn, "obs_status",
        "UPDATE plant_property_observation SET status = $4 WHERE plant_id = $1 AND source_id = $2 "
        "AND contribution_id IS NOT DISTINCT FROM $3 AND superseded_at IS NULL AND status = ANY($5::text[])",
        plant_id, USER_SOURCE, contribution_id, status, list(from_statuses))


async def promote(conn, plant_id, *, contribution_id=None, owner_id, approval_id=None) -> int:
    """Approval: copy pending user observations to the verified community source."""
    rows = await db.fetch(conn, "obs_pending",
        "SELECT observation_id, property_code, value, unit, original, owner_id FROM plant_property_observation "
        "WHERE plant_id = $1 AND source_id = $2 AND contribution_id IS NOT DISTINCT FROM $3 AND superseded_at IS NULL "
        "AND status = 'pending' AND owner_id = $4 ORDER BY property_code", plant_id, USER_SOURCE, contribution_id,
                owner_id)
    for row in rows:
        await write_observation(conn, plant_id, row["owner_id"], {
            "code": row["property_code"], "value": row["value"], "unit": row["unit"], "original": row["original"]},
            "active", source_id=COMMUNITY_SOURCE, contribution_id=approval_id or contribution_id)
        await db.execute(conn, "obs_promoted", "UPDATE plant_property_observation SET superseded_at = now() "
                         "WHERE observation_id = $1", row["observation_id"])
    return len(rows)


async def flag_and_resolve(conn, plant_id) -> None:
    await db.execute(conn, "plant_flag", "UPDATE plant SET needs_resolution = true WHERE plant_id = $1", plant_id)
    await resolve_plants(conn, [plant_id])


# ----- User plants -----

async def insert_contribution(conn, owner_id, kind: str, plant_id, contribution_visibility: str, payload: dict):
    contribution_id = uuid.uuid4()
    status = "private" if contribution_visibility == "private" else "pending"
    await db.execute(conn, "contribution_insert",
        "INSERT INTO plant_contribution (contribution_id, owner_id, kind, plant_id, visibility, status, payload) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)", contribution_id, owner_id, kind, plant_id, contribution_visibility,
        status, payload)
    await outbox(conn, "catalog.contribution.created", "contribution", contribution_id,
                 {"type": "plant", "kind": kind, "status": status, "plant_id": str(plant_id) if plant_id else None})
    return contribution_id


async def create_user_plant(conn, caller: Caller, message, plant_visibility: str, items, *, contribution_kind=None,
                            note=None, reference=None):
    """Create a user plant; returns (plant_id, contribution_id or None)."""
    scientific = text_field(message.scientific_name, "scientific_name", required=True)
    identity = {"scientific_name": scientific,
                "common_name": text_field(message.common_name, "common_name"),
                "family": text_field(message.family, "family", limit=120),
                "genus": text_field(message.genus, "genus", limit=120),
                "rank": text_field(getattr(message, "rank", ""), "rank", limit=40)}
    plant_id = uuid.uuid4()
    review = "pending" if plant_visibility == "public" else "not_required"
    await db.execute(conn, "plant_insert_user",
        "INSERT INTO plant (plant_id, scientific_name, common_name, family, genus, rank, canonical_key, origin, owner_id, "
        "visibility, review_status, needs_resolution) VALUES ($1, $2, $3, $4, $5, $6, $7, 'user', $8, $9, $10, true)",
        plant_id, identity["scientific_name"], identity["common_name"], identity["family"], identity["genus"],
        identity["rank"], canonical_key(scientific), caller.user_id, plant_visibility, review)
    await write_names(conn, plant_id, identity)
    status = "private" if plant_visibility == "private" else "pending"
    for item in items:
        await write_observation(conn, plant_id, caller.user_id, item, status)
    contribution_id = None
    if plant_visibility == "public" or contribution_kind:
        payload = {**identity, "note": note, "reference": reference,
                   "properties": [{"code": i["code"], "value": i["value"], "unit": i["unit"]} for i in items]}
        contribution_id = await insert_contribution(conn, caller.user_id, contribution_kind or "new_plant", plant_id,
                                                    plant_visibility, payload)
    await resolve_plants(conn, [plant_id])
    await outbox(conn, "catalog.plant.created", "plant", plant_id, {"origin": "user", "visibility": plant_visibility})
    return plant_id, contribution_id


async def write_names(conn, plant_id, identity: dict, *, source_id=USER_SOURCE) -> None:
    """Replace the user-supplied names of a user plant (record_ref scoped to the plant)."""
    ref = f"user:{plant_id}"
    wanted = [("scientific", identity["scientific_name"])]
    if identity.get("common_name"):
        wanted.append(("common", identity["common_name"]))
    await db.execute(conn, "names_retract_user",
        "UPDATE plant_name SET status = 'retracted', retracted_at = now() WHERE plant_id = $1 "
        "AND source_id = ANY($2::uuid[]) AND record_ref = $3 AND status = 'active'",
        plant_id, [USER_SOURCE, COMMUNITY_SOURCE], ref)
    for kind, name in wanted:
        await db.execute(conn, "names_upsert_user",
            "INSERT INTO plant_name (plant_id, name, name_key, kind, language, source_id, record_ref) "
            "VALUES ($1, $2, $3, $4, '', $5, $6) ON CONFLICT (plant_id, kind, name_key, language, source_id, record_ref) "
            "DO UPDATE SET status = 'active', retracted_at = NULL, name = EXCLUDED.name",
            plant_id, name, canonical_key(name), kind, source_id, ref)


async def open_review(conn, plant_row):
    return await db.fetchrow(conn, "contribution_open_review",
        "SELECT * FROM plant_contribution WHERE plant_id = $1 AND owner_id = $2 AND status IN ('private', 'pending') "
        "AND kind IN ('new_plant', 'correction') ORDER BY created_at DESC LIMIT 1 FOR UPDATE", plant_row["plant_id"],
        plant_row["owner_id"])


async def plant_review_payload(conn, plant_id, *, note=None, reference=None, pending_only=False):
    """Authoritative owner content, not a patch or a resolver-selected third-party value."""
    identity = await db.fetchrow(conn, "plant_review_identity",
        "SELECT scientific_name, common_name, family, genus, rank FROM plant WHERE plant_id = $1", plant_id)
    items = await db.fetch(conn, "plant_review_properties",
        "SELECT o.property_code AS code, o.value, o.unit FROM plant_property_observation o "
        "JOIN plant p ON p.plant_id = o.plant_id WHERE o.plant_id = $1 AND o.owner_id = p.owner_id "
        "AND o.source_id = $2 AND o.contribution_id IS NULL AND o.superseded_at IS NULL "
        "AND o.status = ANY($3::text[]) ORDER BY o.property_code", plant_id, USER_SOURCE,
        ["pending"] if pending_only else ["private", "pending"])
    return {**dict(identity), "note": note, "reference": reference, "properties": [dict(i) for i in items]}


async def stage_owner_properties(conn, row, status):
    """Move the last approved owner baseline back into the editable workflow.

    Gold snapshots remain immutable. Only this plant owner's plant-level community
    observations are staged; other contributors' observations are never promoted.
    """
    rows = await db.fetch(conn, "plant_stage_properties",
        "SELECT o.property_code, o.value, o.unit, o.original FROM plant_property_observation o "
        "WHERE o.plant_id = $1 AND o.owner_id = $2 AND o.source_id = $3 AND o.status = 'active' "
        "AND o.superseded_at IS NULL AND (o.contribution_id IS NULL OR EXISTS "
        "(SELECT 1 FROM plant_contribution c WHERE c.contribution_id = o.contribution_id "
        "AND c.plant_id = o.plant_id AND c.owner_id = $2 AND c.status = 'approved')) "
        "ORDER BY o.recorded_at, o.observation_id", row["plant_id"], row["owner_id"], COMMUNITY_SOURCE)
    current = await db.fetch(conn, "plant_stage_current",
        "SELECT property_code FROM plant_property_observation WHERE plant_id = $1 AND owner_id = $2 "
        "AND source_id = $3 AND contribution_id IS NULL AND superseded_at IS NULL",
        row["plant_id"], row["owner_id"], USER_SOURCE)
    current_codes = {r["property_code"] for r in current}
    # Newest approved value wins if older deployments left multiple review revisions current.
    baseline = {r["property_code"]: r for r in rows}
    for code, item in baseline.items():
        if code not in current_codes:
            await write_observation(conn, row["plant_id"], row["owner_id"],
                {"code": code, "value": item["value"], "unit": item["unit"], "original": item["original"]}, status)
    await db.execute(conn, "plant_stage_retract",
        "UPDATE plant_property_observation o SET superseded_at = now() WHERE o.plant_id = $1 "
        "AND o.owner_id = $2 AND o.source_id = $3 AND o.status = 'active' AND o.superseded_at IS NULL "
        "AND (o.contribution_id IS NULL OR EXISTS (SELECT 1 FROM plant_contribution c "
        "WHERE c.contribution_id = o.contribution_id AND c.plant_id = o.plant_id AND c.owner_id = $2 "
        "AND c.status = 'approved'))", row["plant_id"], row["owner_id"], COMMUNITY_SOURCE)


async def update_user_plant(conn, caller: Caller, row, *, identity_changes: dict, set_items, clear_codes,
                            new_visibility: str | None, note=None, contribution_row=None, reference=None):
    """Apply owner edits to a locked user plant row and re-resolve it."""
    plant_id = row["plant_id"]
    profile_identity = (row["profile"] or {}).get("identity") or {}
    identity = {k: profile_identity.get(k) for k in ("scientific_name", "common_name", "family", "genus", "rank")}
    identity["scientific_name"] = identity["scientific_name"] or row["scientific_name"]
    identity.update(identity_changes)
    old_visibility, review = row["visibility"], row["review_status"]
    target_visibility = new_visibility or old_visibility
    changed_content = bool(identity_changes or set_items or clear_codes)
    if target_visibility == "private":
        review = "not_required"
    elif old_visibility == "private" or changed_content or review == "rejected":
        review = "pending"
    await db.execute(conn, "plant_update_user",
        "UPDATE plant SET scientific_name = $2, common_name = $3, family = $4, genus = $5, rank = $6, canonical_key = $7, "
        "visibility = $8, review_status = $9, revision = revision + 1, updated_at = now(), needs_resolution = true "
        "WHERE plant_id = $1", plant_id, identity["scientific_name"], identity["common_name"], identity["family"],
        identity["genus"], identity["rank"], canonical_key(identity["scientific_name"]), target_visibility, review)
    if "scientific_name" in identity_changes or "common_name" in identity_changes:
        await write_names(conn, plant_id, identity)
    status = "private" if target_visibility == "private" else "pending"
    if review != "verified":
        await stage_owner_properties(conn, row, status)
    if clear_codes:
        await retract_observations(conn, plant_id, clear_codes)
    for item in set_items:
        await write_observation(conn, plant_id, row["owner_id"], item, status)
    # Bring the remaining user observations into the plant's workflow state.
    await set_user_status(conn, plant_id, status, from_statuses=("private", "pending", "rejected"))
    opened = contribution_row or await open_review(conn, row)
    previous_payload = opened["payload"] if opened else {}
    payload = await plant_review_payload(conn, plant_id,
        note=note if note is not None or contribution_row is not None else previous_payload.get("note"),
        reference=reference if reference is not None or contribution_row is not None else previous_payload.get("reference"))
    if opened is not None:
        contribution_status = "private" if target_visibility == "private" else "pending"
        if target_visibility == "private" and opened["status"] == "pending" and contribution_row is None:
            contribution_status = "withdrawn"
        await db.execute(conn, "contribution_update_review",
            "UPDATE plant_contribution SET payload = $2, visibility = $3, status = $4, "
            "updated_at = now(), revision = revision + 1 WHERE contribution_id = $1",
            opened["contribution_id"], payload, target_visibility, contribution_status)
    elif review == "pending":
        await insert_contribution(conn, row["owner_id"], "new_plant" if old_visibility == "private" and
                                  row["review_status"] != "rejected" else "correction", plant_id, "public", payload)
    await resolve_plants(conn, [plant_id])
    await outbox(conn, "catalog.plant.updated", "plant", plant_id, {"visibility": target_visibility, "review_status": review})


async def delete_plant(conn, caller: Caller, row) -> None:
    await db.execute(conn, "plant_delete",
        "UPDATE plant SET lifecycle_status = 'deleted', deleted_at = now(), revision = revision + 1, updated_at = now() "
        "WHERE plant_id = $1", row["plant_id"])
    await db.execute(conn, "contribution_withdraw_plant",
        "UPDATE plant_contribution SET status = 'withdrawn', updated_at = now(), revision = revision + 1 "
        "WHERE plant_id = $1 AND status IN ('private', 'pending')", row["plant_id"])
    await outbox(conn, "catalog.plant.deleted", "plant", row["plant_id"], {"origin": row["origin"]})


def require_plant_owner(caller: Caller, row) -> None:
    if row["origin"] != "user":
        if caller.is_admin:
            return
        raise PermissionDeniedError("catalog plants can only be changed through contributions")
    if not (caller.is_admin or (caller.user_id is not None and str(row["owner_id"]) == str(caller.user_id))):
        raise PermissionDeniedError("only the owner can change this plant")


# ----- Contributions -----

async def get_contribution(conn, contribution_id, lock: bool = False):
    suffix = " WHERE contribution_id = $1" + (" FOR UPDATE" if lock else "")
    row = await db.fetchrow(conn, "contribution_get_plant", PLANT_CONTRIBUTION_SELECT + suffix, contribution_id)
    if row is None:
        row = await db.fetchrow(conn, "contribution_get_site", SITE_CONTRIBUTION_SELECT + suffix, contribution_id)
    if row is None:
        raise NotFound("contribution not found")
    return row


def can_view_contribution(caller: Caller, row) -> bool:
    if str(row["owner_id"]) == str(caller.user_id) or caller.is_admin:
        return True
    if row["status"] == "approved" and row["visibility"] == "public":
        return True
    return caller.is_moderator and row["status"] in ("pending", "approved", "rejected")


def is_plant_level(row, plant_row) -> bool:
    """A review of the contributor's own user plant (as opposed to data on a shared plant)."""
    return (plant_row is not None and plant_row["origin"] == "user"
            and str(plant_row["owner_id"]) == str(row["owner_id"]))


async def create_site(conn, caller: Caller, message, contribution_visibility: str):
    payload = site_payload(message)
    contribution_id = uuid.uuid4()
    status = "private" if contribution_visibility == "private" else "pending"
    await db.execute(conn, "site_insert",
        "INSERT INTO user_contribution (contribution_id, user_id, field_name, latitude, longitude, soil_type, file_path, "
        "review_status, visibility) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)", contribution_id, caller.user_id,
        payload["field_name"], payload["latitude"], payload["longitude"], payload["soil_type"], payload["file_path"],
        status, contribution_visibility)
    await outbox(conn, "catalog.contribution.created", "contribution", contribution_id, {"type": "site", "status": status})
    return contribution_id


async def create_plant_data(conn, caller: Caller, kind: str, plant_row, message, contribution_visibility: str):
    """add_property / correction on a shared catalog plant."""
    items = parse_properties(message.properties, "plant.properties")
    payload = payload_from_plant_message(message, items, partial_identity=True)
    if not items and not any(payload.get(k) for k in ("scientific_name", "common_name", "family", "genus")):
        raise InvalidArgument("plant.properties", "required", "A contribution must contain at least one value.")
    contribution_id = await insert_contribution(conn, caller.user_id, kind, plant_row["plant_id"],
                                                contribution_visibility, payload)
    status = "private" if contribution_visibility == "private" else "pending"
    for item in items:
        await write_observation(conn, plant_row["plant_id"], caller.user_id, item, status, contribution_id=contribution_id)
    return contribution_id


async def update_plant_data(conn, row, message, new_visibility):
    contribution_id, plant_id = row["contribution_id"], row["plant_id"]
    visibility_value = new_visibility or row["visibility"]
    status = "private" if visibility_value == "private" else "pending"
    payload = row["payload"]
    if message is not None:
        items = parse_properties(message.properties, "plant.properties")
        payload = payload_from_plant_message(message, items, partial_identity=True)
        if not items and not any(payload.get(k) for k in ("scientific_name", "common_name", "family", "genus")):
            raise InvalidArgument("plant.properties", "required", "A contribution must contain at least one value.")
        await retract_observations(conn, plant_id, None, contribution_id=contribution_id)
        for item in items:
            await write_observation(conn, plant_id, row["owner_id"], item, status, contribution_id=contribution_id)
    else:
        await set_user_status(conn, plant_id, status, contribution_id=contribution_id)
    await db.execute(conn, "contribution_update",
        "UPDATE plant_contribution SET payload = $2, visibility = $3, status = $4, revision = revision + 1, "
        "updated_at = now() WHERE contribution_id = $1", contribution_id, payload, visibility_value, status)


async def update_site(conn, row, message, new_visibility):
    visibility_value = new_visibility or row["visibility"]
    status = "private" if visibility_value == "private" else "pending"
    payload = site_payload(message) if message is not None else dict(row["payload"])
    await db.execute(conn, "site_update",
        "UPDATE user_contribution SET field_name = $2, latitude = $3, longitude = $4, soil_type = $5, file_path = $6, "
        "visibility = $7, review_status = $8, revision = revision + 1, updated_at = now() WHERE contribution_id = $1",
        row["contribution_id"], payload["field_name"], payload["latitude"], payload["longitude"], payload["soil_type"],
        payload["file_path"], visibility_value, status)


async def withdraw(conn, row, plant_row) -> None:
    if row["type"] == "site":
        await db.execute(conn, "site_withdraw",
            "UPDATE user_contribution SET review_status = 'withdrawn', revision = revision + 1, updated_at = now() "
            "WHERE contribution_id = $1", row["contribution_id"])
        return
    await db.execute(conn, "contribution_withdraw",
        "UPDATE plant_contribution SET status = 'withdrawn', revision = revision + 1, updated_at = now() "
        "WHERE contribution_id = $1", row["contribution_id"])
    if row["plant_id"] is None:
        return
    if is_plant_level(row, plant_row):
        # Preserve the full owner baseline when withdrawing a reviewed-plant correction.
        await stage_owner_properties(conn, plant_row, "private")
        await db.execute(conn, "plant_unpublish",
            "UPDATE plant SET visibility = 'private', review_status = 'not_required', revision = revision + 1, "
            "updated_at = now() WHERE plant_id = $1", row["plant_id"])
        await set_user_status(conn, row["plant_id"], "private", from_statuses=("private", "pending", "rejected"))
    else:
        await retract_observations(conn, row["plant_id"], None, contribution_id=row["contribution_id"])
    await flag_and_resolve(conn, row["plant_id"])


async def apply_identity_correction(conn, row, plant_row) -> None:
    """Apply a moderated identity patch, preserving UUID and review-linked name evidence."""
    changes = {field: text_field(row["payload"][field], f"plant.{field}",
                                required=field == "scientific_name", limit=limit)
               for field, limit in (("scientific_name", 300), ("common_name", 300), ("family", 120), ("genus", 120))
               if row["payload"].get(field) is not None}
    if not changes:
        return
    plant_id = plant_row["plant_id"]
    previous = plant_row["scientific_name"]
    if "scientific_name" in changes:
        key = canonical_key(changes["scientific_name"])
        duplicate = await db.fetchval(conn, "correction_duplicate",
            "SELECT plant_id FROM plant WHERE canonical_key = $1 AND plant_id <> $2 "
            "AND (origin <> 'user' OR (lifecycle_status = 'active' AND visibility = 'public' "
            "AND review_status = 'verified')) LIMIT 1", key, plant_id)
        if duplicate is not None:
            raise FailedPrecondition("a catalog plant with this scientific name already exists", reason="duplicate_plant")
        changes["canonical_key"] = key
    assignments = [f"{field} = ${index}" for index, field in enumerate(changes, start=2)]
    # Text corrections do not assert a provider's taxonomy ID for the new name.
    identity = (plant_row["profile"] or {}).get("identity") or {}
    for field in ("family", "genus"):
        if field in changes and changes[field] != identity.get(field):
            assignments.append(f"{field}_id = NULL")
    await db.execute(conn, "plant_identity_correction",
        "UPDATE plant SET " + ", ".join(assignments) +
        ", revision = revision + 1, updated_at = now(), needs_resolution = true WHERE plant_id = $1",
        plant_id, *changes.values())
    names = []
    if "scientific_name" in changes:
        names.append(("scientific", changes["scientific_name"]))
        if changes["scientific_name"] != previous:
            names.append(("synonym", previous))
    if changes.get("common_name"):
        names.append(("common", changes["common_name"]))
    for kind, name in names:
        await db.execute(conn, "correction_name",
            "INSERT INTO plant_name (plant_id, name, name_key, kind, language, source_id, record_ref) "
            "VALUES ($1, $2, $3, $4, '', $5, $6) "
            "ON CONFLICT (plant_id, kind, name_key, language, source_id, record_ref) "
            "DO UPDATE SET status = 'active', retracted_at = NULL, name = EXCLUDED.name",
            plant_id, name, canonical_key(name), kind, COMMUNITY_SOURCE, f"contribution:{row['contribution_id']}")


async def review(conn, caller: Caller, row, plant_row, decision: str, note: str | None) -> None:
    approved = decision == "approve"
    status = "approved" if approved else "rejected"
    if row["type"] == "site":
        await db.execute(conn, "site_review",
            "UPDATE user_contribution SET review_status = $2, review_note = $3, reviewed_by = $4, reviewed_at = now(), "
            "revision = revision + 1, updated_at = now() WHERE contribution_id = $1",
            row["contribution_id"], status, note, caller.user_id)
    else:
        plant_id = row["plant_id"]
        if plant_id is not None:
            if is_plant_level(row, plant_row):
                if approved:
                    payload = await plant_review_payload(conn, plant_id,
                        note=row["payload"].get("note"), reference=row["payload"].get("reference"), pending_only=True)
                    reviewed_payload = dict(row["payload"])
                    reviewed_payload["properties"] = sorted(reviewed_payload.get("properties") or [],
                                                            key=lambda item: item["code"])
                    if (plant_row["visibility"] != "public" or plant_row["review_status"] != "pending"
                            or payload != reviewed_payload):
                        raise FailedPrecondition("plant content differs from the review snapshot; resubmit it",
                                                 reason="review_content_changed")
                    duplicate = await db.fetchval(conn, "plant_duplicate",
                        "SELECT plant_id FROM plant WHERE canonical_key = $1 AND plant_id <> $2 AND lifecycle_status = 'active' "
                        "AND (origin <> 'user' OR (visibility = 'public' AND review_status = 'verified')) LIMIT 1",
                        plant_row["name_sort"], plant_id)
                    if duplicate is not None:
                        raise FailedPrecondition(f"a catalog plant with this scientific name already exists: {duplicate}",
                                                 reason="duplicate_plant")
                    await write_names(conn, plant_id, payload, source_id=COMMUNITY_SOURCE)
                    await promote(conn, plant_id, owner_id=row["owner_id"], approval_id=row["contribution_id"])
                    await db.execute(conn, "plant_verify",
                        "UPDATE plant SET review_status = 'verified', revision = revision + 1, updated_at = now() "
                        "WHERE plant_id = $1", plant_id)
                else:
                    await set_user_status(conn, plant_id, "private", from_statuses=("pending",))
                    await db.execute(conn, "plant_reject",
                        "UPDATE plant SET review_status = 'rejected', revision = revision + 1, updated_at = now() "
                        "WHERE plant_id = $1", plant_id)
            elif approved:
                if row["kind"] == "correction":
                    await apply_identity_correction(conn, row, plant_row)
                await promote(conn, plant_id, contribution_id=row["contribution_id"], owner_id=row["owner_id"])
            else:
                await set_user_status(conn, plant_id, "rejected", contribution_id=row["contribution_id"],
                                      from_statuses=("pending",))
            await flag_and_resolve(conn, plant_id)
        await db.execute(conn, "contribution_review",
            "UPDATE plant_contribution SET status = $2, review_note = $3, reviewed_by = $4, reviewed_at = now(), "
            "revision = revision + 1, updated_at = now() WHERE contribution_id = $1",
            row["contribution_id"], status, note, caller.user_id)
    await outbox(conn, "catalog.contribution.reviewed", "contribution", row["contribution_id"],
                 {"type": row["type"], "status": status})
