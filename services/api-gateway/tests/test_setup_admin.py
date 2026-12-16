"""First-start setup and administration routes (Identity is faked; it owns the rules)."""
import json

import grpc
import pytest
from fastapi.testclient import TestClient

from farmplan_gateway import main as gateway
from identity.v1 import identity_pb2

HEADERS = {"Authorization": "Bearer admin-token"}
ADMIN_ID = "6d0f4bd8-4f50-4a3e-9d43-0d3b2b7c2a11"


class Error(grpc.RpcError):
    def __init__(self, code, reason=None):
        self._code = code
        self._details = json.dumps({"reason": reason, "message": "internal text"}) if reason else "plain text"

    def code(self):
        return self._code

    def details(self):
        return self._details


def profile(user_id=ADMIN_ID, role="admin", email="admin@example.test"):
    return identity_pb2.UserProfile(user_id=user_id, email=email, display_name="Admin", account_type="user", role=role,
                                    created_at="2026-12-12T00:00:00Z", updated_at="2026-12-12T00:00:00Z")


class FakeIdentity:
    def __init__(self):
        self.requests, self.error = [], None
        self.status = identity_pb2.SetupStatus(setup_required=True, setup_token_required=False,
                                               public_registration_enabled=False)

    def _record(self, name, request):
        self.requests.append((name, request))
        if self.error is not None:
            raise self.error

    def GetSetupStatus(self, request, timeout=None):
        self._record("GetSetupStatus", request)
        return self.status

    def CompleteSetup(self, request, timeout=None):
        self._record("CompleteSetup", request)
        return identity_pb2.AuthResponse(access_token="access", token_type="Bearer", user_id=ADMIN_ID,
                                         account_type="user", expires_in=3600, user=profile(),
                                         refresh_token="r" * 64, refresh_expires_in=2592000)

    def ListUsers(self, request, timeout=None):
        self._record("ListUsers", request)
        return identity_pb2.ListUsersResponse(users=[profile(), profile("u2", "user", "grower@example.test")],
                                              next_page_token="next")

    def SetUserRole(self, request, timeout=None):
        self._record("SetUserRole", request)
        return profile(request.user_id, request.role, "grower@example.test")

    def GetInstanceSettings(self, request, timeout=None):
        self._record("GetInstanceSettings", request)
        return identity_pb2.InstanceSettings(public_registration_enabled=True, setup_completed_at="2026-12-12T00:00:00Z",
                                             updated_at="2026-12-12T00:00:00Z")

    def UpdateInstanceSettings(self, request, timeout=None):
        self._record("UpdateInstanceSettings", request)
        enabled = request.public_registration_enabled if request.HasField("public_registration_enabled") else True
        return identity_pb2.InstanceSettings(public_registration_enabled=enabled,
                                             setup_completed_at="2026-12-12T00:00:00Z", updated_at="2026-12-12T01:00:00Z")


@pytest.fixture
def client(monkeypatch):
    identity = FakeIdentity()
    monkeypatch.setattr(gateway, "identity_client", identity)
    return TestClient(gateway.app), identity


def test_setup_status_is_public_and_not_cached(client):
    http, identity = client
    response = http.get("/api/v1/setup")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"setupRequired": True, "setupTokenRequired": False, "publicRegistrationEnabled": False}


def test_setup_creates_admin_session_with_refresh_cookie(client):
    http, identity = client
    response = http.post("/api/v1/setup", json={"email": " Admin@Example.Test ", "password": "long-test-password-123",
                                                "displayName": "Admin", "publicRegistrationEnabled": False,
                                                "setupToken": "operator-token"})
    assert response.status_code == 201
    body = response.json()
    assert body["user"]["role"] == "admin" and "refreshToken" not in body
    assert "refresh_token=" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]
    request = identity.requests[-1][1]
    assert request.email == "admin@example.test" and request.setup_token == "operator-token"
    assert request.HasField("public_registration_enabled") and request.public_registration_enabled is False


