"""Catalog REST transport (`/api/v1/catalog/...`) over the Catalog gRPC contract.

The Gateway authenticates the user through Identity, enforces the module switch and
forwards a signed caller context; the Catalog Service performs all domain
authorization (owner, moderator, administrator). JSON uses camelCase. Lists return
`{"data": [...], "pagination": {"pageSize", "nextPageToken", "hasMore", "totalCount"?},
"catalogVersion"}` with opaque cursor tokens.
"""
import asyncio
import json
import os
from typing import Annotated, Literal, Union

from fastapi import Depends, HTTPException, Query, Request, Response
from google.protobuf.json_format import MessageToDict
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from farmplan_gateway.catalog_rate_limit import CatalogRateLimiter, enforce_anonymous_catalog_limit

TAG = "catalog"
PREFIX = "/api/v1/catalog"
INT64_FIELDS = {"totalCount", "sequence", "plantCount", "changedCount", "removedCount", "observationCount", "sizeBytes",
                "recordsRead", "recordsWritten", "recordsUnchanged", "recordsFailed", "recordsTotal",
                "recordsStaged", "valuesRejected", "recordsPrepared", "recordsCommitted", "recordsExcluded", "datasetsExcluded", "recordErrors", "referenceReviews",
                "stratumCount", "hardinessZoneCount", "heightKnownCount", "caloriesKnownCount", "knownCount",
                "unknownCount", "usableCount", "incompleteCount", "addedCount", "provenanceOnlyCount", "datasetCount"}
VALUE_FIELDS = ("number", "text", "boolean", "texts", "integers")
PropertyScalar = Union[bool, float, int, str, list[str], list[int]]
# Uploads are streamed to Catalog in bounded gRPC messages (below its receive limit).
UPLOAD_CHUNK_BYTES = 1024 * 1024
UPLOAD_TIMEOUT_SECONDS = float(os.environ.get("CATALOG_UPLOAD_TIMEOUT_SECONDS", "3600"))
# A stalled client fails the upload instead of holding a worker thread indefinitely.
UPLOAD_IDLE_SECONDS = 120.0


# ----- request models -----

class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PropertyInput(Model):
    code: str = Field(min_length=1, max_length=80)
    value: PropertyScalar
    unit: str = Field(default="", max_length=20)


class PlantCreate(Model):
    scientificName: str = Field(min_length=1, max_length=300)
    commonName: str = Field(default="", max_length=300)
    family: str = Field(default="", max_length=120)
    genus: str = Field(default="", max_length=120)
    rank: str = Field(default="", max_length=40)
    visibility: Literal["private", "public"] = "private"
    properties: list[PropertyInput] = Field(default_factory=list, max_length=100)
    note: str = Field(default="", max_length=2000)
    reference: str = Field(default="", max_length=1000)


class PlantUpdate(Model):
    scientificName: str | None = Field(default=None, min_length=1, max_length=300)
    commonName: str | None = Field(default=None, max_length=300)
    family: str | None = Field(default=None, max_length=120)
    genus: str | None = Field(default=None, max_length=120)
    visibility: Literal["private", "public"] | None = None
    setProperties: list[PropertyInput] = Field(default_factory=list, max_length=100)
    clearProperties: list[str] = Field(default_factory=list, max_length=100)
    expectedRevision: int = Field(default=0, ge=0)
    note: str = Field(default="", max_length=2000)


class BatchGet(Model):
    ids: list[str] = Field(min_length=1, max_length=5000)
    version: str = Field(default="", max_length=64)
    view: Literal["basic", "full"] = "basic"
    categories: list[str] = Field(default_factory=list, max_length=20)
    properties: list[str] = Field(default_factory=list, max_length=200)


class DatasetFileInput(Model):
    role: str = Field(min_length=1, max_length=32)
    path: str = Field(min_length=1, max_length=500)
    sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    sizeBytes: int | None = Field(default=None, ge=0, le=9223372036854775807, strict=True)


class DatasetRegister(Model):
    source: str = Field(min_length=1, max_length=40)
    adapter: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=200)
    versionLabel: str = Field(min_length=1, max_length=64)
    files: list[DatasetFileInput] = Field(min_length=1, max_length=10)
    license: str = Field(default="", max_length=1000)
    licenseUrl: str = Field(default="", max_length=1000)
    attribution: str = Field(default="", max_length=1000)
    redistributionAllowed: bool = False


