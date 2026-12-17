"""Catalog REST transport: caller context, request mapping, error envelope, OpenAPI.

`test_end_to_end_*` runs the real Catalog gRPC server over PostgreSQL when
CATALOG_TEST_DATABASE_URL is set (and the catalog dependencies are installed).
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import threading
from pathlib import Path

import grpc
import pytest
from fastapi.testclient import TestClient

from catalog.v1 import catalog_pb2
from farmplan_gateway import caller_context, main as gateway
from identity.v1 import identity_pb2

USER_ID = "9a62eedd-7c33-4c4b-b9dc-99b4c7b7e8d4"
HEADERS = {"Authorization": "Bearer test"}
ROOT = Path(__file__).resolve().parents[3]


class Error(grpc.RpcError):
    def __init__(self, code, details=""):
        self._code, self._details = code, details

    def code(self):
        return self._code

    def details(self):
        return self._details


class Identity:
    def __init__(self):
        self.account, self.role = "user", "user"

    def GetUser(self, request, timeout=None):
        return identity_pb2.UserProfile(user_id=USER_ID, account_type=self.account, role=self.role,
                                        email="synthetic@example.test", display_name="Synthetic")


class FakeCatalog:
    def __init__(self):
        self.calls, self.responses, self.error = [], {}, None

    def __getattr__(self, method):
        def handler(request, timeout=None, metadata=None):
            self.calls.append((method, request, dict(metadata or ())))
            if self.error is not None:
                raise self.error
            return self.responses.get(method) or getattr(catalog_pb2, _response_type(method))()
        return handler


def _response_type(method):
    service = catalog_pb2.DESCRIPTOR.services_by_name["CatalogService"]
    return service.methods_by_name[method].output_type.name


@pytest.fixture
def setup(monkeypatch):
    identity, catalog = Identity(), FakeCatalog()
    monkeypatch.setattr(gateway, "identity_client", identity)
    monkeypatch.setattr(gateway, "catalog_client", catalog)
    return TestClient(gateway.app), identity, catalog


def _claims(token):
    version, body, signature = token.split(".")
    expected = base64.urlsafe_b64encode(hmac.new(gateway.INTERNAL_AUTH_SECRET, f"v1.{body}".encode(),
                                                 hashlib.sha256).digest()).rstrip(b"=").decode()
    assert version == "v1" and hmac.compare_digest(signature, expected)
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


@pytest.mark.parametrize("size", [None, 0, 123])
def test_dataset_registration_preserves_expected_file_metadata(setup, size):
    client, identity, catalog = setup
    identity.role = "admin"
    entry = {"role": "records", "path": "approved/plants.csv", "sha256": "a" * 64}
    if size is not None:
        entry["sizeBytes"] = size
    response = client.post("/api/v1/catalog/datasets", headers=HEADERS, json={
        "source": "official", "adapter": "treeline", "name": "Authorized fixture", "versionLabel": "v1",
        "files": [entry]})
    assert response.status_code == 201
    sent = catalog.calls[-1][1].files[0]
    assert sent.sha256 == "a" * 64
    assert sent.HasField("size_bytes") == (size is not None)
    if size is not None:
        assert sent.size_bytes == size


@pytest.mark.parametrize("metadata", [{"sha256": "wrong"}, {"sizeBytes": -1}, {"sizeBytes": True}])
def test_dataset_metadata_is_validated_at_http_boundary(setup, metadata):
    client, identity, catalog = setup
    identity.role = "admin"
    response = client.post("/api/v1/catalog/datasets", headers=HEADERS, json={
        "source": "official", "adapter": "treeline", "name": "Fixture", "versionLabel": "v1",
        "files": [{"role": "records", "path": "plants.csv", **metadata}]})
    assert response.status_code == 422
    assert not catalog.calls


@pytest.mark.parametrize("body", [{"decision": "approve"}, {"decision": "approve", "expectedRevision": 0},
                                  {"decision": "approve", "expectedRevision": -1}])
def test_review_requires_a_positive_observed_revision(setup, body):
    client, identity, catalog = setup
    identity.role = "moderator"
    response = client.post("/api/v1/catalog/contributions/example/review", headers=HEADERS, json=body)
    assert response.status_code == 422
    assert not catalog.calls


def test_requests_carry_a_signed_short_lived_caller_context(setup):
    client, identity, catalog = setup
    identity.role = "moderator"
    assert client.get("/api/v1/catalog/plants", headers=HEADERS).status_code == 200
    claims = _claims(catalog.calls[-1][2][caller_context.METADATA_KEY])
    assert claims["sub"] == USER_ID and claims["typ"] == "user" and claims["role"] == "moderator"
    assert claims["aud"] == "farmplan-internal" and claims["svc"] == "api-gateway"
    assert 0 < claims["exp"] - claims["iat"] <= 300
    identity.account, identity.role = "guest", "admin"  # a guest can never be elevated
    client.get("/api/v1/catalog/plants", headers=HEADERS)
    claims = _claims(catalog.calls[-1][2][caller_context.METADATA_KEY])
    assert claims["typ"] == "guest" and claims["role"] == "guest"


def test_published_catalog_is_readable_without_an_account(setup):
    client, _, catalog = setup
    for path in ("/api/v1/catalog/plants", "/api/v1/catalog/plants/search?q=oak", "/api/v1/catalog/plants/p1",
                 "/api/v1/catalog/properties", "/api/v1/catalog/versions/latest", "/api/v1/catalog/profiles/p1"):
        assert client.get(path).status_code == 200, path
        claims = _claims(catalog.calls[-1][2][caller_context.METADATA_KEY])
        assert claims["sub"] == claims["typ"] == claims["role"] == "anonymous"
    assert client.post("/api/v1/catalog/plants/batch-get", json={"ids": ["p1"]}).status_code == 200


def test_writes_and_administration_require_authentication(setup):
    client, _, catalog = setup
    calls = len(catalog.calls)
    assert client.post("/api/v1/catalog/plants", json={"scientificName": "X y"}).status_code == 401
    assert client.post("/api/v1/catalog/contributions", json={"kind": "site_data"}).status_code == 401
    assert client.get("/api/v1/catalog/datasets").status_code == 401
    assert client.post("/api/v1/catalog/reindex", json={}).status_code == 401
    assert len(catalog.calls) == calls


def test_invalid_tokens_are_not_downgraded_to_anonymous(setup, monkeypatch):
    client, identity, catalog = setup

    def reject(request, timeout=None):
        raise Error(grpc.StatusCode.UNAUTHENTICATED)
    monkeypatch.setattr(identity, "GetUser", reject)
    assert client.get("/api/v1/catalog/plants", headers=HEADERS).status_code == 401
    assert catalog.calls == []


def test_anonymous_access_follows_the_guest_module_switch(setup, monkeypatch):
    client, _, catalog = setup
    monkeypatch.setattr(gateway, "GUEST_ENABLED_MODULES", {"planning"})
    assert client.get("/api/v1/catalog/plants").status_code == 403
    assert client.get("/api/v1/catalog/plants", headers=HEADERS).status_code == 200


def test_list_maps_filters_and_pagination(setup):
    client, _, catalog = setup
    catalog.responses["ListPlants"] = catalog_pb2.ListPlantsResponse(
        plants=[catalog_pb2.Plant(id="p1", scientific_name="Malus domestica", properties=[catalog_pb2.PropertyValue(
            code="avg_height_cm", category="morphology", known=True, number=400, unit="cm")])],
        next_page_token="tok", has_more=True, catalog_version="v3", page_size=1, total_count=12)
    response = client.get("/api/v1/catalog/plants?pageSize=1&family=Rosaceae&range=max_height_cm:100:&value=edible:true"
                          "&includeTotal=true&version=v3", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["pagination"] == {"pageSize": 1, "nextPageToken": "tok", "hasMore": True, "totalCount": 12}
    assert body["catalogVersion"] == "v3"
    plant = body["data"][0]
    assert plant["scientificName"] == "Malus domestica"
    assert plant["properties"][0]["value"] == 400 and plant["properties"][0]["unit"] == "cm"
    request = catalog.calls[-1][1]
    assert list(request.filter.families) == ["Rosaceae"] and request.filter.ranges[0].min == 100
    assert not request.filter.ranges[0].HasField("max")
    assert list(request.filter.values[0].any_of) == ["true"] and request.catalog_version == "v3"


def test_invalid_filter_syntax_is_rejected_locally(setup):
    client, _, catalog = setup
    response = client.get("/api/v1/catalog/plants?range=max_height_cm", headers=HEADERS)
    assert response.status_code == 422 and response.json()["error"]["details"][0]["path"] == "range[0]"
    assert catalog.calls == []


def test_property_inputs_are_typed(setup):
    client, _, catalog = setup
    client.post("/api/v1/catalog/plants", headers=HEADERS, json={"scientificName": "X y", "properties": [
        {"code": "avg_height_cm", "value": 1.5, "unit": "m"}, {"code": "edible", "value": True},
        {"code": "growth_months", "value": [4, 5]}, {"code": "edible_parts", "value": ["fruits"]},
        {"code": "growth_rate", "value": "fast"}]})
    request = catalog.calls[-1][1]
    kinds = [p.WhichOneof("value") for p in request.properties]
    assert kinds == ["number", "boolean", "integers", "texts", "text"] and request.properties[0].unit == "m"


@pytest.mark.parametrize("code,reason,status", [
    (grpc.StatusCode.NOT_FOUND, "not_found", 404), (grpc.StatusCode.PERMISSION_DENIED, "permission_denied", 403),
    (grpc.StatusCode.ALREADY_EXISTS, "active_job_exists", 409), (grpc.StatusCode.ABORTED, "revision_mismatch", 409),
    (grpc.StatusCode.FAILED_PRECONDITION, "duplicate_plant", 409), (grpc.StatusCode.UNAVAILABLE, "unavailable", 503),
    (grpc.StatusCode.UNAUTHENTICATED, "unauthenticated", 502), (grpc.StatusCode.INTERNAL, "internal", 502),
])
def test_grpc_errors_map_to_the_error_envelope(setup, code, reason, status):
    client, _, catalog = setup
    catalog.error = Error(code, json.dumps({"reason": reason, "message": "x", "details": []}))
    response = client.get("/api/v1/catalog/plants/abc", headers=HEADERS)
    assert response.status_code == status
    assert set(response.json()["error"]) == {"code", "message", "details"}
    if status == 409:
        assert response.json()["error"]["details"][0]["code"] == reason


def test_validation_details_are_forwarded(setup):
    client, _, catalog = setup
    catalog.error = Error(grpc.StatusCode.INVALID_ARGUMENT, json.dumps(
        {"reason": "unknown_property", "message": "x", "details": [{"path": "properties[0].code", "code": "unknown_property"}]}))
    response = client.post("/api/v1/catalog/plants", headers=HEADERS, json={"scientificName": "X y"})
    assert response.status_code == 422
    assert response.json()["error"]["details"] == [{"path": "properties[0].code", "code": "unknown_property",
                                                    "message": "Invalid value."}]
    catalog.error = Error(grpc.StatusCode.INVALID_ARGUMENT, json.dumps(
        {"reason": "invalid_page_token", "message": "x", "details": [{"path": "page_token", "code": "invalid_page_token"}]}))
    assert client.get("/api/v1/catalog/plants?pageToken=x", headers=HEADERS).status_code == 400


def test_module_switch_is_enforced(setup, monkeypatch):
    client, _, catalog = setup
    monkeypatch.setattr(gateway, "ENABLED_MODULES", {"farms"})
    assert client.get("/api/v1/catalog/plants", headers=HEADERS).status_code == 404
    assert catalog.calls == []


def test_user_profile_exposes_role(setup):
    client, identity, _ = setup
    identity.role = "admin"
    assert client.get("/api/v1/users/me", headers=HEADERS).json()["role"] == "admin"


def test_openapi_documents_catalog_endpoints():
    paths = TestClient(gateway.app).get("/openapi.json").json()["paths"]
    for path in ("/api/v1/catalog/plants", "/api/v1/catalog/plants/search", "/api/v1/catalog/plants/{plant_id}",
                 "/api/v1/catalog/versions/latest", "/api/v1/catalog/datasets", "/api/v1/catalog/contributions",
                 "/api/v1/catalog/contributions/{contribution_id}/review", "/api/v1/catalog/profiles/batch-get",
                 "/api/v1/catalog/reindex"):
        assert path in paths, path


READ_MODEL_PATHS = [
    ("/overview", "GetCatalogOverview"),
    ("/filter-options?facet=stratum", "GetCatalogFilterOptions"),
    ("/completeness", "GetCatalogCompleteness"),
    ("/versions/diff?fromVersion=v1&toVersion=v2", "GetCatalogVersionDiff"),
    ("/plants/lookup?source=fixture&idType=species&externalId=Ab.*_%25", "LookupPlantsByExternalId"),
]


@pytest.mark.parametrize("path,method", READ_MODEL_PATHS)
@pytest.mark.parametrize("headers,account_type", [({}, "anonymous"), (HEADERS, "user")])
def test_read_models_use_public_reader_and_signed_context(setup, path, method, headers, account_type):
    client, _, catalog = setup
    separator = "&" if "?" in path else "?"
    response = client.get("/api/v1/catalog" + path + separator + "version=v2", headers=headers)
    assert response.status_code == 200
    called, request, metadata = catalog.calls[-1]
    assert called == method
    if method == "GetCatalogVersionDiff":
        assert request.from_version == "v1" and request.to_version == "v2"
    else:
        assert request.catalog_version == "v2"
    assert _claims(metadata[caller_context.METADATA_KEY])["typ"] == account_type


@pytest.mark.parametrize("path,method", READ_MODEL_PATHS)
def test_read_models_preserve_module_switch_invalid_auth_and_errors(setup, monkeypatch, path, method):
    client, identity, catalog = setup
    url = "/api/v1/catalog" + path
    monkeypatch.setattr(gateway, "GUEST_ENABLED_MODULES", {"planning"})
    assert client.get(url).status_code == 403 and not catalog.calls
    assert client.get(url, headers=HEADERS).status_code == 200
    monkeypatch.setattr(gateway, "ENABLED_MODULES", {"farms"})
    assert client.get(url, headers=HEADERS).status_code == 404
    monkeypatch.setattr(gateway, "ENABLED_MODULES", {"catalog"})

    def reject(request, timeout=None):
        raise Error(grpc.StatusCode.UNAUTHENTICATED)
    monkeypatch.setattr(identity, "GetUser", reject)
    calls = len(catalog.calls)
    assert client.get(url, headers=HEADERS).status_code == 401 and len(catalog.calls) == calls
    monkeypatch.setattr(gateway, "GUEST_ENABLED_MODULES", {"catalog"})
    for code, reason, status in [(grpc.StatusCode.INVALID_ARGUMENT, "invalid_catalog_version", 422),
                                 (grpc.StatusCode.NOT_FOUND, "not_found", 404),
                                 (grpc.StatusCode.INVALID_ARGUMENT, "invalid_page_token", 400),
                                 (grpc.StatusCode.UNAVAILABLE, "unavailable", 503)]:
        catalog.error = Error(code, json.dumps({"reason": reason, "message": "Synthetic error", "details": []}))
        response = client.get(url)
        assert response.status_code == status and "error" in response.json()


def test_overview_and_completeness_are_typed_camel_case_with_numeric_counts(setup):
    client, _, catalog = setup
    catalog.responses["GetCatalogOverview"] = catalog_pb2.GetCatalogOverviewResponse(
        catalog_version="v2", plant_count=20, stratum_count=1, hardiness_zone_count=2, mean_height_cm=0,
        height_known_count=1, calories_known_count=0,
        first_plants=[catalog_pb2.CatalogPlantSummary(id="p1", scientific_name="Fixture one", avg_height_cm=0)],
        strata=[catalog_pb2.CatalogCount(value="canopy", plant_count=5)],
        sources=[catalog_pb2.CatalogSourceMetadata(source="fixture", license="CC0", plant_count=20)])
    response = client.get("/api/v1/catalog/overview?version=v2").json()
    assert response["catalogVersion"] == "v2" and response["plantCount"] == 20
    assert response["meanHeightCm"] == 0 and "meanCaloriesPerKg" not in response
    assert response["heightKnownCount"] == 1 and response["caloriesKnownCount"] == 0
    assert response["stratumCount"] == 1 and response["hardinessZoneCount"] == 2
    assert response["firstPlants"][0]["scientificName"] == "Fixture one"
    assert response["strata"] == [{"value": "canopy", "plantCount": 5}]
    assert response["sources"][0]["plantCount"] == 20
    catalog.responses["GetCatalogCompleteness"] = catalog_pb2.GetCatalogCompletenessResponse(
        catalog_version="v2", plant_count=20, definition="Data availability, not scientific suitability.",
        properties=[catalog_pb2.CatalogPropertyCompleteness(code="edible", category="production",
                                                           known_count=8, unknown_count=12)],
        planning_groups=[catalog_pb2.CatalogPlanningDataGroup(code="dimensions", required_properties=["area_m2"],
                                                            usable_count=1, incomplete_count=19)])
    complete = client.get("/api/v1/catalog/completeness?version=v2").json()
    assert complete["properties"][0]["knownCount"] == 8 and complete["properties"][0]["unknownCount"] == 12
    assert complete["planningGroups"][0]["usableCount"] == 1
    assert complete["planningGroups"][0]["incompleteCount"] == 19
    assert complete["planningGroups"][0]["requiredProperties"] == ["area_m2"]


def test_filter_options_are_independent_of_current_search_and_use_existing_page_envelope(setup):
    client, _, catalog = setup
    catalog.responses["GetCatalogFilterOptions"] = catalog_pb2.GetCatalogFilterOptionsResponse(
        catalog_version="v2", facet="family", page_size=1, has_more=True, next_page_token="next",
        options=[catalog_pb2.CatalogCount(value="FamilyA", plant_count=12)])
    response = client.get("/api/v1/catalog/filter-options?facet=family&version=v2&pageSize=1&pageToken=prior"
                          "&q=absent&family=NotThisFamily").json()
    assert response == {"data": [{"value": "FamilyA", "plantCount": 12}], "facet": "family", "catalogVersion": "v2",
                        "pagination": {"pageSize": 1, "nextPageToken": "next", "hasMore": True}}
    request = catalog.calls[-1][1]
    assert request.facet == "family" and request.page_size == 1 and request.page_token == "prior"
    assert "query" not in request.DESCRIPTOR.fields_by_name and "filter" not in request.DESCRIPTOR.fields_by_name


def test_external_id_lookup_is_a_static_route_and_preserves_literal_id_and_all_matches(setup):
    client, _, catalog = setup
    catalog.responses["LookupPlantsByExternalId"] = catalog_pb2.LookupPlantsByExternalIdResponse(
        plants=[catalog_pb2.Plant(id="one"), catalog_pb2.Plant(id="two")], catalog_version="v2", total_count=3,
        has_more=True, next_page_token="next", page_size=2)
    response = client.get("/api/v1/catalog/plants/lookup", params={"source": "fixture", "idType": "species",
                          "externalId": "Ab.*_%", "version": "v2", "view": "full", "pageSize": 2}).json()
    assert [plant["id"] for plant in response["data"]] == ["one", "two"]
    assert response["pagination"]["totalCount"] == 3 and response["pagination"]["hasMore"]
    name, request, _ = catalog.calls[-1]
    assert name == "LookupPlantsByExternalId" and request.source == "fixture" and request.id_type == "species"
    assert request.external_id == "Ab.*_%" and request.view == catalog_pb2.PLANT_VIEW_FULL
    catalog.responses["LookupPlantsByExternalId"] = catalog_pb2.LookupPlantsByExternalIdResponse(
        catalog_version="v2", total_count=0, page_size=50)
    empty = client.get("/api/v1/catalog/plants/lookup?source=fixture&idType=species&externalId=absent").json()
    assert empty["data"] == [] and empty["pagination"]["totalCount"] == 0


@pytest.mark.parametrize("path", ["/plants/lookup", "/plants/lookup?source=fixture&externalId=x",
                                 "/plants/lookup?source=fixture&idType=species&externalId=", "/overview?version=" + "x" * 65,
                                 "/filter-options?pageSize=-1", "/filter-options?pageToken=" + "x" * 2049,
                                 "/versions/diff", "/versions/diff?fromVersion=v1", "/versions/diff?toVersion=v2",
                                 "/versions/diff?fromVersion=&toVersion=v2",
                                 "/versions/diff?fromVersion=v1&toVersion=v2&pageSize=-1",
                                 "/versions/diff?fromVersion=" + "x" * 65 + "&toVersion=v2"])
def test_read_model_query_validation_runs_before_rpc(setup, path):
    client, _, catalog = setup
    assert client.get("/api/v1/catalog" + path).status_code == 422
    assert not catalog.calls


def test_read_models_are_documented_in_openapi():
    paths = TestClient(gateway.app).get("/openapi.json").json()["paths"]
    for path in ("/overview", "/filter-options", "/completeness", "/plants/lookup", "/versions/diff"):
        assert "/api/v1/catalog" + path in paths


def test_version_diff_static_route_maps_typed_versions_counts_and_bounded_entries(setup):
    client, _, catalog = setup
    catalog.responses["GetCatalogVersionDiff"] = catalog_pb2.GetCatalogVersionDiffResponse(
        from_version=catalog_pb2.CatalogDiffVersion(id="from-id", label="v1", sequence=1, snapshot_at="2026-01-01T00:00:00Z"),
        to_version=catalog_pb2.CatalogDiffVersion(id="to-id", label="v2", sequence=2, snapshot_at="2026-01-02T00:00:00Z"),
        added_count=2, removed_count=3, changed_count=4, provenance_only_count=1, page_size=1,
        has_more=True, next_page_token="next",
        entries=[catalog_pb2.CatalogVersionDiffEntry(plant_id="p1", change_type="changed",
            changed_property_keys=["avg_height_cm"], provenance_only=True)])
    response = client.get("/api/v1/catalog/versions/diff?fromVersion=v1&toVersion=v2&pageSize=1&pageToken=prior")
    assert response.status_code == 200
    body = response.json()
    assert body["fromVersion"]["id"] == "from-id" and body["fromVersion"]["sequence"] == 1
    assert body["toVersion"]["id"] == "to-id" and body["toVersion"]["sequence"] == 2
    assert {key: body[key] for key in ("addedCount", "removedCount", "changedCount", "provenanceOnlyCount")} == {
        "addedCount": 2, "removedCount": 3, "changedCount": 4, "provenanceOnlyCount": 1}
    assert body["pagination"] == {"pageSize": 1, "nextPageToken": "next", "hasMore": True}
    assert body["data"] == [{"plantId": "p1", "changeType": "changed", "changedIdentityKeys": [],
                             "changedPropertyKeys": ["avg_height_cm"], "provenanceOnly": True,
                             "otherFieldsChanged": False}]
    method, request, _ = catalog.calls[-1]
    assert method == "GetCatalogVersionDiff" and request.page_token == "prior" and request.page_size == 1
    paths = [route.path for route in gateway.app.routes]
    assert paths.index("/api/v1/catalog/versions/diff") < paths.index("/api/v1/catalog/versions/{version}")


# ----- import setup and uploads -----

class UploadingCatalog(FakeCatalog):
    def UploadDatasetFile(self, requests, timeout=None, metadata=None):
        messages = list(requests)  # the real client consumes the stream the same way
        self.calls.append(("UploadDatasetFile", messages, dict(metadata or ()), timeout))
        if self.error is not None:
            raise self.error
        data = b"".join(m.chunk for m in messages[1:])
        return catalog_pb2.DatasetUpload(upload_id="u1", adapter=messages[0].header.adapter,
                                         role=messages[0].header.role, path="uploads/u1/summary.json",
                                         sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data),
                                         file_name=messages[0].header.file_name)


@pytest.fixture
def uploading(monkeypatch):
    identity, catalog = Identity(), UploadingCatalog()
    identity.role = "admin"
    monkeypatch.setattr(gateway, "identity_client", identity)
    monkeypatch.setattr(gateway, "catalog_client", catalog)
    return TestClient(gateway.app), catalog


def test_upload_streams_the_raw_body_in_bounded_messages(uploading, monkeypatch):
    from farmplan_gateway.routes.v1 import catalog as routes
    monkeypatch.setattr(routes, "UPLOAD_CHUNK_BYTES", 4)
    client, catalog = uploading
    payload = b'[{"id": 1}]'
    response = client.put("/api/v1/catalog/uploads?adapter=trefle&role=summary&fileName=plants.json",
                          headers={**HEADERS, "Content-Type": "application/json"}, content=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["sizeBytes"] == len(payload) and isinstance(body["sizeBytes"], int)
    assert body["path"] == "uploads/u1/summary.json" and body["sha256"] == hashlib.sha256(payload).hexdigest()
    method, messages, metadata, timeout = catalog.calls[-1]
    header = messages[0].header
    assert (header.adapter, header.role, header.file_name, header.size_bytes) == ("trefle", "summary", "plants.json",
                                                                                   len(payload))
    assert [len(m.chunk) for m in messages[1:]] == [4, 4, 3] and timeout == routes.UPLOAD_TIMEOUT_SECONDS
    assert _claims(metadata[caller_context.METADATA_KEY])["role"] == "admin"


def test_upload_requires_an_account_and_maps_catalog_errors(uploading):
    client, catalog = uploading
    url = "/api/v1/catalog/uploads?adapter=trefle&role=summary"
    assert client.put(url, content=b"[]").status_code == 401
    assert client.put("/api/v1/catalog/uploads?adapter=trefle", headers=HEADERS, content=b"[]").status_code == 422
    catalog.error = Error(grpc.StatusCode.RESOURCE_EXHAUSTED, json.dumps({"reason": "upload_too_large"}))
    assert client.put(url, headers=HEADERS, content=b"[]").status_code == 429
    catalog.error = Error(grpc.StatusCode.PERMISSION_DENIED, json.dumps({"reason": "permission_denied"}))
    assert client.put(url, headers=HEADERS, content=b"[]").status_code == 403


def test_data_sources_return_sources_and_adapters(setup):
    client, identity, catalog = setup
    identity.role = "admin"
    catalog.responses["ListDataSources"] = catalog_pb2.ListDataSourcesResponse(
        sources=[catalog_pb2.DataSourceSummary(source=catalog_pb2.DataSource(code="trefle", name="Trefle"),
                                               dataset_count=2, latest_dataset_status="imported")],
        adapters=[catalog_pb2.DatasetAdapterInfo(name="trefle", roles=["summary", "detail"], file_format="json")])
    body = client.get("/api/v1/catalog/data-sources", headers=HEADERS).json()
    assert body["data"][0]["source"]["code"] == "trefle" and body["data"][0]["datasetCount"] == 2
    assert body["adapters"] == [{"name": "trefle", "roles": ["summary", "detail"], "fileFormat": "json"}]
    assert client.get("/api/v1/catalog/data-sources").status_code == 401


# ----- end-to-end: Gateway -> real Catalog gRPC server -> PostgreSQL -----

@pytest.fixture(scope="module")
def live_catalog(tmp_path_factory):
    if not os.getenv("CATALOG_TEST_DATABASE_URL"):
        pytest.skip("CATALOG_TEST_DATABASE_URL is not set")
    try:
        from grpc_tools import protoc  # noqa: F401
        import ijson  # noqa: F401
        import prometheus_client  # noqa: F401
    except ImportError:
        pytest.skip("catalog service dependencies are not installed")
    sys.path.insert(0, str(ROOT / "services/catalog-service/src"))
    sys.path.insert(0, str(ROOT / "services/catalog-service/tests"))
    import support
    from farmplan_catalog import datasets, db, jobs
    from farmplan_catalog.service import CatalogService
    from farmplan_catalog.read_models import CatalogReadMixin
    from catalog.v1 import catalog_pb2_grpc

    assert issubclass(CatalogService, CatalogReadMixin)
    read_service = CatalogService

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    run = lambda coro: asyncio.run_coroutine_threadsafe(coro, loop).result(120)  # noqa: E731
    root = tmp_path_factory.mktemp("datasets")
    upload_root = tmp_path_factory.mktemp("uploads")
    # Signed by the Gateway's secret, so the real verifier must accept the Gateway's contexts.
    os.environ.setdefault("INTERNAL_AUTH_SECRET", gateway.INTERNAL_AUTH_SECRET.decode())
    url = run(support.fresh_database("farmplan_catalog_test_gateway"))
    settings = support.settings_for(url, root, INTERNAL_AUTH_SECRET=gateway.INTERNAL_AUTH_SECRET.decode(),
                                    CATALOG_UPLOAD_ROOT=upload_root)

    async def start():
        pool = await db.create_pool(settings, role="service", min_size=1, max_size=4)
        files = support.write_dataset(root, "v1")
        async with pool.acquire() as conn:
            # These are generated synthetic fixtures, not a licence claim for
            # Trefle's real dataset. Publication must still pass the real gate.
            await conn.execute("UPDATE data_source SET redistribution_allowed = true WHERE code = 'trefle'")
            dataset = await datasets.register(conn, source="trefle", adapter="trefle", name="Synthetic Gateway data",
                version_label="v1", files=files, license="CC0 synthetic fixtures", redistribution_allowed=True)
            queued = await jobs.enqueue(conn, "import", dataset["dataset_id"], {})
        status, job = await support.run_claimed(pool, settings, queued["job_id"])
        assert status == "succeeded", job["error_message"]
        server = grpc.aio.server()
        catalog_pb2_grpc.add_CatalogServiceServicer_to_server(read_service(pool, settings), server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        return pool, server, port

    pool, server, port = run(start())
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    stub = catalog_pb2_grpc.CatalogServiceStub(channel)
    stub.upload_root = upload_root
    yield stub
    channel.close()
    run(server.stop(0))
    run(pool.close())
    loop.call_soon_threadsafe(loop.stop)


def test_end_to_end_list_search_and_get(monkeypatch, live_catalog):
    identity = Identity()
    monkeypatch.setattr(gateway, "identity_client", identity)
    monkeypatch.setattr(gateway, "catalog_client", live_catalog)
    client = TestClient(gateway.app)
    first = client.get("/api/v1/catalog/plants?pageSize=2", headers=HEADERS).json()
    assert first["catalogVersion"] == "v1" and len(first["data"]) == 2 and first["pagination"]["hasMore"]
    second = client.get(f"/api/v1/catalog/plants?pageSize=2&pageToken={first['pagination']['nextPageToken']}",
                        headers=HEADERS).json()
    assert not {p["id"] for p in first["data"]} & {p["id"] for p in second["data"]}
    tampered = client.get(f"/api/v1/catalog/plants?pageSize=2&family=Rosaceae&pageToken="
                          f"{first['pagination']['nextPageToken']}", headers=HEADERS)
    assert tampered.status_code == 400
    found = client.get("/api/v1/catalog/plants/search?q=english%20oak", headers=HEADERS).json()
    assert found["data"][0]["scientificName"] == "Quercus robur"
    plant = client.get(f"/api/v1/catalog/plants/{found['data'][0]['id']}", headers=HEADERS).json()
    assert plant["names"] and "optMinTempC" not in plant and "opt_min_temp_c" in plant["unknownProperties"]
    assert client.get("/api/v1/catalog/datasets", headers=HEADERS).status_code == 403
    created = client.post("/api/v1/catalog/plants", headers=HEADERS, json={
        "scientificName": "Hortus gatewayensis", "properties": [{"code": "avg_height_cm", "value": 2, "unit": "m"}]})
    assert created.status_code == 201 and created.json()["ownerId"] == USER_ID
    assert created.json()["properties"][0]["value"] == 200
    assert client.get("/api/v1/catalog/plants/not-a-uuid", headers=HEADERS).status_code == 422
    # Without a token: the real Catalog accepts the Gateway's anonymous context for reads only.
    anonymous = client.get("/api/v1/catalog/plants/search?q=english%20oak").json()
    assert anonymous["data"][0]["scientificName"] == "Quercus robur"
    hidden = client.get(f"/api/v1/catalog/plants/{created.json()['id']}")
    assert hidden.status_code == 404  # private user plant
    assert client.get("/api/v1/catalog/plants?scope=mine").status_code == 403


def test_end_to_end_published_read_models(monkeypatch, live_catalog):
    monkeypatch.setattr(gateway, "identity_client", Identity())
    monkeypatch.setattr(gateway, "catalog_client", live_catalog)
    client = TestClient(gateway.app)
    overview = client.get("/api/v1/catalog/overview?version=v1")
    assert overview.status_code == 200
    body = overview.json()
    assert body["plantCount"] == 6 and body["meanHeightCm"] == 700 and body["heightKnownCount"] == 2
    assert "meanCaloriesPerKg" not in body and body["topCaloriePlants"] == []
    assert len(body["firstPlants"]) == 6 and body["catalogVersion"] == "v1"
    options = client.get("/api/v1/catalog/filter-options?version=v1&facet=family&q=no-match&family=Absent").json()
    assert {item["value"] for item in options["data"]} == {
        "Rosaceae", "Fabaceae", "Fagaceae", "Lamiaceae", "Amaryllidaceae"}
    complete = client.get("/api/v1/catalog/completeness?version=v1").json()
    height = next(item for item in complete["properties"] if item["code"] == "avg_height_cm")
    assert height["knownCount"] == 2 and height["unknownCount"] == 4
    lookup = client.get("/api/v1/catalog/plants/lookup?source=trefle&idType=trefle_species&externalId=501&version=v1")
    assert lookup.status_code == 200
    assert lookup.json()["data"][0]["scientificName"] == "Malus domestica"
    assert lookup.json()["pagination"]["totalCount"] == 1
    diff = client.get("/api/v1/catalog/versions/diff?fromVersion=v1&toVersion=1&pageSize=1")
    assert diff.status_code == 200
    assert diff.json()["fromVersion"]["label"] == diff.json()["toVersion"]["label"] == "v1"
    assert diff.json()["fromVersion"]["id"] == diff.json()["toVersion"]["id"]
    assert diff.json()["data"] == [] and diff.json()["changedCount"] == diff.json()["provenanceOnlyCount"] == 0
    for from_version, to_version, status in (("invalid", "v1", 422), ("v1", "invalid", 422), ("v1", "v9999", 404)):
        assert client.get("/api/v1/catalog/versions/diff", params={"fromVersion": from_version,
                          "toVersion": to_version}).status_code == status
    for path in ("overview", "completeness", "filter-options"):
        assert client.get("/api/v1/catalog/" + path + "?version=invalid").status_code == 422
        assert client.get("/api/v1/catalog/" + path + "?version=v9999").status_code == 404



def test_end_to_end_upload_validate_and_import(monkeypatch, live_catalog, tmp_path):
    """The GUI import flow through the real Gateway transport and Catalog gRPC server."""
    from farmplan_gateway.routes.v1 import catalog as routes
    sys.path.insert(0, str(ROOT / "services/catalog-service/tests"))
    import support

    identity = Identity()
    identity.role = "admin"
    monkeypatch.setattr(gateway, "identity_client", identity)
    monkeypatch.setattr(gateway, "catalog_client", live_catalog)
    monkeypatch.setattr(routes, "UPLOAD_CHUNK_BYTES", 1000)  # several gRPC messages per file
    client = TestClient(gateway.app)
    support.write_dataset(tmp_path, "upload", 2)
    files = []
    for role, name in (("summary", "plants.json"), ("detail", "plant_details.json")):
        data = (tmp_path / "upload" / name).read_bytes()
        response = client.put(f"/api/v1/catalog/uploads?adapter=trefle&role={role}&fileName={name}",
                              headers=HEADERS, content=data)
        assert response.status_code == 201, response.text
        upload = response.json()
        assert upload["sizeBytes"] == len(data) and upload["sha256"] == hashlib.sha256(data).hexdigest()
        stored = live_catalog.upload_root / upload["uploadId"] / f"{role}.json"
        assert stored.read_bytes() == data
        files.append({"role": role, "path": upload["path"], "sha256": upload["sha256"],
                      "sizeBytes": upload["sizeBytes"]})
    sources = client.get("/api/v1/catalog/data-sources", headers=HEADERS).json()
    assert any(s["source"]["code"] == "trefle" for s in sources["data"])
    dataset = client.post("/api/v1/catalog/datasets", headers=HEADERS, json={
        "source": "trefle", "adapter": "trefle", "name": "Uploaded through the Gateway", "versionLabel": "gw-upload",
        "files": files, "redistributionAllowed": True})
    assert dataset.status_code == 201, dataset.text
    job = client.post(f"/api/v1/catalog/datasets/{dataset.json()['id']}/imports", headers=HEADERS,
                      json={"skipPublish": True})
    assert job.status_code == 202 and job.json()["options"]["skip_publish"] == "true"
    listing = client.get("/api/v1/catalog/imports", headers=HEADERS).json()
    assert job.json()["id"] in [j["id"] for j in listing["data"]]
    identity.role = "user"
    denied = client.put("/api/v1/catalog/uploads?adapter=trefle&role=summary", headers=HEADERS, content=b"[]")
    assert denied.status_code == 403


@pytest.mark.parametrize("records", [0, 7])
def test_license_exclusion_report_transport(setup, records):
    client, identity, catalog = setup
    identity.role = "admin"
    catalog.responses["GetImportStatus"] = catalog_pb2.Job(id="job", status="succeeded",
        report=catalog_pb2.ImportReport(has_warnings=True, records_excluded=records, datasets_excluded=1))
    response = client.get("/api/v1/catalog/imports/job", headers=HEADERS)
    assert response.status_code == 200
    report = response.json()["report"]
    assert report["recordsExcluded"] == records and type(report["recordsExcluded"]) is int
    assert report["datasetsExcluded"] == 1 and type(report["datasetsExcluded"]) is int
    assert report["hasWarnings"] and report["recordsCommitted"] == 0
    assert not report["published"] and not report["referenceReviewCompleted"]
    catalog.responses["ListJobFailures"] = catalog_pb2.ListJobFailuresResponse(failures=[
        catalog_pb2.JobFailure(stage="license_exclusion", reason="redistribution_not_allowed",
            category="license_exclusion", message="Dataset excluded: redistribution is not allowed.")])
    response = client.get("/api/v1/catalog/imports/job/failures", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["data"][0]["category"] == "license_exclusion"
    assert response.json()["data"][0]["reason"] == "redistribution_not_allowed"


def test_import_warning_report_and_failure_transport(setup):
    client, identity, catalog = setup
    identity.role = "admin"
    catalog.responses["GetImportStatus"] = catalog_pb2.Job(id="job", status="succeeded",
        report=catalog_pb2.ImportReport(has_warnings=True, dry_run=True,
            records_prepared=50000, record_errors=3, values_rejected=4,
            summary="Preparation only; no shared catalog writes or publication.",
            phases={"bronze:detail": catalog_pb2.JobProgress(records_read=50000, records_failed=3)}))
    response = client.get("/api/v1/catalog/imports/job", headers=HEADERS)
    assert response.status_code == 200
    report = response.json()["report"]
    assert report["hasWarnings"] and report["recordsPrepared"] == 50000
    assert report["recordErrors"] == 3 and report["valuesRejected"] == 4
    assert report["recordsCommitted"] == 0 and not report["published"]
    assert report["recordsExcluded"] == 0 and report["datasetsExcluded"] == 0
    assert report["phases"]["bronze:detail"]["recordsRead"] == 50000
    catalog.responses["ListJobFailures"] = catalog_pb2.ListJobFailuresResponse(
        failures=[catalog_pb2.JobFailure(id=123, external_id="source-id", stage="normalize",
            reason="value_out_of_range", category="value_rejection", message="Invalid value omitted.")],
        has_more=True, next_page_token="opaque")
    response = client.get("/api/v1/catalog/imports/job/failures?pageSize=1&pageToken=cursor", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["data"][0]["externalId"] == "source-id"
    assert response.json()["pagination"]["nextPageToken"] == "opaque"
    method, request, md = catalog.calls[-1]
    assert method == "ListJobFailures" and request.job_id == "job"
    assert request.page_size == 1 and request.page_token == "cursor"
    assert _claims(md["x-farmplan-caller"])["role"] == "admin"
    assert client.get("/api/v1/catalog/imports/job/failures").status_code == 401
    assert client.get("/api/v1/catalog/imports/job/failures?pageSize=-1", headers=HEADERS).status_code == 422