def test_setup_rejects_unknown_fields_and_cross_site_requests(client):
    http, identity = client
    payload = {"email": "admin@example.test", "password": "long-test-password-123", "displayName": "Admin"}
    assert http.post("/api/v1/setup", json={**payload, "role": "admin"}).status_code == 422
    assert http.post("/api/v1/setup", json=payload, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert identity.requests == []


@pytest.mark.parametrize("code, reason, status", [
    (grpc.StatusCode.FAILED_PRECONDITION, "setup_completed", 409),
    (grpc.StatusCode.PERMISSION_DENIED, "invalid_setup_token", 403),
    (grpc.StatusCode.FAILED_PRECONDITION, "setup_token_not_configured", 409),
])
def test_setup_errors_forward_only_the_reason_code(client, code, reason, status):
    http, identity = client
    identity.error = Error(code, reason)
    response = http.post("/api/v1/setup", json={"email": "admin@example.test", "password": "long-test-password-123",
                                                "displayName": "Admin"})
    assert response.status_code == status
    assert response.json()["error"]["details"] == [{"path": "", "code": reason, "message": "Request rejected."}]
    assert "internal text" not in response.text


def test_registration_gate_reasons_reach_the_client(client):
    http, identity = client
    payload = {"email": "grower@example.test", "password": "long-test-password-123", "displayName": "Grower"}
    identity.Register = lambda request, timeout=None: (_ for _ in ()).throw(
        Error(grpc.StatusCode.PERMISSION_DENIED, "registration_disabled"))
    response = http.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 403 and response.json()["error"]["details"][0]["code"] == "registration_disabled"
    identity.Register = lambda request, timeout=None: (_ for _ in ()).throw(
        Error(grpc.StatusCode.FAILED_PRECONDITION, "setup_required"))
    response = http.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 409 and response.json()["error"]["details"][0]["code"] == "setup_required"


def test_unstructured_upstream_errors_expose_no_details(client):
    http, identity = client
    identity.error = Error(grpc.StatusCode.UNAVAILABLE)
    response = http.get("/api/v1/setup")
    assert response.status_code == 503 and response.json()["error"]["details"] == []


def test_admin_routes_forward_the_token_and_map_payloads(client):
    http, identity = client
    users = http.get("/api/v1/admin/users?pageSize=2&q=grow&role=user", headers=HEADERS)
    assert users.status_code == 200
    assert [u["role"] for u in users.json()["data"]] == ["admin", "user"]
    assert users.json()["pagination"] == {"nextPageToken": "next", "hasMore": True}
    request = identity.requests[-1][1]
    assert (request.access_token, request.page_size, request.query, request.role) == ("admin-token", 2, "grow", "user")

    changed = http.put("/api/v1/admin/users/u2/role", headers=HEADERS, json={"role": "moderator"})
    assert changed.status_code == 200 and changed.json()["role"] == "moderator"
    assert http.put("/api/v1/admin/users/u2/role", headers=HEADERS, json={"role": "guest"}).status_code == 422

    assert http.get("/api/v1/admin/settings", headers=HEADERS).json()["publicRegistrationEnabled"] is True
    updated = http.patch("/api/v1/admin/settings", headers=HEADERS, json={"publicRegistrationEnabled": False})
    assert updated.status_code == 200 and updated.json()["publicRegistrationEnabled"] is False
    assert identity.requests[-1][1].HasField("public_registration_enabled")
    untouched = http.patch("/api/v1/admin/settings", headers=HEADERS, json={})
    assert untouched.status_code == 200 and not identity.requests[-1][1].HasField("public_registration_enabled")


def test_admin_routes_require_a_token_and_forward_identity_decisions(client):
    http, identity = client
    for method, path in (("get", "/api/v1/admin/users"), ("get", "/api/v1/admin/settings"),
                         ("patch", "/api/v1/admin/settings"), ("put", "/api/v1/admin/users/u2/role")):
        kwargs = {"json": {"role": "user"}} if method == "put" else ({"json": {}} if method == "patch" else {})
        assert getattr(http, method)(path, **kwargs).status_code == 401
    assert identity.requests == []
    identity.error = Error(grpc.StatusCode.PERMISSION_DENIED, "admin_required")
    response = http.get("/api/v1/admin/users", headers=HEADERS)
    assert response.status_code == 403 and response.json()["error"]["details"][0]["code"] == "admin_required"
    identity.error = Error(grpc.StatusCode.FAILED_PRECONDITION, "last_admin")
    response = http.put(f"/api/v1/admin/users/{ADMIN_ID}/role", headers=HEADERS, json={"role": "user"})
    assert response.status_code == 409 and response.json()["error"]["details"][0]["code"] == "last_admin"


def test_openapi_documents_setup_and_admin_routes():
    paths = TestClient(gateway.app).get("/openapi.json").json()["paths"]
    for path in ("/api/v1/setup", "/api/v1/admin/users", "/api/v1/admin/users/{user_id}/role", "/api/v1/admin/settings"):
        assert path in paths, path
