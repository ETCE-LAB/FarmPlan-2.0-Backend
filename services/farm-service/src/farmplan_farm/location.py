"""Computed Farm/Field locations and transactional location outbox events.

`farm.location.changed` registers the Farm area for the weather archive;
`field.location.changed` requests the Field's plant hardiness zone.

Called inside the transaction that changes a Farm boundary or its independent Fields
(the Farm row is locked there), so the domain change and its event commit or roll back
together (ADR 0002). An event is written only when the computed point actually changes.
The payload carries the point only: no owner id, name or contact data.
"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from .geometry import location

LOCATION_CHANGED = "farm.location.changed"
FIELD_LOCATION_CHANGED = "field.location.changed"
# Read-only Field properties maintained by Farm from the Analysis hardiness lookup.
HARDINESS_KEYS = ("hardinessZone", "localHardinessZone", "hardinessZoneStatus")
HARDINESS_STATUSES = ("pending", "available", "unavailable", "failed")


def field_point(geometry):
    return location(None, [geometry])


def prepare_field_hardiness(item: dict, existing: dict | None):
    """Carry the zone over when the Field point is unchanged; otherwise reset it.

    Returns the new (latitude, longitude) when a lookup must be requested, else None.
    """
    point = field_point(item["geometry"])
    if existing and existing.get("hardinessZoneStatus") and field_point(existing["geometry"]) == point:
        item.update({key: existing.get(key) for key in HARDINESS_KEYS})
        return None
    item.update(hardinessZone=None, localHardinessZone=None, hardinessZoneStatus="pending")
    return point


def _data(value):
    return json.loads(value) if isinstance(value, str) else value


class FarmLocation:
    async def enqueue_event(self, connection, event_type: str, aggregate_id: uuid.UUID, payload: dict) -> None:
        """Insert an outbox event; must run inside the domain change's transaction."""
        event = dict(event_id=uuid.uuid4(), aggregate_id=aggregate_id, event_type=event_type,
                     schema_version=1, payload=payload)
        if connection is None:
            self.pool.outbox.append(dict(event, status="pending", created_at=datetime.now(UTC)))
            return
        await connection.execute(
            "INSERT INTO farm_outbox(event_id, aggregate_id, event_type, schema_version, payload) "
            "VALUES($1,$2,$3,$4,$5::jsonb)",
            event["event_id"], aggregate_id, event_type, 1, json.dumps(payload))

    async def enqueue_field_location(self, connection, field_id: uuid.UUID, point) -> None:
        await self.enqueue_event(connection, FIELD_LOCATION_CHANGED, field_id,
                                 {"latitude": point[0], "longitude": point[1]})

    async def sync_location(self, connection, farm_id: uuid.UUID) -> None:
        if connection is None:
            row = self.pool.rows[farm_id]
            boundary = row["data"].get("boundary")
            fields = [] if boundary else [
                f["geometry"] for f in self.pool.fields.values() if f["farmId"] == str(farm_id)]
            previous = row.get("location")
        else:
            row = await connection.fetchrow(
                "SELECT data->'boundary' AS boundary, location_lat, location_lon FROM farms WHERE id=$1 FOR UPDATE",
                farm_id)
            boundary = _data(row["boundary"])
            fields = [] if boundary else [
                _data(r["geometry"]) for r in await connection.fetch(
                    "SELECT data->'geometry' AS geometry FROM fields WHERE farm_id=$1", farm_id)]
            previous = (row["location_lat"], row["location_lon"]) if row["location_lat"] is not None else None
        point = location(boundary, fields)
        if point == previous:
            return
        if connection is None:
            row["location"] = point
        else:
            await connection.execute(
                "UPDATE farms SET location_lat=$2, location_lon=$3 WHERE id=$1",
                farm_id, *(point if point else (None, None)))
        if point is not None:
            await self.enqueue_event(connection, LOCATION_CHANGED, farm_id,
                                     {"latitude": point[0], "longitude": point[1]})