class ImportStart(Model):
    reprocess: bool = False
    skipPublish: bool = False


class ReindexStart(Model):
    mode: Literal["search", "full"] = "search"
    skipPublish: bool = False


class PlantContribution(Model):
    scientificName: str = Field(default="", max_length=300)
    commonName: str = Field(default="", max_length=300)
    family: str = Field(default="", max_length=120)
    genus: str = Field(default="", max_length=120)
    properties: list[PropertyInput] = Field(default_factory=list, max_length=100)
    note: str = Field(default="", max_length=2000)
    reference: str = Field(default="", max_length=1000)


class SiteContribution(Model):
    fieldName: str = Field(min_length=1, max_length=120)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    soilType: str = Field(default="", max_length=120)
    filePath: str = Field(default="", max_length=520, description="Opaque storage reference such as media:<id>.")


class ContributionCreate(Model):
    kind: Literal["", "new_plant", "add_property", "correction", "site_data"] = ""
    plantId: str = Field(default="", max_length=64)
    visibility: Literal["private", "public"] = "private"
    plant: PlantContribution | None = None
    site: SiteContribution | None = None


class ContributionUpdate(Model):
    expectedRevision: int = Field(default=0, ge=0)
    visibility: Literal["private", "public"] | None = None
    plant: PlantContribution | None = None
    site: SiteContribution | None = None


class ContributionReview(Model):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=2000)
    expectedRevision: int = Field(gt=0, le=2147483647, strict=True)


# ----- response helpers -----

def _normalize(value, key=None):
    if isinstance(value, dict):
        result = {k: _normalize(v, k) for k, v in value.items()}
        if "code" in result and "category" in result and "known" in result:
            # PropertyValue: expose one `value` field in addition to the typed oneof.
            for field in VALUE_FIELDS:
                if field in result:
                    raw = result[field]
                    result["value"] = raw.get("values", []) if isinstance(raw, dict) else raw
                    break
            else:
                result["value"] = None
        if key == "recordCounts":
            result = {k: int(v) for k, v in result.items()}
        return result
    if isinstance(value, list):
        return [_normalize(v, key) for v in value]
    if key in INT64_FIELDS and isinstance(value, str):
        return int(value)
    return value


def to_json(message) -> dict:
    return _normalize(MessageToDict(message, always_print_fields_with_no_presence=True))


def page(items, response, *, version: bool = True) -> dict:
    pagination = {"pageSize": getattr(response, "page_size", 0) or len(items),
                  "nextPageToken": response.next_page_token, "hasMore": response.has_more}
    if response.DESCRIPTOR.fields_by_name.get("total_count") is not None and response.HasField("total_count"):
        pagination["totalCount"] = response.total_count
    body = {"data": items, "pagination": pagination}
    if version:
        body["catalogVersion"] = response.catalog_version
    return body


# ----- registration -----

