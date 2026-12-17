"""gRPC CatalogService implementation.

Every RPC goes through `_rpc`, which verifies the signed caller context, applies the
per-request deadline, records metrics and maps domain errors to gRPC status codes with
a JSON detail document: {"reason", "message", "details": [{"path", "code"}]}.
Internal errors never leak SQL or stack traces to callers.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

import asyncpg
import grpc
from catalog.v1 import catalog_pb2, catalog_pb2_grpc

from . import auth, convert, datasets, db, jobs, properties, queries, resolver, uploads, versioning, writes
from .adapters import ADAPTERS
from .resolution import canonical_json
from .read_models import CatalogReadMixin
from .errors import CatalogError, FailedPrecondition, InvalidArgument, NotFound, PermissionDeniedError, ResourceExhausted
from .observability import GRPC_LATENCY, GRPC_REQUESTS, SEARCH_LATENCY, Timer, log
from .tokens import InvalidPageToken, PageTokenCodec
from .synchronization import lock_catalog

logger = logging.getLogger("farmplan_catalog.service")
SEARCH_MODES = {0: "auto", 1: "auto", 2: "fulltext", 3: "fuzzy"}
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
CONTRIBUTION_STATUSES = ("private", "pending", "approved", "rejected", "withdrawn")
VERSION_STATUSES = ("building", "published", "failed", "retired")


def _error_payload(reason: str, message: str, path: str | None = None) -> str:
    details = [{"path": path, "code": reason}] if path else []
    return json.dumps({"reason": reason, "message": message, "details": details})


def _map_error(error: BaseException) -> tuple[grpc.StatusCode, str]:
    if isinstance(error, CatalogError):
        return error.status, _error_payload(error.reason, error.message or error.reason, error.path)
    if isinstance(error, auth.Unauthenticated):
        return grpc.StatusCode.UNAUTHENTICATED, _error_payload("unauthenticated", "A valid caller context is required.")
    if isinstance(error, auth.PermissionDenied):
        return grpc.StatusCode.PERMISSION_DENIED, _error_payload("permission_denied", str(error))
    if isinstance(error, InvalidPageToken):
        return grpc.StatusCode.INVALID_ARGUMENT, _error_payload("invalid_page_token", "The page token is invalid or expired.",
                                                                "page_token")
    if isinstance(error, (asyncio.TimeoutError, asyncpg.QueryCanceledError)):
        return grpc.StatusCode.DEADLINE_EXCEEDED, _error_payload("deadline_exceeded", "The request took too long.")
    if isinstance(error, asyncpg.SerializationError):
        return grpc.StatusCode.ABORTED, _error_payload("concurrent_update", "Concurrent update; retry the request.")
    if isinstance(error, (asyncpg.CannotConnectNowError, asyncpg.ConnectionDoesNotExistError, OSError,
                          asyncpg.TooManyConnectionsError)):
        return grpc.StatusCode.UNAVAILABLE, _error_payload("unavailable", "The catalog database is unavailable.")
    return grpc.StatusCode.INTERNAL, _error_payload("internal", "Internal catalog error.")


class CatalogService(CatalogReadMixin, catalog_pb2_grpc.CatalogServiceServicer):
    def __init__(self, pool, settings):
        self.pool = pool
        self.settings = settings
        self.tokens = PageTokenCodec(settings.page_token_secret, settings.page_token_ttl_seconds)
        self._active_uploads = 0

    # ----- infrastructure -----

    def _caller(self, context) -> auth.Caller:
        token = None
        for key, value in context.invocation_metadata() or ():
            if key == auth.METADATA_KEY:
                token = value
                break
        return auth.verify_caller(self.settings.internal_auth_secret, token)

    def _deadline(self, context) -> float:
        remaining = context.time_remaining()
        default = self.settings.default_deadline_seconds
        return default if remaining is None else max(0.01, min(remaining, default))

    @asynccontextmanager
    async def _read(self):
        """Consistent read-only snapshot for version resolution plus data reads."""
        async with self.pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                yield conn

    @asynccontextmanager
    async def _write(self):
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await lock_catalog(conn)
                yield conn

    def _page_size(self, requested: int, maximum: int | None = None, default: int | None = None) -> int:
        maximum = maximum or self.settings.max_page_size
        if requested < 0 or requested > maximum:
            raise InvalidArgument("page_size", "invalid_page_size", f"page_size must be between 1 and {maximum}.")
        return requested or default or self.settings.default_page_size

    def _decode(self, token: str, kind: str, binding: dict):
        return self.tokens.decode(token, kind, binding) if token else None

    # ----- plants -----

    def _view(self, value, default_full: bool) -> bool:
        if value == catalog_pb2.PLANT_VIEW_FULL:
            return True
        if value == catalog_pb2.PLANT_VIEW_BASIC:
            return False
        return default_full

    @staticmethod
    def _can_view_live(caller, row) -> bool:
        return (auth.is_owner(caller, row["owner_id"]) or caller.is_admin
                or (caller.is_moderator and row["visibility"] == "public"))

    async def _read_plant_rows(self, conn, caller, ids, version):
        """Only an omitted version permits authorized live user plants.

        Explicit versions (including `latest`) never fall back to mutable content.
        A mixed batch has no single version label; each item labels its own snapshot.
        """
        live = {}
        if not version:
            live = {r["plant_id"]: r for r in await db.fetch(conn, "plant_live_batch",
                f"SELECT {queries.LIVE_COLUMNS} FROM plant p WHERE p.plant_id = ANY($1::uuid[]) "
                "AND p.origin = 'user' AND p.lifecycle_status = 'active' "
                "AND (p.owner_id = $2 OR $3 OR ($4 AND p.visibility = 'public') "
                "OR (p.visibility = 'public' AND p.review_status = 'verified' AND EXISTS "
                "(SELECT 1 FROM plant_property_observation o WHERE o.plant_id = p.plant_id "
                "AND o.owner_id = $2 AND o.superseded_at IS NULL AND o.status IN ('private', 'pending'))))",
                ids, caller.user_id, caller.is_admin, caller.is_moderator)}
        snap = None
        try:
            snap = await queries.snapshot(conn, version)
        except NotFound:
            if version:
                raise
        rows = {r["plant_id"]: r for r in await queries.batch_gold(conn, snap, ids)} if snap else {}
        labels = {plant_id: snap.label for plant_id in rows}
        rows.update(live)
        labels.update({plant_id: "" for plant_id in live})
        if not version:
            await self._overlay_user_profiles(conn, caller, rows, labels, live)
        return rows, labels, snap

    async def _overlay_user_profiles(self, conn, caller, rows, labels, live):
        """Personalize user-plant reads without changing the shared head or Gold."""
        if caller.user_id is None:
            return
        user_ids = list(live)
        if not user_ids:
            return
        personal = {}
        for item in await db.fetch(conn, "user_profile_overlay",
                "SELECT DISTINCT ON (o.plant_id, o.property_code) o.plant_id, o.property_code, o.value, o.unit, "
                "o.observation_id, s.code AS source FROM plant_property_observation o "
                "JOIN data_source s ON s.source_id = o.source_id WHERE o.plant_id = ANY($1::uuid[]) "
                "AND o.owner_id = $2 AND o.superseded_at IS NULL AND o.status IN ('private', 'pending') "
                "ORDER BY o.plant_id, o.property_code, o.recorded_at DESC, o.observation_id DESC",
                user_ids, caller.user_id):
            personal.setdefault(item["plant_id"], {})[item["property_code"]] = {
                "value": item["value"], "unit": item["unit"], "source": item["source"],
                "observation_id": item["observation_id"], "alternatives": 0, "verified": False}
        for plant_id in user_ids:
            row = rows[plant_id]
            owns_live = plant_id in live and auth.is_owner(caller, row["owner_id"])
            overlay = personal.get(plant_id)
            if not owns_live and not overlay:
                continue
            document = (await resolver.load_owner_profile(conn, plant_id, caller.user_id)
                        if owns_live else dict(row["profile"] or {}))
            if overlay:
                document["properties"] = {**(document.get("properties") or {}), **overlay}
                document["unknown"] = [code for code in properties.PROPERTIES if code not in document["properties"]]
                document["sources"] = sorted({p["source"] for p in document["properties"].values()} |
                                             {n["source"] for n in document.get("names", []) if n.get("source")})
            rows[plant_id] = {**dict(row), "profile": document,
                             "profile_hash": hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest(),
                             "_private_overlay": overlay}
            labels[plant_id] = ""

    async def _plant(self, conn, caller, plant_id, version: str, full: bool):
        rows, labels, _ = await self._read_plant_rows(conn, caller, [plant_id], version)
        row = queries.require_found(rows.get(plant_id))
        overlay = row.get("_private_overlay")
        if not version and labels[plant_id]:
            overlay = (await queries.overlays(conn, caller.user_id, [plant_id])).get(plant_id)
        return convert.plant(row, full=full, version_label=labels[plant_id], caller=caller, overlay=overlay)

    async def CreatePlant(self, request, context):
        return await self._rpc("CreatePlant", context, self._create_plant, request)

    async def _create_plant(self, request, caller):
        auth.require_registered(caller)
        plant_visibility = writes.visibility(request.visibility)
        items = writes.parse_properties(request.properties, "properties")
        async with self._write() as conn:
            plant_id, _ = await writes.create_user_plant(
                conn, caller, request, plant_visibility, items,
                note=writes.text_field(request.note, "note", limit=2000),
                reference=writes.text_field(request.reference, "reference", limit=1000))
            live = await queries.get_live(conn, plant_id)
            return convert.plant(live, full=True, caller=caller)

    async def GetPlant(self, request, context):
        return await self._rpc("GetPlant", context, self._get_plant, request)

    async def _get_plant(self, request, caller):
        plant_id = queries.parse_uuid(request.id, "id")
        async with self._read() as conn:
            return await self._plant(conn, caller, plant_id, request.catalog_version, self._view(request.view, True))

    async def UpdatePlant(self, request, context):
        return await self._rpc("UpdatePlant", context, self._update_plant, request)

    async def _update_plant(self, request, caller):
        auth.require_registered(caller)
        plant_id = queries.parse_uuid(request.id, "id")
        changes = {}
        if request.HasField("scientific_name"):
            changes["scientific_name"] = writes.text_field(request.scientific_name, "scientific_name", required=True)
        for name, limit in (("common_name", 300), ("family", 120), ("genus", 120)):
            if request.HasField(name):
                changes[name] = writes.text_field(getattr(request, name), name, limit=limit)
        new_visibility = writes.visibility(request.visibility) if request.HasField("visibility") else None
        items = writes.parse_properties(request.set_properties, "set_properties")
        clear = writes.parse_codes(request.clear_properties, "clear_properties")
        if set(clear) & {i["code"] for i in items}:
            raise InvalidArgument("clear_properties", "conflicting_property")
        async with self._write() as conn:
            row = queries.require_found(await queries.get_live(conn, plant_id, lock=True))
            if row["origin"] != "user":
                raise FailedPrecondition("catalog plants are changed through contributions", reason="not_a_user_plant")
            writes.require_plant_owner(caller, row)
            writes.check_revision(row, request.expected_revision)
            await writes.update_user_plant(conn, caller, row, identity_changes=changes, set_items=items,
                                           clear_codes=clear, new_visibility=new_visibility,
                                           note=writes.text_field(request.note, "note", limit=2000))
            return convert.plant(await queries.get_live(conn, plant_id), full=True, caller=caller)

    async def DeletePlant(self, request, context):
        return await self._rpc("DeletePlant", context, self._delete_plant, request)

    async def _delete_plant(self, request, caller):
        auth.require_registered(caller)
        plant_id = queries.parse_uuid(request.id, "id")
        async with self._write() as conn:
            row = queries.require_found(await queries.get_live(conn, plant_id, lock=True))
            writes.require_plant_owner(caller, row)
            writes.check_revision(row, request.expected_revision)
            await writes.delete_plant(conn, caller, row)
        return catalog_pb2.DeletePlantResponse(deleted=True)

    async def ListPlants(self, request, context):
        return await self._rpc("ListPlants", context, self._list_plants, request)

    async def _list_plants(self, request, caller):
        size = self._page_size(request.page_size)
        order = request.order_by.strip() or "scientific_name"
        if order not in ("scientific_name", "-scientific_name"):
            raise InvalidArgument("order_by", "invalid_order_by")
        descending = order.startswith("-")
        full = self._view(request.view, False)
        if request.scope == catalog_pb2.PLANT_SCOPE_MINE:
            auth.require_registered(caller)
            if request.catalog_version:
                raise InvalidArgument("catalog_version", "unsupported_for_scope")
            if request.HasField("filter") and request.filter.ByteSize():
                raise InvalidArgument("filter", "unsupported_for_scope")
            binding = {"m": "plants.mine", "o": order, "scope": caller.scope()}
            after = self._decode(request.page_token, "plants", binding)
            async with self._read() as conn:
                rows = await queries.list_mine(conn, caller.user_id, descending=descending, after=after, limit=size + 1)
                total = None
                if request.include_total:
                    total = await db.fetchval(conn, "plant_mine_count", "SELECT count(*) FROM plant WHERE owner_id = $1 "
                                              "AND origin = 'user' AND lifecycle_status = 'active'", caller.user_id)
            page, more = rows[:size], len(rows) > size
            response = catalog_pb2.ListPlantsResponse(
                plants=[convert.plant(r, full=full, caller=caller) for r in page], has_more=more, page_size=size)
            if more:
                response.next_page_token = self.tokens.encode("plants", binding, [page[-1]["name_sort"], str(page[-1]["plant_id"])])
            if total is not None:
                response.total_count = total
            return response
        flt = queries.build_filter(request.filter if request.HasField("filter") else None)
        async with self._read() as conn:
            snap = await queries.snapshot(conn, request.catalog_version)
            binding = {"m": "plants.catalog", "v": snap.seq, "f": flt.canonical, "o": order, "scope": caller.scope()}
            after = self._decode(request.page_token, "plants", binding)
            rows = await queries.list_gold(conn, snap, flt, descending=descending, after=after, limit=size + 1)
            page, more = rows[:size], len(rows) > size
            overlay = (await queries.overlays(conn, caller.user_id, [r["plant_id"] for r in page])
                       if not request.catalog_version else {})
            total = await queries.count_gold(conn, snap, flt) if request.include_total else None
        response = catalog_pb2.ListPlantsResponse(
            plants=[convert.plant(r, full=full, version_label=snap.label, caller=caller, overlay=overlay.get(r["plant_id"]))
                    for r in page],
            catalog_version=snap.label, has_more=more, page_size=size)
        if more:
            response.next_page_token = self.tokens.encode("plants", binding, [page[-1]["name_sort"], str(page[-1]["plant_id"])])
        if total is not None:
            response.total_count = total
        return response

    async def SearchPlants(self, request, context):
        return await self._rpc("SearchPlants", context, self._search_plants, request)

    async def _search_plants(self, request, caller):
        size = self._page_size(request.page_size)
        mode = SEARCH_MODES.get(request.mode)
        if mode is None:
            raise InvalidArgument("mode", "invalid_mode")
        plan = queries.plan_search(request.query, mode)
        flt = queries.build_filter(request.filter if request.HasField("filter") else None)
        full = self._view(request.view, False)
        timer = Timer()
        async with self._read() as conn:
            snap = await queries.snapshot(conn, request.catalog_version)
            binding = {"m": "search", "v": snap.seq, "f": flt.canonical, "q": plan.query, "mode": mode,
                       "scope": caller.scope()}
            after = self._decode(request.page_token, "search", binding)
            if after is not None and (len(after) != 3 or not isinstance(after[1], str)):
                raise InvalidPageToken("position")
            sql, args = queries.search_sql(snap, flt, plan, after=after, limit=size + 1)
            rows = await db.fetch(conn, "gold_search", sql, *args)
            page, more = rows[:size], len(rows) > size
            overlay = (await queries.overlays(conn, caller.user_id, [r["plant_id"] for r in page])
                       if not request.catalog_version else {})
            total = None
            if request.include_total:
                count_sql, count_args = queries.search_sql(snap, flt, plan, after=None, limit=0, count_only=True)
                total = await db.fetchval(conn, "gold_search_count", count_sql, *count_args)
        SEARCH_LATENCY.labels(mode).observe(timer.elapsed)
        response = catalog_pb2.SearchPlantsResponse(
            results=[catalog_pb2.SearchResult(
                plant=convert.plant(r, full=full, version_label=snap.label, caller=caller,
                                    overlay=overlay.get(r["plant_id"])),
                score=float(r["score"]), match_type=r["match_type"]) for r in page],
            catalog_version=snap.label, has_more=more, page_size=size)
        if more:
            last = page[-1]
            response.next_page_token = self.tokens.encode("search", binding, [str(last["score"]), last["name_sort"],
                                                                               str(last["plant_id"])])
        if total is not None:
            response.total_count = total
        return response

    def _ids(self, values, path: str, limit: int) -> list[uuid.UUID]:
        if not values:
            raise InvalidArgument(path, "required")
        if len(values) > limit:
            raise InvalidArgument(path, "too_many_items", f"At most {limit} ids per request.")
        result = []
        for index, value in enumerate(values):
            plant_id = queries.parse_uuid(value, f"{path}[{index}]")
            if plant_id not in result:
                result.append(plant_id)
        return result

    async def BatchGetPlants(self, request, context):
        return await self._rpc("BatchGetPlants", context, self._batch_get_plants, request)

    async def _batch_get_plants(self, request, caller):
        ids = self._ids(request.ids, "ids", self.settings.max_batch_ids)
        full = self._view(request.view, False)
        async with self._read() as conn:
            rows, labels, snap = await self._read_plant_rows(conn, caller, ids, request.catalog_version)
            overlay = {}
            if not request.catalog_version:
                overlay = await queries.overlays(conn, caller.user_id, [i for i in rows if labels[i]])
        return catalog_pb2.BatchGetPlantsResponse(
            plants=[convert.plant(rows[i], full=full, version_label=labels[i], caller=caller,
                                              overlay=rows[i].get("_private_overlay") or overlay.get(i))
                    for i in ids if i in rows],
            missing_ids=[str(i) for i in ids if i not in rows],
            catalog_version=snap.label if snap and all(labels.values()) else "")

    # ----- properties and sources -----

    @staticmethod
    def _select(categories, codes):
        try:
            return properties.select(list(categories), list(codes))
        except ValueError:
            raise InvalidArgument("properties", "unknown_property_selector") from None

    async def GetPlantProperties(self, request, context):
        return await self._rpc("GetPlantProperties", context, self._get_plant_properties, request)

    async def _get_plant_properties(self, request, caller):
        plant_id = queries.parse_uuid(request.plant_id, "plant_id")
        selected = self._select(request.categories, request.properties)
        async with self._read() as conn:
            rows, labels, snap = await self._read_plant_rows(conn, caller, [plant_id], request.catalog_version)
            row = queries.require_found(rows.get(plant_id))
            if labels[plant_id]:
                observations = await db.fetch(conn, "obs_snapshot",
                    f"{OBSERVATION_SELECT} WHERE o.plant_id = $1 AND o.recorded_at <= $2 AND "
                    "(o.superseded_at IS NULL OR o.superseded_at > $2) AND o.status = 'active' "
                    "AND o.property_code = ANY($3::text[]) ORDER BY o.property_code, o.observation_id",
                    plant_id, snap.snapshot_at, [d.code for d in selected])
            else:
                owner_workflow = (row.get("owner_id") is not None and
                                  (row["visibility"] == "private" or row["review_status"] != "verified"))
                observations = await db.fetch(conn, "obs_live_owner",
                    f"{OBSERVATION_SELECT} WHERE o.plant_id = $1 AND o.superseded_at IS NULL "
                    "AND (o.status = 'active' OR (o.owner_id = $2 AND o.status IN ('private', 'pending')) "
                    "OR ($4 AND o.owner_id = $5 AND o.contribution_id IS NULL "
                    "AND o.status IN ('private', 'pending'))) AND o.property_code = ANY($3::text[]) "
                    "ORDER BY o.property_code, o.observation_id", plant_id, caller.user_id, [d.code for d in selected],
                    owner_workflow, row.get("owner_id"))
        values, unknown = convert.property_values(row["profile"], selected)
        chosen = {int(v.observation_id) for v in values if v.observation_id}
        return catalog_pb2.GetPlantPropertiesResponse(
            plant_id=str(plant_id), catalog_version=labels[plant_id], properties=values, unknown_properties=unknown,
            observations=[convert.observation(o, chosen) for o in observations])

    async def ListPlantProperties(self, request, context):
        return await self._rpc("ListPlantProperties", context, self._list_plant_properties, request)

    async def _list_plant_properties(self, request, caller):
        result = []
        for definition in self._select(request.categories, ()):
            message = catalog_pb2.PropertyDefinition(
                code=definition.code, category=definition.category, value_type=definition.value_type,
                unit=definition.unit or "", description=definition.description,
                allowed_values=list(definition.allowed_values), filterable=definition.filterable)
            if definition.min_value is not None:
                message.min_value = float(definition.min_value)
            if definition.max_value is not None:
                message.max_value = float(definition.max_value)
            result.append(message)
        return catalog_pb2.ListPlantPropertiesResponse(properties=result)

    async def _require_visible_plant(self, conn, caller, plant_id):
        live = await db.fetchrow(conn, "plant_visibility",
            "SELECT plant_id, origin, owner_id, visibility, review_status FROM plant WHERE plant_id = $1 "
            "AND lifecycle_status = 'active'", plant_id)
        if live is None:
            raise NotFound("plant not found")
        if live["origin"] == "user" and not (live["visibility"] == "public" and live["review_status"] == "verified"):
            if not self._can_view_live(caller, live):
                raise NotFound("plant not found")
        return live

    async def GetPlantPropertyHistory(self, request, context):
        return await self._rpc("GetPlantPropertyHistory", context, self._get_property_history, request)

    async def _get_property_history(self, request, caller):
        plant_id = queries.parse_uuid(request.plant_id, "plant_id")
        code = request.property.strip()
        if code and code not in properties.PROPERTIES:
            raise InvalidArgument("property", "unknown_property")
        source_codes = sorted({s.strip().lower() for s in request.sources if s.strip()})
        size = self._page_size(request.page_size)
        binding = {"m": "history", "plant": str(plant_id), "p": code, "s": source_codes, "scope": caller.scope()}
        after = self._decode(request.page_token, "history", binding)
        async with self._read() as conn:
            plant = await self._require_visible_plant(conn, caller, plant_id)
            rows = await db.fetch(conn, "obs_history",
                f"{OBSERVATION_SELECT} WHERE o.plant_id = $1 AND ($2 = '' OR o.property_code = $2) "
                "AND (cardinality($3::text[]) = 0 OR s.code = ANY($3::text[])) "
                "AND ((o.status = 'active' AND s.code <> 'user' AND (o.contribution_id IS NULL OR EXISTS "
                "     (SELECT 1 FROM plant_contribution c WHERE c.contribution_id = o.contribution_id "
                "      AND c.status = 'approved' AND c.visibility = 'public'))) OR o.owner_id = $4 OR $5 "
                "     OR ($6 AND (EXISTS (SELECT 1 FROM plant_contribution c "
                "         WHERE c.contribution_id = o.contribution_id AND c.visibility = 'public' "
                "         AND c.status IN ('pending', 'approved', 'rejected')) "
                "         OR (o.contribution_id IS NULL AND o.owner_id = $9 AND $10 "
                "             AND o.status = 'pending')))) "
                "AND ($7::bigint IS NULL OR o.observation_id < $7) ORDER BY o.observation_id DESC LIMIT $8",
                plant_id, code, source_codes, caller.user_id, caller.is_admin, caller.is_moderator,
                int(after[0]) if after else None, size + 1, plant["owner_id"], plant["visibility"] == "public")
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.GetPlantPropertyHistoryResponse(observations=[convert.observation(r) for r in page],
                                                               has_more=more)
        if more:
            response.next_page_token = self.tokens.encode("history", binding, [page[-1]["observation_id"]])
        return response

    async def GetPlantSources(self, request, context):
        return await self._rpc("GetPlantSources", context, self._get_plant_sources, request)

    async def _get_plant_sources(self, request, caller):
        plant_id = queries.parse_uuid(request.plant_id, "plant_id")
        async with self._read() as conn:
            await self._require_visible_plant(conn, caller, plant_id)
            counts = {r["source_id"]: r for r in await db.fetch(conn, "plant_sources_obs",
                "SELECT o.source_id, count(*) AS n, array_remove(array_agg(DISTINCT o.dataset_id), NULL) AS dataset_ids "
                "FROM plant_property_observation o WHERE o.plant_id = $1 AND o.superseded_at IS NULL "
                "AND o.status = 'active' GROUP BY o.source_id", plant_id)}
            refs = {}
            for r in await db.fetch(conn, "plant_sources_refs",
                    "SELECT e.source_id, s.code AS source, e.id_type, e.external_id, e.url, e.citation, e.license, "
                    "e.license_url, e.dataset_id FROM plant_external_id e JOIN data_source s ON s.source_id = e.source_id "
                    "WHERE e.plant_id = $1 ORDER BY e.id_type, e.external_id", plant_id):
                refs.setdefault(r["source_id"], []).append(r)
            name_sources = {r["source_id"] for r in await db.fetch(conn, "plant_sources_names",
                "SELECT DISTINCT source_id FROM plant_name WHERE plant_id = $1 AND status = 'active'", plant_id)}
            source_ids = sorted(set(counts) | set(refs) | name_sources, key=str)
            rows = await db.fetch(conn, "sources_get",
                "SELECT * FROM data_source WHERE source_id = ANY($1::uuid[]) ORDER BY priority DESC, code", source_ids)
        result = []
        for s in rows:
            count = counts.get(s["source_id"])
            dataset_ids = {str(d) for d in (count["dataset_ids"] if count else [])}
            dataset_ids |= {str(r["dataset_id"]) for r in refs.get(s["source_id"], []) if r["dataset_id"]}
            result.append(catalog_pb2.PlantSource(
                source=_data_source(s), observation_count=count["n"] if count else 0, dataset_ids=sorted(dataset_ids),
                references=[convert.reference(dict(r)) for r in refs.get(s["source_id"], [])]))
        return catalog_pb2.GetPlantSourcesResponse(plant_id=str(plant_id), sources=result)

    # ----- versions -----

    async def GetCatalogVersion(self, request, context):
        return await self._rpc("GetCatalogVersion", context, self._get_version, request)

    async def _get_version(self, request, caller):
        async with self._read() as conn:
            row = await versioning.resolve_version(conn, request.version, allow_unpublished=caller.is_admin)
            latest = await versioning.latest(conn)
        return convert.version(row, latest["seq"] if latest else None)

    async def GetLatestCatalogVersion(self, request, context):
        return await self._rpc("GetLatestCatalogVersion", context, self._get_latest_version, request)

    async def _get_latest_version(self, request, caller):
        async with self._read() as conn:
            row = await versioning.latest(conn)
        if row is None:
            raise NotFound("no published catalog version")
        return convert.version(row, row["seq"])

    async def ListCatalogVersions(self, request, context):
        return await self._rpc("ListCatalogVersions", context, self._list_versions, request)

    async def _list_versions(self, request, caller):
        statuses = sorted(set(request.statuses)) or ["published"]
        if any(s not in VERSION_STATUSES for s in statuses):
            raise InvalidArgument("statuses", "invalid_status")
        if statuses != ["published"]:
            auth.require_admin(caller)
        size = self._page_size(request.page_size)
        binding = {"m": "versions", "s": statuses}
        after = self._decode(request.page_token, "versions", binding)
        async with self._read() as conn:
            rows = await db.fetch(conn, "version_list",
                f"SELECT {versioning.VERSION_COLUMNS} FROM catalog_version WHERE status = ANY($1::text[]) "
                "AND ($2::bigint IS NULL OR seq < $2) ORDER BY seq DESC LIMIT $3",
                statuses, int(after[0]) if after else None, size + 1)
            latest = await versioning.latest(conn)
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.ListCatalogVersionsResponse(
            versions=[convert.version(r, latest["seq"] if latest else None) for r in page], has_more=more)
        if more:
            response.next_page_token = self.tokens.encode("versions", binding, [page[-1]["seq"]])
        return response

    # ----- datasets and jobs (administrators) -----

    async def RegisterDataset(self, request, context):
        return await self._rpc("RegisterDataset", context, self._register_dataset, request)

    async def _register_dataset(self, request, caller):
        auth.require_admin(caller)
        async with self._write() as conn:
            row = await datasets.register(
                conn, source=request.source.strip(), adapter=request.adapter.strip(), name=request.name,
                version_label=request.version_label.strip(), files=[{
                    "role": f.role, "path": f.path, **({"sha256": f.sha256} if f.sha256 else {}),
                    **({"size_bytes": f.size_bytes} if f.HasField("size_bytes") else {})} for f in request.files],
                license=request.license or None, license_url=request.license_url or None,
                attribution=request.attribution or None, redistribution_allowed=request.redistribution_allowed,
                registered_by=caller.user_id)
        log(logger, logging.INFO, "dataset_registered", dataset_id=str(row["dataset_id"]), source=row["source"])
        return convert.dataset(row)

    async def ListDatasets(self, request, context):
        return await self._rpc("ListDatasets", context, self._list_datasets, request)

    async def _list_datasets(self, request, caller):
        auth.require_admin(caller)
        size = self._page_size(request.page_size)
        source = request.source.strip().lower()
        binding = {"m": "datasets", "source": source}
        after = self._decode(request.page_token, "datasets", binding)
        async with self._read() as conn:
            rows = await db.fetch(conn, "dataset_list",
                f"SELECT {datasets.DATASET_COLUMNS} FROM dataset d JOIN data_source s ON s.source_id = d.source_id "
                "WHERE ($1 = '' OR s.code = $1) AND ($2::timestamptz IS NULL OR (d.registered_at, d.dataset_id) < ($2, $3::uuid)) "
                "ORDER BY d.registered_at DESC, d.dataset_id DESC LIMIT $4",
                source, datetime.fromisoformat(after[0]) if after else None, after[1] if after else None, size + 1)
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.ListDatasetsResponse(datasets=[convert.dataset(r) for r in page], has_more=more)
        if more:
            response.next_page_token = self.tokens.encode("datasets", binding,
                [page[-1]["registered_at"].isoformat(), str(page[-1]["dataset_id"])])
        return response

    async def _job_message(self, conn, row):
        label = ""
        if row["catalog_version_id"] is not None:
            label = await db.fetchval(conn, "version_label",
                "SELECT label FROM catalog_version WHERE catalog_version_id = $1", row["catalog_version_id"]) or ""
        counts = await db.fetch(conn, "job_issue_counts",
            "SELECT CASE WHEN stage = 'reference_review' THEN 'reference_review' "
            "WHEN stage = 'license_exclusion' THEN 'license_exclusion' "
            "WHEN starts_with(reason_code, 'value_') THEN 'value_rejection' ELSE 'record_error' END AS category, "
            "count(*) AS count FROM catalog_job_failure WHERE job_id = $1 GROUP BY 1", row["job_id"])
        return convert.job(row, label, {r["category"]: r["count"] for r in counts})

    async def StartDatasetImport(self, request, context):
        return await self._rpc("StartDatasetImport", context, self._start_import, request)

    async def _start_import(self, request, caller):
        auth.require_admin(caller)
        dataset_id = queries.parse_uuid(request.dataset_id, "dataset_id")
        async with self._write() as conn:
            dataset = await datasets.get(conn, dataset_id)
            if dataset["status"] == "retired":
                raise FailedPrecondition("dataset is retired", reason="dataset_retired")
            if request.reprocess and dataset["status"] not in ("validated", "imported"):
                raise FailedPrecondition("reprocessing requires stored raw records", reason="dataset_not_imported")
            row = await jobs.enqueue(conn, "reprocess" if request.reprocess else "import", dataset_id,
                                     {"skip_publish": request.skip_publish}, requested_by=caller.user_id)
            log(logger, logging.INFO, "job_enqueued", job_id=str(row["job_id"]), kind=row["kind"])
            return await self._job_message(conn, row)

    async def _get_job(self, request, caller, kinds):
        auth.require_admin(caller)
        job_id = queries.parse_uuid(request.job_id, "job_id")
        async with self._read() as conn:
            row = await jobs.get(conn, job_id)
            if row["kind"] not in kinds:
                raise NotFound("job not found")
            return await self._job_message(conn, row)

    async def ListJobFailures(self, request, context):
        return await self._rpc("ListJobFailures", context, self._list_job_failures, request)

    async def _list_job_failures(self, request, caller):
        auth.require_admin(caller)
        job_id = queries.parse_uuid(request.job_id, "job_id")
        size = self._page_size(request.page_size)
        binding = {"job": str(job_id)}
        after = self._decode(request.page_token, "job_failures", binding)
        async with self._read() as conn:
            await jobs.get(conn, job_id)
            rows = await db.fetch(conn, "job_failures_page",
                "SELECT failure_id, stage, external_id, reason_code FROM catalog_job_failure "
                "WHERE job_id = $1 AND failure_id > $2 ORDER BY failure_id LIMIT $3",
                job_id, int(after[0]) if after else 0, size + 1)
        page, more = rows[:size], len(rows) > size
        # Stored legacy messages may contain source values. Public diagnostics expose
        # only fixed category guidance, identifiers and machine-readable reason codes.
        messages = {"license_exclusion": "Dataset excluded: redistribution is not allowed; no shared catalog writes or publication.",
                    "record_error": "Record skipped; inspect the original Bronze record for correction.",
                    "value_rejection": "Invalid value omitted; the remaining record can still be imported.",
                    "reference_review": "Reference retained in quarantine; human review required, not an identity key."}
        response = catalog_pb2.ListJobFailuresResponse(has_more=more, failures=[
            catalog_pb2.JobFailure(id=r["failure_id"], stage=r["stage"], external_id=r["external_id"] or "",
                reason=r["reason_code"], category=convert.failure_category(r["stage"], r["reason_code"]),
                message=messages[convert.failure_category(r["stage"], r["reason_code"])]) for r in page])
        if more:
            response.next_page_token = self.tokens.encode("job_failures", binding, [page[-1]["failure_id"]])
        return response

    async def GetImportStatus(self, request, context):
        return await self._rpc("GetImportStatus", context, self._get_job, request, ("import", "reprocess"))

    async def GetReindexStatus(self, request, context):
        return await self._rpc("GetReindexStatus", context, self._get_job, request, ("reindex",))

    async def ListDatasetImports(self, request, context):
        return await self._rpc("ListDatasetImports", context, self._list_jobs, request)

    async def _list_jobs(self, request, caller):
        auth.require_admin(caller)
        size = self._page_size(request.page_size)
        statuses = sorted(set(request.statuses))
        if any(s not in JOB_STATUSES for s in statuses):
            raise InvalidArgument("statuses", "invalid_status")
        kind = request.kind.strip()
        if kind and kind not in ("import", "reprocess", "reindex"):
            raise InvalidArgument("kind", "invalid_kind")
        kinds = [kind] if kind else ["import", "reprocess"]
        dataset_id = queries.parse_uuid(request.dataset_id, "dataset_id") if request.dataset_id else None
        binding = {"m": "jobs", "d": str(dataset_id or ""), "s": statuses, "k": kinds}
        after = self._decode(request.page_token, "jobs", binding)
        async with self._read() as conn:
            rows = await db.fetch(conn, "job_list",
                f"SELECT {jobs.READ_COLUMNS} FROM catalog_job WHERE kind = ANY($1::text[]) "
                "AND ($2::uuid IS NULL OR dataset_id = $2) AND (cardinality($3::text[]) = 0 OR status = ANY($3::text[])) "
                "AND ($4::timestamptz IS NULL OR (created_at, job_id) < ($4, $5::uuid)) "
                "ORDER BY created_at DESC, job_id DESC LIMIT $6",
                kinds, dataset_id, statuses, datetime.fromisoformat(after[0]) if after else None,
                after[1] if after else None, size + 1)
            page, more = rows[:size], len(rows) > size
            messages = [await self._job_message(conn, r) for r in page]
        response = catalog_pb2.ListJobsResponse(jobs=messages, has_more=more)
        if more:
            response.next_page_token = self.tokens.encode("jobs", binding,
                [page[-1]["created_at"].isoformat(), str(page[-1]["job_id"])])
        return response

    async def CancelDatasetImport(self, request, context):
        return await self._rpc("CancelDatasetImport", context, self._cancel_job, request)

    async def _cancel_job(self, request, caller):
        auth.require_admin(caller)
        job_id = queries.parse_uuid(request.job_id, "job_id")
        async with self._write() as conn:
            row = await jobs.request_cancel(conn, job_id)
            log(logger, logging.INFO, "job_cancel_requested", job_id=str(job_id))
            return await self._job_message(conn, row)

    async def StartReindex(self, request, context):
        return await self._rpc("StartReindex", context, self._start_reindex, request)

    async def _start_reindex(self, request, caller):
        auth.require_admin(caller)
        mode = request.mode.strip() or "search"
        if mode not in ("search", "full"):
            raise InvalidArgument("mode", "invalid_mode")
        async with self._write() as conn:
            row = await jobs.enqueue(conn, "reindex", None, {"mode": mode, "skip_publish": request.skip_publish},
                                     requested_by=caller.user_id)
            return await self._job_message(conn, row)

    # ----- import setup and uploads -----

    async def ListDataSources(self, request, context):
        return await self._rpc("ListDataSources", context, self._list_data_sources, request)

    async def _list_data_sources(self, request, caller):
        auth.require_admin(caller)
        async with self._read() as conn:
            rows = await db.fetch(conn, "data_source_summary",
                "SELECT s.code, s.name, s.kind, s.priority, s.license, s.license_url, s.attribution, s.homepage_url, "
                "s.redistribution_allowed, (SELECT count(*) FROM dataset d WHERE d.source_id = s.source_id) AS dataset_count, "
                "l.dataset_id AS latest_dataset_id, l.status AS latest_status, l.registered_at AS latest_registered_at "
                "FROM data_source s LEFT JOIN LATERAL (SELECT d.dataset_id, d.status, d.registered_at FROM dataset d "
                "WHERE d.source_id = s.source_id ORDER BY d.registered_at DESC, d.dataset_id DESC LIMIT 1) l ON true "
                "ORDER BY s.priority DESC, s.code")
        return catalog_pb2.ListDataSourcesResponse(
            sources=[catalog_pb2.DataSourceSummary(
                source=_data_source(r), dataset_count=r["dataset_count"],
                latest_dataset_id=str(r["latest_dataset_id"] or ""), latest_dataset_status=r["latest_status"] or "",
                latest_registered_at=convert.ts(r["latest_registered_at"])) for r in rows],
            adapters=[catalog_pb2.DatasetAdapterInfo(name=name, roles=list(adapter.roles),
                                                     file_format=uploads.ADAPTER_FORMATS.get(name, ""))
                      for name, adapter in sorted(ADAPTERS.items())])

    async def UploadDatasetFile(self, request_iterator, context):
        remaining = context.time_remaining()
        limit = self.settings.upload_timeout_seconds
        timeout = limit if remaining is None else max(0.01, min(remaining, limit))
        return await self._rpc("UploadDatasetFile", context, self._upload_dataset_file, request_iterator,
                               timeout=timeout)

    async def _upload_dataset_file(self, request_iterator, caller):
        auth.require_admin(caller)
        if self.settings.upload_root is None:
            raise FailedPrecondition("dataset uploads are not configured", reason="uploads_disabled")
        if self._active_uploads >= self.settings.upload_max_concurrent:
            raise ResourceExhausted("too many concurrent uploads; retry later", reason="upload_busy")
        self._active_uploads += 1
        writer = None
        try:
            iterator = request_iterator.__aiter__()
            try:
                first = await iterator.__anext__()
            except StopAsyncIteration:
                raise InvalidArgument("header", "header_required", "The first message must carry the header.") from None
            if first.WhichOneof("part") != "header":
                raise InvalidArgument("header", "header_required", "The first message must carry the header.")
            header = first.header
            writer = uploads.UploadWriter(
                self.settings.upload_root, adapter=header.adapter, role=header.role, file_name=header.file_name,
                declared_size=header.size_bytes if header.HasField("size_bytes") else None,
                max_bytes=self.settings.upload_max_bytes)
            await self._upload_io(writer.open)
            async for message in iterator:
                if message.WhichOneof("part") != "chunk":
                    raise InvalidArgument("header", "duplicate_header", "Only the first message may carry the header.")
                await self._upload_io(writer.write, message.chunk)
            result = await self._upload_io(writer.commit)
        except BaseException:
            if writer is not None:
                await asyncio.shield(asyncio.to_thread(writer.discard))
            raise
        finally:
            self._active_uploads -= 1
        log(logger, logging.INFO, "dataset_file_uploaded", upload_id=result.upload_id, adapter=result.adapter,
            role=result.role, size_bytes=result.size_bytes)
        return catalog_pb2.DatasetUpload(upload_id=result.upload_id, adapter=result.adapter, role=result.role,
                                         path=result.path, sha256=result.sha256, size_bytes=result.size_bytes,
                                         file_name=result.file_name)

    @staticmethod
    async def _upload_io(function, *args):
        """Run blocking file work off the event loop; storage faults are not database outages."""
        try:
            return await asyncio.to_thread(function, *args)
        except OSError as error:
            if error.errno == 28:  # ENOSPC
                raise ResourceExhausted("not enough free storage for this upload", reason="insufficient_storage") from None
            raise FailedPrecondition("the upload could not be stored", reason="upload_storage_failed") from None

    # ----- contributions -----

    async def CreateContribution(self, request, context):
        return await self._rpc("CreateContribution", context, self._create_contribution, request)

    async def _create_contribution(self, request, caller):
        auth.require_registered(caller)
        payload_type = request.WhichOneof("payload")
        if payload_type is None:
            raise InvalidArgument("payload", "required")
        contribution_visibility = writes.visibility(request.visibility)
        kind = request.kind.strip()
        async with self._write() as conn:
            if payload_type == "site":
                if kind not in ("", "site_data") or request.plant_id:
                    raise InvalidArgument("kind", "invalid_kind")
                contribution_id = await writes.create_site(conn, caller, request.site, contribution_visibility)
            else:
                kind = kind or ("add_property" if request.plant_id else "new_plant")
                if kind == "new_plant":
                    if request.plant_id:
                        raise InvalidArgument("plant_id", "not_allowed_for_new_plant")
                    items = writes.parse_properties(request.plant.properties, "plant.properties")
                    _, contribution_id = await writes.create_user_plant(
                        conn, caller, request.plant, contribution_visibility, items, contribution_kind="new_plant",
                        note=writes.text_field(request.plant.note, "plant.note", limit=2000),
                        reference=writes.text_field(request.plant.reference, "plant.reference", limit=1000))
                elif kind in ("add_property", "correction"):
                    plant_id = queries.parse_uuid(request.plant_id, "plant_id")
                    plant_row = queries.require_found(await queries.get_live(conn, plant_id))
                    if plant_row["origin"] == "user":
                        if auth.is_owner(caller, plant_row["owner_id"]):
                            raise InvalidArgument("plant_id", "own_plant", "Edit your own plants with UpdatePlant.")
                        if not (plant_row["visibility"] == "public" and plant_row["review_status"] == "verified"):
                            raise NotFound("plant not found")
                    contribution_id = await writes.create_plant_data(conn, caller, kind, plant_row, request.plant,
                                                                     contribution_visibility)
                else:
                    raise InvalidArgument("kind", "invalid_kind")
            return convert.contribution(await writes.get_contribution(conn, contribution_id))

    async def GetContribution(self, request, context):
        return await self._rpc("GetContribution", context, self._get_contribution, request)

    async def _get_contribution(self, request, caller):
        contribution_id = queries.parse_uuid(request.id, "id")
        async with self._read() as conn:
            row = await writes.get_contribution(conn, contribution_id)
        if not writes.can_view_contribution(caller, row):
            raise NotFound("contribution not found")
        return convert.contribution(row)

    async def _locked_contribution(self, conn, contribution_id):
        # Plant edits acquire the plant first, then its review. Use the same order
        # here so concurrent owner edits and moderation cannot deadlock.
        initial = await writes.get_contribution(conn, contribution_id)
        plant_row = await queries.get_live(conn, initial["plant_id"], lock=True) if initial["plant_id"] else None
        row = await writes.get_contribution(conn, contribution_id, lock=True)
        return row, plant_row

    async def UpdateContribution(self, request, context):
        return await self._rpc("UpdateContribution", context, self._update_contribution, request)

    async def _update_contribution(self, request, caller):
        auth.require_registered(caller)
        contribution_id = queries.parse_uuid(request.id, "id")
        new_visibility = writes.visibility(request.visibility) if request.HasField("visibility") else None
        payload_type = request.WhichOneof("payload")
        async with self._write() as conn:
            row, plant_row = await self._locked_contribution(conn, contribution_id)
            if not auth.is_owner(caller, row["owner_id"]):
                raise NotFound("contribution not found") if not writes.can_view_contribution(caller, row) \
                    else PermissionDeniedError("only the contributor can edit a contribution")
            if row["status"] not in ("private", "pending"):
                raise FailedPrecondition(f"a {row['status']} contribution cannot be edited", reason="contribution_closed")
            writes.check_revision(row, request.expected_revision)
            if payload_type is not None and payload_type != row["type"]:
                raise InvalidArgument("payload", "type_mismatch")
            if row["type"] == "site":
                await writes.update_site(conn, row, request.site if payload_type else None, new_visibility)
            else:
                if writes.is_plant_level(row, plant_row):
                    target = new_visibility or row["visibility"]
                    message = request.plant if payload_type else None
                    payload = dict(row["payload"])
                    changes, items, clear = {}, [], []
                    if message is not None:
                        items = writes.parse_properties(message.properties, "plant.properties")
                        payload = writes.payload_from_plant_message(message, items)
                        changes = {k: payload[k] for k in ("common_name", "family", "genus")}
                        if payload["scientific_name"]:
                            changes["scientific_name"] = payload["scientific_name"]
                        clear = [c for c in properties.PROPERTIES if c not in {i["code"] for i in items}]
                    await writes.update_user_plant(conn, caller, plant_row, identity_changes=changes, set_items=items,
                                                   clear_codes=clear, new_visibility=target, contribution_row=row,
                                                   note=payload.get("note"), reference=payload.get("reference"))
                else:
                    await writes.update_plant_data(conn, row, request.plant if payload_type else None, new_visibility)
                    if row["plant_id"] is not None:
                        await writes.flag_and_resolve(conn, row["plant_id"])
            return convert.contribution(await writes.get_contribution(conn, contribution_id))

    async def DeleteContribution(self, request, context):
        return await self._rpc("DeleteContribution", context, self._delete_contribution, request)

    async def _delete_contribution(self, request, caller):
        auth.require_registered(caller)
        contribution_id = queries.parse_uuid(request.id, "id")
        async with self._write() as conn:
            row, plant_row = await self._locked_contribution(conn, contribution_id)
            if not (auth.is_owner(caller, row["owner_id"]) or caller.is_admin):
                raise NotFound("contribution not found")
            if row["status"] in ("approved", "withdrawn"):
                raise FailedPrecondition(f"a {row['status']} contribution cannot be withdrawn", reason="contribution_closed")
            await writes.withdraw(conn, row, plant_row)
        return catalog_pb2.DeleteContributionResponse(deleted=True)

    async def ListContributions(self, request, context):
        return await self._rpc("ListContributions", context, self._list_contributions, request)

    async def _list_contributions(self, request, caller):
        scope = request.scope.strip() or "mine"
        kind = request.type.strip()
        if kind not in ("", "plant", "site"):
            raise InvalidArgument("type", "invalid_type")
        statuses = sorted(set(request.statuses))
        if any(s not in CONTRIBUTION_STATUSES for s in statuses):
            raise InvalidArgument("statuses", "invalid_status")
        plant_id = queries.parse_uuid(request.plant_id, "plant_id") if request.plant_id else None
        if kind == "site" and plant_id is not None:
            raise InvalidArgument("plant_id", "not_allowed_for_site")
        if scope == "mine":
            auth.require_registered(caller)
            condition, args = "c.owner_id = $1", [caller.user_id]
        elif scope == "public":
            condition, args = "c.status = 'approved' AND c.visibility = 'public'", []
        elif scope == "review_queue":
            auth.require_moderator(caller)
            statuses = statuses or ["pending"]
            if any(s not in ("pending", "approved", "rejected") for s in statuses):
                raise InvalidArgument("statuses", "invalid_status")
            condition, args = "TRUE", []
        else:
            raise InvalidArgument("scope", "invalid_scope")
        size = self._page_size(request.page_size)
        binding = {"m": "contributions", "scope": scope, "t": kind, "s": statuses, "p": str(plant_id or ""),
                   "caller": caller.scope()}
        after = self._decode(request.page_token, "contributions", binding)
        parts = []
        if kind in ("", "plant"):
            parts.append(writes.PLANT_CONTRIBUTION_SELECT)
        if kind in ("", "site") and plant_id is None:
            parts.append(writes.SITE_CONTRIBUTION_SELECT)
        n = len(args)
        sql = (f"SELECT * FROM ({' UNION ALL '.join(parts)}) c WHERE {condition} "
               f"AND (cardinality(${n + 1}::text[]) = 0 OR c.status = ANY(${n + 1}::text[])) "
               f"AND (${n + 2}::uuid IS NULL OR c.plant_id = ${n + 2}) "
               f"AND (${n + 3}::timestamptz IS NULL OR (c.created_at, c.contribution_id) < (${n + 3}, ${n + 4}::uuid)) "
               f"ORDER BY c.created_at DESC, c.contribution_id DESC LIMIT ${n + 5}")
        args += [statuses, plant_id, datetime.fromisoformat(after[0]) if after else None,
                 after[1] if after else None, size + 1]
        async with self._read() as conn:
            rows = await db.fetch(conn, "contribution_list", sql, *args)
        page, more = rows[:size], len(rows) > size
        response = catalog_pb2.ListContributionsResponse(contributions=[convert.contribution(r) for r in page],
                                                         has_more=more)
        if more:
            response.next_page_token = self.tokens.encode("contributions", binding,
                [page[-1]["created_at"].isoformat(), str(page[-1]["contribution_id"])])
        return response

    async def ReviewContribution(self, request, context):
        return await self._rpc("ReviewContribution", context, self._review_contribution, request)

    async def _review_contribution(self, request, caller):
        auth.require_moderator(caller)
        contribution_id = queries.parse_uuid(request.id, "id")
        decision = request.decision.strip().lower()
        if decision not in ("approve", "reject"):
            raise InvalidArgument("decision", "invalid_decision")
        note = writes.text_field(request.note, "note", limit=2000)
        async with self._write() as conn:
            row, plant_row = await self._locked_contribution(conn, contribution_id)
            if row["status"] != "pending":
                raise FailedPrecondition(f"a {row['status']} contribution cannot be reviewed", reason="not_pending")
            if auth.is_owner(caller, row["owner_id"]) and not caller.is_admin:
                raise PermissionDeniedError("moderators cannot review their own contributions")
            if request.expected_revision <= 0:
                raise InvalidArgument("expected_revision", "review_revision_required",
                                      "Review the current contribution revision before submitting a decision.")
            writes.check_revision(row, request.expected_revision)
            if row["plant_id"] and plant_row is None:
                raise FailedPrecondition("the target plant is no longer active", reason="plant_not_active")
            await writes.review(conn, caller, row, plant_row, decision, note)
            log(logger, logging.INFO, "contribution_reviewed", contribution_id=str(contribution_id), decision=decision)
            return convert.contribution(await writes.get_contribution(conn, contribution_id))

    # ----- planning integration -----

    async def GetPlantProfile(self, request, context):
        return await self._rpc("GetPlantProfile", context, self._get_profile, request)

    async def _get_profile(self, request, caller):
        plant_id = queries.parse_uuid(request.plant_id, "plant_id")
        selected = self._select(request.categories, request.properties)
        async with self._read() as conn:
            rows, labels, _ = await self._read_plant_rows(conn, caller, [plant_id], request.catalog_version)
            row = queries.require_found(rows.get(plant_id))
        return convert.profile(row, labels[plant_id], selected)

    async def BatchGetPlantProfiles(self, request, context):
        return await self._rpc("BatchGetPlantProfiles", context, self._batch_profiles, request)

    async def _batch_profiles(self, request, caller):
        ids = self._ids(request.plant_ids, "plant_ids", self.settings.max_planning_batch_size)
        selected = self._select(request.categories, request.properties)
        async with self._read() as conn:
            rows, labels, snap = await self._read_plant_rows(conn, caller, ids, request.catalog_version)
        return catalog_pb2.BatchGetPlantProfilesResponse(
            profiles=[convert.profile(rows[i], labels[i], selected) for i in ids if i in rows],
            missing_ids=[str(i) for i in ids if i not in rows],
            catalog_version=snap.label if snap and all(labels.values()) else "")

    async def StreamPlantProfiles(self, request, context):
        method, timer, code = "StreamPlantProfiles", Timer(), grpc.StatusCode.OK
        failure = None
        try:
            self._caller(context)
            size = self._page_size(request.batch_size, self.settings.max_planning_batch_size,
                                   self.settings.planning_batch_size)
            selected = self._select(request.categories, request.properties)
            flt = queries.build_filter(request.filter if request.HasField("filter") else None)
            after = queries.parse_uuid(request.start_after_id, "start_after_id") if request.start_after_id else None
            async with self._read() as conn:
                snap = await queries.snapshot(conn, request.catalog_version)
            # Pin to the resolved sequence: later batches must not move to a newer version.
            snap = queries.Snapshot(seq=snap.seq, label=snap.label, is_latest=False, snapshot_at=snap.snapshot_at)
            while True:
                async with self.pool.acquire() as conn:
                    rows = await asyncio.wait_for(queries.stream_gold(conn, snap, flt, after, size),
                                                  self.settings.default_deadline_seconds)
                for row in rows:
                    yield convert.profile(row, snap.label, selected)
                if len(rows) < size:
                    break
                after = rows[-1]["plant_id"]
        except asyncio.CancelledError:
            code = grpc.StatusCode.CANCELLED
            raise
        except Exception as error:  # noqa: BLE001 - mapped to a status below
            code, failure = self._report(method, error)
        finally:
            GRPC_REQUESTS.labels(method, code.name).inc()
            GRPC_LATENCY.labels(method, code.name).observe(timer.elapsed)
        if failure is not None:
            await context.abort(code, failure)

    # ----- dispatch -----

    def _report(self, method: str, error: BaseException):
        code, details = _map_error(error)
        if code == grpc.StatusCode.INTERNAL:
            logger.exception("rpc_failed", extra={"fields": {"method": method}})
        elif code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
            log(logger, logging.WARNING, "rpc_degraded", method=method, code=code.name, error=type(error).__name__)
        return code, details

    async def _rpc(self, method: str, context, handler, request, *extra, timeout: float | None = None):
        timer, code, failure = Timer(), grpc.StatusCode.OK, None
        try:
            caller = self._caller(context)
            return await asyncio.wait_for(handler(request, caller, *extra), timeout or self._deadline(context))
        except asyncio.CancelledError:
            code = grpc.StatusCode.CANCELLED
            raise
        except Exception as error:  # noqa: BLE001 - mapped to a status below
            code, failure = self._report(method, error)
        finally:
            GRPC_REQUESTS.labels(method, code.name).inc()
            GRPC_LATENCY.labels(method, code.name).observe(timer.elapsed)
        await context.abort(code, failure)


OBSERVATION_SELECT = (
    "SELECT o.observation_id, o.property_code, o.value, o.unit, o.original, o.quality, o.status, o.revision, "
    "o.valid_from, o.valid_to, o.recorded_at, o.superseded_at, o.dataset_id, o.contribution_id, o.external_id, "
    "o.owner_id, s.code AS source FROM plant_property_observation o JOIN data_source s ON s.source_id = o.source_id")


def _data_source(row) -> catalog_pb2.DataSource:
    return catalog_pb2.DataSource(code=row["code"], name=row["name"], kind=row["kind"], priority=row["priority"],
                                  license=row["license"] or "", license_url=row["license_url"] or "",
                                  attribution=row["attribution"] or "", homepage_url=row["homepage_url"] or "",
                                  redistribution_allowed=row["redistribution_allowed"])
