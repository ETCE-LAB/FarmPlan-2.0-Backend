"""Conversion between database rows / profile documents and protobuf messages."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from catalog.v1 import catalog_pb2

from . import properties


def ts(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def set_value(message, definition, value) -> None:
    """Set the `value` oneof of PropertyValue/PropertyObservation by registry type."""
    if value is None:
        return
    kind = definition.value_type if definition is not None else None
    if kind in ("number", "integer") or (kind is None and isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)):
        message.number = float(value)
    elif kind == "boolean" or isinstance(value, bool):
        message.boolean = bool(value)
    elif kind == "month_list":
        message.integers.values.extend(int(v) for v in value)
    elif kind == "text_list" or isinstance(value, list):
        message.texts.values.extend(str(v) for v in value)
    else:
        message.text = str(value)


def property_values(profile: dict, selected=None, overlay: dict | None = None):
    """Resolved PropertyValues (known first, registry order) and unknown codes."""
    definitions = selected if selected is not None else list(properties.PROPERTIES.values())
    resolved = dict(profile.get("properties") or {})
    if overlay:
        resolved.update(overlay)
    values, unknown = [], []
    for definition in definitions:
        item = resolved.get(definition.code)
        if item is None:
            unknown.append(definition.code)
            continue
        message = catalog_pb2.PropertyValue(code=definition.code, category=definition.category, known=True,
                                            unit=definition.unit or "", source=item.get("source") or "",
                                            observation_id=str(item.get("observation_id") or ""),
                                            alternative_count=int(item.get("alternatives") or 0),
                                            verified=bool(item.get("verified")))
        set_value(message, definition, item.get("value"))
        values.append(message)
    return values, unknown


def plant(row, *, full: bool, version_label: str = "", caller=None, overlay: dict | None = None,
          selected=None) -> catalog_pb2.Plant:
    """Build a Plant from a gold (`plant_version`) or live (`plant`) row with a profile."""
    profile = row["profile"] or {}
    identity = profile.get("identity") or {}
    values, unknown = property_values(profile, selected, overlay)
    owner = row.get("owner_id") if hasattr(row, "get") else None
    message = catalog_pb2.Plant(
        id=str(row["plant_id"]),
        scientific_name=identity.get("scientific_name") or row["scientific_name"] or "",
        common_name=identity.get("common_name") or "",
        family=identity.get("family") or "",
        family_common_name=identity.get("family_common_name") or "",
        genus=identity.get("genus") or "",
        rank=identity.get("rank") or "",
        author=identity.get("author") or "",
        origin=identity.get("origin") or row["origin"] or "",
        visibility=row.get("visibility") or "public",
        review_status=row.get("review_status") or "not_required",
        properties=values,
        unknown_properties=unknown,
        sources=profile.get("sources") or [],
        catalog_version=version_label,
        created_at=ts(row.get("created_at")),
        updated_at=ts(row.get("updated_at")),
        revision=int(row.get("revision") or 0),
        has_private_overlay=bool(overlay),
    )
    if identity.get("publication_year") is not None:
        message.publication_year = int(identity["publication_year"])
    if owner is not None and caller is not None and (caller.is_admin or str(caller.user_id) == str(owner)):
        message.owner_id = str(owner)
    if full:
        message.names.extend(catalog_pb2.PlantName(name=n["name"], kind=n["kind"], language=n.get("language") or "",
                                                   source=n.get("source") or "") for n in profile.get("names") or [])
        message.references.extend(reference(r) for r in profile.get("references") or [])
        message.distributions.extend(catalog_pb2.Distribution(
            region=d["region"], region_code=d.get("region_code") or "", establishment=d["establishment"],
            source=d.get("source") or "") for d in profile.get("distributions") or [])
    return message


def reference(r) -> catalog_pb2.ExternalReference:
    return catalog_pb2.ExternalReference(source=r.get("source") or "", id_type=r.get("id_type") or "",
                                         external_id=r.get("external_id") or "", url=r.get("url") or "",
                                         citation=r.get("citation") or "", license=r.get("license") or "",
                                         license_url=r.get("license_url") or "")


def profile(row, version_label: str, selected) -> catalog_pb2.PlantProfile:
    document = row["profile"] or {}
    identity = document.get("identity") or {}
    values, unknown = property_values(document, selected)
    return catalog_pb2.PlantProfile(
        plant_id=str(row["plant_id"]), catalog_version=version_label,
        scientific_name=identity.get("scientific_name") or "", common_name=identity.get("common_name") or "",
        family=identity.get("family") or "", genus=identity.get("genus") or "", rank=identity.get("rank") or "",
        properties=values, unknown_properties=unknown, profile_hash=row["profile_hash"] or "",
        sources=document.get("sources") or [])


def observation(row, selected_ids=frozenset()) -> catalog_pb2.PropertyObservation:
    definition = properties.PROPERTIES.get(row["property_code"])
    message = catalog_pb2.PropertyObservation(
        id=str(row["observation_id"]), code=row["property_code"], unit=row["unit"] or "",
        source=row["source"], dataset_id=str(row["dataset_id"] or ""),
        contribution_id=str(row["contribution_id"] or ""), external_id=row["external_id"] or "",
        revision=row["revision"], status=row["status"], recorded_at=ts(row["recorded_at"]),
        superseded_at=ts(row["superseded_at"]), valid_from=ts(row["valid_from"]), valid_to=ts(row["valid_to"]),
        selected=row["observation_id"] in selected_ids,
        original_json="" if row["original"] is None else _json(row["original"]))
    if row["quality"] is not None:
        message.quality = int(row["quality"])
    set_value(message, definition, row["value"])
    return message


def _json(value) -> str:
    from .db import dumps
    return dumps(value)


def version(row, latest_seq=None) -> catalog_pb2.CatalogVersion:
    return catalog_pb2.CatalogVersion(
        id=str(row["catalog_version_id"]), label=row["label"], sequence=row["seq"], status=row["status"],
        created_at=ts(row["created_at"]), published_at=ts(row["published_at"]), snapshot_at=ts(row["snapshot_at"]),
        dataset_ids=[str(d) for d in row["dataset_ids"] or []], plant_count=row["plant_count"],
        changed_count=row["changed_count"], removed_count=row["removed_count"], notes=row["notes"] or "",
        is_latest=latest_seq is not None and row["seq"] == latest_seq and row["status"] == "published")


def dataset(row) -> catalog_pb2.Dataset:
    return catalog_pb2.Dataset(
        id=str(row["dataset_id"]), source=row["source"], adapter=row["adapter"], name=row["name"],
        version_label=row["version_label"], status=row["status"],
        files=[catalog_pb2.DatasetFile(role=f["role"], path=f["path"], sha256=f.get("sha256") or "",
                                       size_bytes=int(f.get("size_bytes") or 0)) for f in row["files"] or []],
        checksum=row["checksum"] or "", record_counts={k: int(v) for k, v in (row["record_counts"] or {}).items()},
        license=row["license"] or "", license_url=row["license_url"] or "", attribution=row["attribution"] or "",
        redistribution_allowed=row["redistribution_allowed"], registered_at=ts(row["registered_at"]),
        validated_at=ts(row["validated_at"]))


def job_progress(progress):
    return catalog_pb2.JobProgress(**{key: progress.get(key) or 0 for key in (
        "records_read", "records_written", "records_unchanged", "records_failed", "records_total",
        "records_per_second", "records_staged", "values_rejected")})


def failure_category(stage, reason):
    if stage in ("reference_review", "license_exclusion"):
        return stage
    return "value_rejection" if reason.startswith("value_") else "record_error"


def import_report(row, counts):
    totals = (row["progress"] or {}).get("totals", {})
    phases = {stage: job_progress(value) for stage, value in totals.items()
              if stage.startswith("bronze:") or stage == "normalize"}
    normal = totals.get("normalize", {})
    prepared = int(normal.get("records_staged") or 0)
    dry = bool((row["options"] or {}).get("skip_publish"))
    exclusion = (row["progress"] or {}).get("license_exclusion")
    excluded = exclusion is not None
    records_excluded = int((exclusion or {}).get("records") or 0)
    datasets_excluded = int((exclusion or {}).get("datasets") or 0)
    committed = row["status"] == "succeeded" and not dry and not excluded
    records = int(normal.get("records_written") or 0) + int(normal.get("records_unchanged") or 0) if committed else 0
    errors, values, reviews = (int(counts.get(k) or 0) for k in
                              ("record_error", "value_rejection", "reference_review"))
    warnings = bool(errors or values or reviews or excluded)
    outcome = "Preparation only; no shared catalog writes or publication." if dry else (
        "Dataset excluded by redistribution permissions; no shared catalog writes or publication." if excluded else
        "Catalog transaction committed." if committed else "No catalog commit confirmed for this job.")
    summary = (f"Job {row['status']}{' with warnings' if warnings else ''}. {outcome} "
               f"{prepared} inputs prepared; {records} inputs committed; "
               f"{records_excluded} inputs excluded; {datasets_excluded} datasets excluded; "
               f"{errors} record errors; {values} values rejected; {reviews} records require reference review. "
               + ("Catalog version associated with this job." if row["catalog_version_id"] else
                  "No catalog version associated with this job.")
               + ("" if committed else " Publication-time reference review is not confirmed."))
    return catalog_pb2.ImportReport(has_warnings=warnings, summary=summary, dry_run=dry,
        records_prepared=prepared, records_committed=records, published=bool(row["catalog_version_id"]),
        record_errors=errors, values_rejected=values, reference_reviews=reviews, phases=phases,
        reference_review_completed=committed, records_excluded=records_excluded,
        datasets_excluded=datasets_excluded)


def job(row, version_label: str = "", failure_counts=None) -> catalog_pb2.Job:
    progress = row["progress"] or {}
    return catalog_pb2.Job(
        id=str(row["job_id"]), kind=row["kind"], dataset_id=str(row["dataset_id"] or ""), status=row["status"],
        stage=row["stage"], cancel_requested=row["cancel_requested"], error_code=row["error_code"] or "",
        error_message=row["error_message"] or "", created_at=ts(row["created_at"]), started_at=ts(row["started_at"]),
        finished_at=ts(row["finished_at"]), heartbeat_at=ts(row["heartbeat_at"]), catalog_version=version_label,
        options={k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in (row["options"] or {}).items()},
        attempt=row["attempt"],
        report=import_report(row, failure_counts or {}) if row["kind"] in ("import", "reprocess") else None,
        progress=job_progress(progress))


def property_input_value(message):
    """Python value of a PropertyInput/PropertyValue oneof (None when unset)."""
    field = message.WhichOneof("value")
    if field is None:
        return None
    if field == "texts":
        return list(message.texts.values)
    if field == "integers":
        return list(message.integers.values)
    return getattr(message, field)


def contribution(row) -> catalog_pb2.Contribution:
    message = catalog_pb2.Contribution(
        id=str(row["contribution_id"]), type=row["type"], kind=row["kind"], owner_id=str(row["owner_id"]),
        plant_id=str(row["plant_id"] or ""), visibility=row["visibility"], status=row["status"],
        review_note=row["review_note"] or "", reviewed_by=str(row["reviewed_by"] or ""),
        reviewed_at=ts(row["reviewed_at"]), created_at=ts(row["created_at"]), updated_at=ts(row["updated_at"]),
        revision=row["revision"], verified=row["status"] == "approved")
    payload = row["payload"] or {}
    if row["type"] == "plant":
        plant_payload = catalog_pb2.PlantContributionPayload(
            scientific_name=payload.get("scientific_name") or "", common_name=payload.get("common_name") or "",
            family=payload.get("family") or "", genus=payload.get("genus") or "", note=payload.get("note") or "",
            reference=payload.get("reference") or "")
        for item in payload.get("properties") or []:
            value = catalog_pb2.PropertyInput(code=item["code"], unit=item.get("unit") or "")
            set_value(value, properties.PROPERTIES.get(item["code"]), item.get("value"))
            plant_payload.properties.append(value)
        message.plant.CopyFrom(plant_payload)
    else:
        site = catalog_pb2.SiteContributionPayload(field_name=payload.get("field_name") or "",
                                                   soil_type=payload.get("soil_type") or "",
                                                   file_path=payload.get("file_path") or "")
        if payload.get("latitude") is not None:
            site.latitude = float(payload["latitude"])
            site.longitude = float(payload["longitude"])
        message.site.CopyFrom(site)
    return message