def register(app, deps):
    pb = deps.catalog_pb2
    app.state.catalog_rate_limiter = CatalogRateLimiter()

    def authorize(user):
        deps.require_module("catalog", user.account_type)
        return user

    async def caller(user=Depends(deps.current_user)):
        return authorize(user)

    async def reader(request: Request, user=Depends(deps.optional_user)):
        """Authorize published reads before applying the anonymous, per-process quota."""
        user = authorize(user)
        enforce_anonymous_catalog_limit(request, user)
        return user

    async def call(method: str, request, user, timeout: float = 30):
        try:
            return await run_in_threadpool(getattr(deps.catalog_client, method), request, timeout=timeout,
                                           metadata=deps.caller_context.metadata_for(deps.INTERNAL_AUTH_SECRET, user))
        except deps.grpc.RpcError as error:
            raise_catalog_error(deps, error)

    def property_input(item: PropertyInput):
        message = pb.PropertyInput(code=item.code, unit=item.unit)
        value = item.value
        if isinstance(value, bool):
            message.boolean = value
        elif isinstance(value, (int, float)):
            message.number = float(value)
        elif isinstance(value, str):
            message.text = value
        elif all(isinstance(v, int) and not isinstance(v, bool) for v in value) and value:
            message.integers.values.extend(value)
        else:
            message.texts.values.extend(str(v) for v in value)
        return message

    def plant_filter(family, genus, rank, source, origin, native_region, has_property, missing_property, range_, value):
        flt = pb.PlantFilter(families=family, genera=genus, ranks=rank, sources=source, origins=origin,
                             native_region_codes=native_region, has_properties=has_property,
                             missing_properties=missing_property)
        for index, spec in enumerate(range_):
            parts = spec.split(":")
            if len(parts) != 3 or not parts[0]:
                raise validation(f"range[{index}]", "Use property:min:max, e.g. max_height_cm:100:500.")
            item = pb.RangeFilter(property=parts[0])
            try:
                if parts[1]:
                    item.min = float(parts[1])
                if parts[2]:
                    item.max = float(parts[2])
            except ValueError:
                raise validation(f"range[{index}]", "Range bounds must be numbers.") from None
            flt.ranges.append(item)
        for index, spec in enumerate(value):
            code, _, options = spec.partition(":")
            if not code or not options:
                raise validation(f"value[{index}]", "Use property:a|b, e.g. edible:true.")
            flt.values.append(pb.ValueFilter(property=code, any_of=options.split("|")))
        return flt

    def view(value: str):
        return {"basic": pb.PLANT_VIEW_BASIC, "full": pb.PLANT_VIEW_FULL}.get(value, pb.PLANT_VIEW_UNSPECIFIED)

    Ids = Annotated[list[str], Query(max_length=50)]
    Ranges = Annotated[list[str], Query(alias="range", max_length=50)]
    Props = Annotated[list[str], Query(alias="property", max_length=200)]

    # ----- published read models -----

    async def catalog_overview(user=Depends(reader), version: str = Query("", max_length=64)):
        """Published Catalog totals, deterministic summaries and frozen source metadata."""
        return to_json(await call("GetCatalogOverview", pb.GetCatalogOverviewRequest(catalog_version=version), user))

    async def catalog_filter_options(user=Depends(reader), version: str = Query("", max_length=64),
                                     facet: str = Query("family", min_length=1, max_length=80),
                                     pageSize: int = Query(0, ge=0, le=1000),
                                     pageToken: str = Query("", max_length=2048)):
        """Dataset-wide distinct facet options, independent of plant search and filters."""
        response = await call("GetCatalogFilterOptions", pb.GetCatalogFilterOptionsRequest(
            catalog_version=version, facet=facet, page_size=pageSize, page_token=pageToken), user)
        return {**page([to_json(option) for option in response.options], response), "facet": response.facet}

    async def catalog_completeness(user=Depends(reader), version: str = Query("", max_length=64)):
        """Published data availability; planning groups do not imply scientific suitability."""
        return to_json(await call("GetCatalogCompleteness", pb.GetCatalogCompletenessRequest(catalog_version=version), user))

    async def lookup_external_id(user=Depends(reader), source: str = Query(min_length=1, max_length=200),
                                 idType: str = Query(min_length=1, max_length=80),
                                 externalId: str = Query(min_length=1, max_length=500),
                                 version: str = Query("", max_length=64), pageSize: int = Query(0, ge=0, le=1000),
                                 pageToken: str = Query("", max_length=2048),
                                 view_: Literal["basic", "full"] = Query("basic", alias="view")):
        """Exact source/type/ID lookup; returns every ambiguous match across keyset pages."""
        response = await call("LookupPlantsByExternalId", pb.LookupPlantsByExternalIdRequest(
            source=source, id_type=idType, external_id=externalId, catalog_version=version,
            page_size=pageSize, page_token=pageToken, view=view(view_)), user)
        return page([to_json(plant) for plant in response.plants], response)

    async def catalog_version_diff(user=Depends(reader), fromVersion: str = Query(min_length=1, max_length=64),
                                   toVersion: str = Query(min_length=1, max_length=64),
                                   pageSize: int = Query(0, ge=0, le=1000),
                                   pageToken: str = Query("", max_length=2048)):
        """Diff two published snapshots; bounded key lists only, including provenance-only changes."""
        response = await call("GetCatalogVersionDiff", pb.GetCatalogVersionDiffRequest(
            from_version=fromVersion, to_version=toVersion, page_size=pageSize, page_token=pageToken), user)
        return {**page([to_json(entry) for entry in response.entries], response, version=False),
                "fromVersion": to_json(response.from_version), "toVersion": to_json(response.to_version),
                "addedCount": response.added_count, "removedCount": response.removed_count,
                "changedCount": response.changed_count, "provenanceOnlyCount": response.provenance_only_count}

    # ----- plants -----

    async def list_plants(user=Depends(reader), pageSize: int = Query(0, ge=0, le=1000), pageToken: str = Query("", max_length=2048),
                          version: str = Query("", max_length=64), orderBy: str = Query("scientific_name", max_length=40),
                          view_: Literal["basic", "full"] = Query("basic", alias="view"), includeTotal: bool = False,
                          scope: Literal["catalog", "mine"] = "catalog", family: Ids = [], genus: Ids = [], rank: Ids = [],
                          source: Ids = [], origin: Ids = [], nativeRegion: Ids = [], hasProperty: Ids = [],
                          missingProperty: Ids = [], range_: Ranges = [],
                          value: Ids = []):
        """List plants with keyset pagination. Filters: `range=code:min:max`, `value=code:a|b`."""
        request = pb.ListPlantsRequest(page_size=pageSize, page_token=pageToken, catalog_version=version, order_by=orderBy,
                                       view=view(view_), include_total=includeTotal,
                                       scope=pb.PLANT_SCOPE_MINE if scope == "mine" else pb.PLANT_SCOPE_CATALOG)
        flt = plant_filter(family, genus, rank, source, origin, nativeRegion, hasProperty, missingProperty, range_, value)
        if flt.ByteSize():
            request.filter.CopyFrom(flt)
        response = await call("ListPlants", request, user)
        return page([to_json(p) for p in response.plants], response)

    async def search_plants(user=Depends(reader), q: str = Query(min_length=2, max_length=200),
                            mode: Literal["auto", "fulltext", "fuzzy"] = "auto", pageSize: int = Query(0, ge=0, le=1000),
                            pageToken: str = Query("", max_length=2048), version: str = Query("", max_length=64),
                            view_: Literal["basic", "full"] = Query("basic", alias="view"), includeTotal: bool = False,
                            family: Ids = [], genus: Ids = [], rank: Ids = [], source: Ids = [], origin: Ids = [],
                            nativeRegion: Ids = [], hasProperty: Ids = [], missingProperty: Ids = [],
                            range_: Ranges = [], value: Ids = []):
        """Search names (exact, prefix, full-text and typo-tolerant trigram) with keyset pagination."""
        modes = {"auto": pb.SEARCH_MODE_AUTO, "fulltext": pb.SEARCH_MODE_FULLTEXT, "fuzzy": pb.SEARCH_MODE_FUZZY}
        request = pb.SearchPlantsRequest(query=q, mode=modes[mode], page_size=pageSize, page_token=pageToken,
                                         catalog_version=version, view=view(view_), include_total=includeTotal)
        flt = plant_filter(family, genus, rank, source, origin, nativeRegion, hasProperty, missingProperty, range_, value)
        if flt.ByteSize():
            request.filter.CopyFrom(flt)
        response = await call("SearchPlants", request, user)
        return page([{**to_json(r.plant), "score": r.score, "matchType": r.match_type} for r in response.results], response)

    async def create_plant(body: PlantCreate, user=Depends(caller)):
        response = await call("CreatePlant", pb.CreatePlantRequest(
            scientific_name=body.scientificName, common_name=body.commonName, family=body.family, genus=body.genus,
            rank=body.rank, visibility=body.visibility, properties=[property_input(p) for p in body.properties],
            note=body.note, reference=body.reference), user)
        return to_json(response)

    async def batch_get(body: BatchGet, user=Depends(reader)):
        response = await call("BatchGetPlants", pb.BatchGetPlantsRequest(ids=body.ids, catalog_version=body.version,
                                                                         view=view(body.view)), user)
        return {"data": [to_json(p) for p in response.plants], "missingIds": list(response.missing_ids),
                "catalogVersion": response.catalog_version}

    async def get_plant(plant_id: str, user=Depends(reader), version: str = Query("", max_length=64),
                        view_: Literal["basic", "full"] = Query("full", alias="view")):
        return to_json(await call("GetPlant", pb.GetPlantRequest(id=plant_id, catalog_version=version, view=view(view_)), user))

    async def update_plant(plant_id: str, body: PlantUpdate, user=Depends(caller)):
        request = pb.UpdatePlantRequest(id=plant_id, expected_revision=body.expectedRevision, note=body.note,
                                        set_properties=[property_input(p) for p in body.setProperties],
                                        clear_properties=body.clearProperties)
        for field, attribute in (("scientificName", "scientific_name"), ("commonName", "common_name"),
                                 ("family", "family"), ("genus", "genus"), ("visibility", "visibility")):
            if field in body.model_fields_set and getattr(body, field) is not None:
                setattr(request, attribute, getattr(body, field))
        return to_json(await call("UpdatePlant", request, user))

    async def delete_plant(plant_id: str, user=Depends(caller), expectedRevision: int = Query(0, ge=0)):
        await call("DeletePlant", pb.DeletePlantRequest(id=plant_id, expected_revision=expectedRevision), user)
        return Response(status_code=204)

    async def plant_properties(plant_id: str, user=Depends(reader), version: str = Query("", max_length=64),
                               category: Ids = [], property_: Props = []):
        response = await call("GetPlantProperties", pb.GetPlantPropertiesRequest(
            plant_id=plant_id, catalog_version=version, categories=category, properties=property_), user)
        return to_json(response)

    async def property_history(plant_id: str, user=Depends(reader), property_: str = Query("", alias="property", max_length=80),
                               source: Ids = [], pageSize: int = Query(0, ge=0, le=1000),
                               pageToken: str = Query("", max_length=2048)):
        response = await call("GetPlantPropertyHistory", pb.GetPlantPropertyHistoryRequest(
            plant_id=plant_id, property=property_, sources=source, page_size=pageSize, page_token=pageToken), user)
        return page([to_json(o) for o in response.observations], response, version=False)

    async def plant_sources(plant_id: str, user=Depends(reader)):
        return to_json(await call("GetPlantSources", pb.GetPlantSourcesRequest(plant_id=plant_id), user))

    async def list_properties(user=Depends(reader), category: Ids = []):
        response = await call("ListPlantProperties", pb.ListPlantPropertiesRequest(categories=category), user)
        return {"data": [to_json(p) for p in response.properties]}

    # ----- versions -----

    async def list_versions(user=Depends(reader), status: Ids = [], pageSize: int = Query(0, ge=0, le=1000),
                            pageToken: str = Query("", max_length=2048)):
        response = await call("ListCatalogVersions", pb.ListCatalogVersionsRequest(
            statuses=status, page_size=pageSize, page_token=pageToken), user)
        return page([to_json(v) for v in response.versions], response, version=False)

    async def latest_version(user=Depends(reader)):
        return to_json(await call("GetLatestCatalogVersion", pb.GetLatestCatalogVersionRequest(), user))

    async def get_version(version: str, user=Depends(reader)):
        return to_json(await call("GetCatalogVersion", pb.GetCatalogVersionRequest(version=version), user))

    # ----- datasets and jobs (administrators) -----

    async def register_dataset(body: DatasetRegister, user=Depends(caller)):
        response = await call("RegisterDataset", pb.RegisterDatasetRequest(
            source=body.source, adapter=body.adapter, name=body.name, version_label=body.versionLabel,
            files=[pb.DatasetFile(role=f.role, path=f.path, sha256=f.sha256 or "",
                                  **({"size_bytes": f.sizeBytes} if f.sizeBytes is not None else {}))
                   for f in body.files], license=body.license,
            license_url=body.licenseUrl, attribution=body.attribution,
            redistribution_allowed=body.redistributionAllowed), user)
        return to_json(response)

    async def list_datasets(user=Depends(caller), source: str = Query("", max_length=40),
                            pageSize: int = Query(0, ge=0, le=1000), pageToken: str = Query("", max_length=2048)):
        response = await call("ListDatasets", pb.ListDatasetsRequest(source=source, page_size=pageSize,
                                                                     page_token=pageToken), user)
        return page([to_json(d) for d in response.datasets], response, version=False)

    async def start_import(dataset_id: str, body: ImportStart, user=Depends(caller)):
        return to_json(await call("StartDatasetImport", pb.StartDatasetImportRequest(
            dataset_id=dataset_id, reprocess=body.reprocess, skip_publish=body.skipPublish), user))

    async def list_imports(user=Depends(caller), datasetId: str = Query("", max_length=64), status: Ids = [],
                           kind: Literal["", "import", "reprocess", "reindex"] = "",
                           pageSize: int = Query(0, ge=0, le=1000), pageToken: str = Query("", max_length=2048)):
        response = await call("ListDatasetImports", pb.ListJobsRequest(
            dataset_id=datasetId, statuses=status, kind=kind, page_size=pageSize, page_token=pageToken), user)
        return page([to_json(j) for j in response.jobs], response, version=False)

    async def get_import(job_id: str, user=Depends(caller)):
        return to_json(await call("GetImportStatus", pb.GetJobRequest(job_id=job_id), user))

    async def job_failures(job_id: str, user=Depends(caller),
                           pageSize: int = Query(0, ge=0, le=1000), pageToken: str = Query("", max_length=2048)):
        response = await call("ListJobFailures", pb.ListJobFailuresRequest(
            job_id=job_id, page_size=pageSize, page_token=pageToken), user)
        return page([to_json(f) for f in response.failures], response, version=False)

    async def cancel_import(job_id: str, user=Depends(caller)):
        return to_json(await call("CancelDatasetImport", pb.CancelJobRequest(job_id=job_id), user))

    async def start_reindex(body: ReindexStart, user=Depends(caller)):
        return to_json(await call("StartReindex", pb.StartReindexRequest(mode=body.mode, skip_publish=body.skipPublish), user))

    async def get_reindex(job_id: str, user=Depends(caller)):
        return to_json(await call("GetReindexStatus", pb.GetJobRequest(job_id=job_id), user))

    async def list_data_sources(user=Depends(caller)):
        response = await call("ListDataSources", pb.ListDataSourcesRequest(), user)
        body = to_json(response)
        return {"data": body.get("sources", []), "adapters": body.get("adapters", [])}

    async def upload_dataset_file(request: Request, user=Depends(caller),
                                  adapter: str = Query(min_length=1, max_length=40),
                                  role: str = Query(min_length=1, max_length=32),
                                  fileName: str = Query("", max_length=255)):
        """Stream one dataset file (raw request body) into the Catalog upload area."""
        header = pb.UploadDatasetFileHeader(adapter=adapter, role=role, file_name=fileName)
        length = request.headers.get("content-length")
        if length is not None:
            if not length.isdigit():
                raise validation("Content-Length", "Content-Length must be a non-negative integer.")
            header.size_bytes = int(length)
        loop = asyncio.get_running_loop()
        body = request.stream().__aiter__()

        def messages():
            # Consumed on a gRPC thread; each body chunk is awaited on the request's event loop.
            yield pb.UploadDatasetFileRequest(header=header)
            buffer = bytearray()
            while True:
                try:
                    data = asyncio.run_coroutine_threadsafe(body.__anext__(), loop).result(UPLOAD_IDLE_SECONDS)
                except StopAsyncIteration:
                    break
                buffer += data
                while len(buffer) >= UPLOAD_CHUNK_BYTES:
                    yield pb.UploadDatasetFileRequest(chunk=bytes(buffer[:UPLOAD_CHUNK_BYTES]))
                    del buffer[:UPLOAD_CHUNK_BYTES]
            if buffer:
                yield pb.UploadDatasetFileRequest(chunk=bytes(buffer))

        return to_json(await call("UploadDatasetFile", messages(), user, timeout=UPLOAD_TIMEOUT_SECONDS))

    # ----- contributions -----

    def plant_payload(body: PlantContribution):
        return pb.PlantContributionPayload(
            scientific_name=body.scientificName, common_name=body.commonName, family=body.family, genus=body.genus,
            properties=[property_input(p) for p in body.properties], note=body.note, reference=body.reference)

    def site_payload(body: SiteContribution):
        message = pb.SiteContributionPayload(field_name=body.fieldName, soil_type=body.soilType, file_path=body.filePath)
        if (body.latitude is None) != (body.longitude is None):
            raise validation("site.latitude", "Latitude and longitude must be given together.")
        if body.latitude is not None:
            message.latitude, message.longitude = body.latitude, body.longitude
        return message

    def one_payload(body):
        if (body.plant is None) == (body.site is None):
            raise validation("plant", "Provide exactly one of plant or site.")

    async def create_contribution(body: ContributionCreate, user=Depends(caller)):
        one_payload(body)
        request = pb.CreateContributionRequest(kind=body.kind, plant_id=body.plantId, visibility=body.visibility)
        if body.plant is not None:
            request.plant.CopyFrom(plant_payload(body.plant))
        else:
            request.site.CopyFrom(site_payload(body.site))
        return to_json(await call("CreateContribution", request, user))

    async def list_contributions(user=Depends(reader), scope: Literal["mine", "public", "review_queue"] = "mine",
                                 type_: Literal["", "plant", "site"] = Query("", alias="type"), status: Ids = [],
                                 plantId: str = Query("", max_length=64), pageSize: int = Query(0, ge=0, le=1000),
                                 pageToken: str = Query("", max_length=2048)):
        response = await call("ListContributions", pb.ListContributionsRequest(
            scope=scope, type=type_, statuses=status, plant_id=plantId, page_size=pageSize, page_token=pageToken), user)
        return page([to_json(c) for c in response.contributions], response, version=False)

    async def get_contribution(contribution_id: str, user=Depends(reader)):
        return to_json(await call("GetContribution", pb.GetContributionRequest(id=contribution_id), user))

    async def update_contribution(contribution_id: str, body: ContributionUpdate, user=Depends(caller)):
        if body.plant is not None and body.site is not None:
            raise validation("plant", "Provide at most one of plant or site.")
        request = pb.UpdateContributionRequest(id=contribution_id, expected_revision=body.expectedRevision)
        if body.visibility is not None:
            request.visibility = body.visibility
        if body.plant is not None:
            request.plant.CopyFrom(plant_payload(body.plant))
        elif body.site is not None:
            request.site.CopyFrom(site_payload(body.site))
        return to_json(await call("UpdateContribution", request, user))

    async def delete_contribution(contribution_id: str, user=Depends(caller)):
        await call("DeleteContribution", pb.DeleteContributionRequest(id=contribution_id), user)
        return Response(status_code=204)

    async def review_contribution(contribution_id: str, body: ContributionReview, user=Depends(caller)):
        return to_json(await call("ReviewContribution", pb.ReviewContributionRequest(
            id=contribution_id, decision=body.decision, note=body.note, expected_revision=body.expectedRevision), user))

    # ----- planning profiles -----

    async def get_profile(plant_id: str, user=Depends(reader), version: str = Query("", max_length=64),
                          category: Ids = [], property_: Props = []):
        return to_json(await call("GetPlantProfile", pb.GetPlantProfileRequest(
            plant_id=plant_id, catalog_version=version, categories=category, properties=property_), user))

    async def batch_profiles(body: BatchGet, user=Depends(reader)):
        response = await call("BatchGetPlantProfiles", pb.BatchGetPlantProfilesRequest(
            plant_ids=body.ids, catalog_version=body.version, categories=body.categories, properties=body.properties),
            user, timeout=60)
        return {"data": [to_json(p) for p in response.profiles], "missingIds": list(response.missing_ids),
                "catalogVersion": response.catalog_version}

    routes = [
        ("/overview", catalog_overview, "GET", 200), ("/filter-options", catalog_filter_options, "GET", 200),
        ("/completeness", catalog_completeness, "GET", 200),
        ("/plants/lookup", lookup_external_id, "GET", 200),
        ("/plants", list_plants, "GET", 200), ("/plants", create_plant, "POST", 201),
        ("/plants/search", search_plants, "GET", 200), ("/plants/batch-get", batch_get, "POST", 200),
        ("/plants/{plant_id}", get_plant, "GET", 200), ("/plants/{plant_id}", update_plant, "PATCH", 200),
        ("/plants/{plant_id}", delete_plant, "DELETE", 204),
        ("/plants/{plant_id}/properties", plant_properties, "GET", 200),
        ("/plants/{plant_id}/properties/history", property_history, "GET", 200),
        ("/plants/{plant_id}/sources", plant_sources, "GET", 200),
        ("/properties", list_properties, "GET", 200),
        ("/versions", list_versions, "GET", 200), ("/versions/latest", latest_version, "GET", 200),
        ("/versions/diff", catalog_version_diff, "GET", 200),
        ("/versions/{version}", get_version, "GET", 200),
        ("/datasets", register_dataset, "POST", 201), ("/datasets", list_datasets, "GET", 200),
        ("/datasets/{dataset_id}/imports", start_import, "POST", 202),
        ("/imports", list_imports, "GET", 200), ("/imports/{job_id}", get_import, "GET", 200),
        ("/imports/{job_id}/failures", job_failures, "GET", 200),
        ("/imports/{job_id}/cancel", cancel_import, "POST", 200),
        ("/data-sources", list_data_sources, "GET", 200), ("/uploads", upload_dataset_file, "PUT", 201),
        ("/reindex", start_reindex, "POST", 202), ("/reindex/{job_id}", get_reindex, "GET", 200),
        ("/contributions", create_contribution, "POST", 201), ("/contributions", list_contributions, "GET", 200),
        ("/contributions/{contribution_id}", get_contribution, "GET", 200),
        ("/contributions/{contribution_id}", update_contribution, "PATCH", 200),
        ("/contributions/{contribution_id}", delete_contribution, "DELETE", 204),
        ("/contributions/{contribution_id}/review", review_contribution, "POST", 200),
        ("/profiles/batch-get", batch_profiles, "POST", 200), ("/profiles/{plant_id}", get_profile, "GET", 200),
    ]
    for path, endpoint, method, status_code in routes:
        app.add_api_route(PREFIX + path, endpoint, methods=[method], status_code=status_code, tags=[TAG],
                          summary=(endpoint.__doc__ or endpoint.__name__.replace("_", " ").capitalize()).split("\n")[0])


def validation(path: str, message: str) -> HTTPException:
    return HTTPException(422, detail={"validation_details": [{"path": path, "code": "invalid_value", "message": message}]})


def raise_catalog_error(deps, error):
    """Map Catalog gRPC status + JSON detail to the Gateway error envelope."""
    grpc = deps.grpc
    code = error.code()
    try:
        payload = json.loads(error.details() or "{}")
    except (TypeError, ValueError):
        payload = {}
    reason = payload.get("reason") if isinstance(payload, dict) else None
    details = []
    for item in (payload.get("details") or []) if isinstance(payload, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("code"), str):
            details.append({"path": item["path"], "code": item["code"], "message": "Invalid value."})
    if code == grpc.StatusCode.INVALID_ARGUMENT:
        if reason == "invalid_page_token":
            raise HTTPException(400, detail={"validation_details": details}) from error
        raise HTTPException(422, detail={"validation_details": details or [
            {"path": "", "code": reason or "invalid_value", "message": "Invalid value."}]}) from error
    mapping = {
        grpc.StatusCode.NOT_FOUND: 404, grpc.StatusCode.ALREADY_EXISTS: 409, grpc.StatusCode.FAILED_PRECONDITION: 409,
        grpc.StatusCode.ABORTED: 409, grpc.StatusCode.PERMISSION_DENIED: 403,
        # The Gateway signs every call; a rejected caller context is a server-side fault.
        grpc.StatusCode.UNAUTHENTICATED: 502, grpc.StatusCode.UNAVAILABLE: 503, grpc.StatusCode.DEADLINE_EXCEEDED: 504,
        grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
    }
    status_code = mapping.get(code, 502)
    conflict = [{"path": "", "code": reason, "message": "Conflict."}] if status_code == 409 and reason else []
    raise HTTPException(status_code, detail={"validation_details": conflict} if conflict else "Catalog request failed.") \
        from error
