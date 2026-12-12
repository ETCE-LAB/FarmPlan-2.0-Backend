"""Anonymous-only, per-process Catalog quotas with deterministic clocks."""
from concurrent.futures import ThreadPoolExecutor

import grpc
import pytest
from fastapi.testclient import TestClient

from farmplan_gateway import main as gateway
from farmplan_gateway.catalog_rate_limit import CatalogRateLimitConfig, CatalogRateLimiter
from test_catalog import Error, FakeCatalog, HEADERS, Identity


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def limiter(clock, **changes):
    settings = {"per_ip_per_minute": 60, "per_ip_burst": 2,
                "global_per_minute": 600, "global_burst": 10,
                "max_clients": 10, "client_ttl_seconds": 10}
    settings.update(changes)
    return CatalogRateLimiter(CatalogRateLimitConfig(**settings), clock=clock)


def test_per_peer_burst_refill_and_denials_do_not_consume_global_tokens():
    clock = Clock()
    quota = limiter(clock, global_burst=3)
    assert quota.retry_after("peer-a") is None
    assert quota.retry_after("peer-a") is None
    assert quota.retry_after("peer-a") == 1
    assert quota.retry_after("peer-b") is None
    assert quota.retry_after("peer-c") == 1
    clock.now += 1
    assert quota.retry_after("peer-a") is None


def test_global_bucket_is_shared_across_peers():
    clock = Clock()
    quota = limiter(clock, global_burst=1, global_per_minute=30)
    assert quota.retry_after("peer-a") is None
    assert quota.retry_after("peer-b") == 2
    clock.now += 2
    assert quota.retry_after("peer-b") is None


def test_capacity_denies_new_peers_until_expiry_and_never_resets_a_depleted_bucket():
    clock = Clock()
    quota = limiter(clock, max_clients=1, per_ip_per_minute=1, per_ip_burst=2, client_ttl_seconds=1)
    assert quota.retry_after("peer-a") is None
    assert quota.retry_after("peer-a") is None
    clock.now = 2
    assert quota.retry_after("peer-b") == 60
    assert quota.retry_after("peer-a") == 58
    assert len(quota._clients) == 1
    clock.now = 123
    assert quota.retry_after("peer-b") is None
    assert list(quota._clients) == ["peer-b"]


def test_denials_extend_activity_and_missing_peers_fail_closed():
    clock = Clock()
    quota = limiter(clock, max_clients=1)
    assert quota.retry_after(None) == 1
    assert not quota._clients
    assert quota.retry_after("peer-a") is None
    assert quota.retry_after("peer-a") is None
    assert quota.retry_after("peer-a") == 1
    clock.now = 9
    assert quota.retry_after("peer-a") is None
    clock.now = 11
    assert quota.retry_after("peer-b") is not None
    assert len(quota._clients) == 1


def test_admission_is_atomic_between_threads():
    clock = Clock()
    quota = limiter(clock, per_ip_burst=5, global_burst=5)
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(quota.retry_after, ["same-peer"] * 50))
    assert results.count(None) == 5
    assert all(value is None or value > 0 for value in results)


@pytest.mark.parametrize("field,value", [
    ("per_ip_burst", 0), ("global_burst", True), ("max_clients", -1),
    ("per_ip_per_minute", float("nan")), ("global_per_minute", float("inf")),
    ("client_ttl_seconds", 0), ("per_ip_per_minute", 1e-323),
])
def test_invalid_config_fails_closed(field, value):
    with pytest.raises(ValueError):
        CatalogRateLimitConfig(**{field: value})


def test_settings_are_loaded_from_environment():
    config = CatalogRateLimitConfig.from_env({"CATALOG_ANONYMOUS_PER_IP_BURST": "3",
                                              "CATALOG_ANONYMOUS_GLOBAL_PER_MINUTE": "30"})
    assert config.per_ip_burst == 3 and config.global_per_minute == 30
    with pytest.raises(ValueError):
        CatalogRateLimitConfig.from_env({"CATALOG_ANONYMOUS_MAX_CLIENTS": "invalid"})


@pytest.fixture
def http(monkeypatch):
    clock = Clock()
    quota = limiter(clock, per_ip_burst=1, global_burst=1)
    identity, catalog = Identity(), FakeCatalog()
    monkeypatch.setattr(gateway, "identity_client", identity)
    monkeypatch.setattr(gateway, "catalog_client", catalog)
    monkeypatch.setattr(gateway.app.state, "catalog_rate_limiter", quota)
    return TestClient(gateway.app), identity, catalog, clock


def test_http_rejection_has_standard_envelope_retry_after_and_no_grpc_call(http):
    client, _, catalog, clock = http
    assert client.get("/api/v1/catalog/plants").status_code == 200
    response = client.get("/api/v1/catalog/overview")
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limited"
    assert int(response.headers["Retry-After"]) == 1
    assert len(catalog.calls) == 1
    clock.now += 1
    assert client.get("/api/v1/catalog/overview").status_code == 200


def test_forwarded_headers_cannot_choose_a_fresh_bucket(http):
    client, _, catalog, _ = http
    assert client.get("/api/v1/catalog/plants", headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 200
    response = client.get("/api/v1/catalog/plants", headers={
        "X-Forwarded-For": "192.0.2.2", "Forwarded": "for=192.0.2.3"})
    assert response.status_code == 429
    assert len(catalog.calls) == 1


@pytest.mark.parametrize("account", ["user", "guest"])
def test_verified_accounts_are_not_subject_to_the_anonymous_quota(http, account):
    client, identity, _, _ = http
    assert client.get("/api/v1/catalog/plants").status_code == 200
    identity.account = account
    for _ in range(3):
        assert client.get("/api/v1/catalog/plants", headers=HEADERS).status_code == 200


def test_invalid_identity_is_not_downgraded_or_rate_limited(http, monkeypatch):
    client, identity, catalog, _ = http
    assert client.get("/api/v1/catalog/plants").status_code == 200

    def reject(*args, **kwargs):
        raise Error(grpc.StatusCode.UNAUTHENTICATED)

    monkeypatch.setattr(identity, "GetUser", reject)
    assert client.get("/api/v1/catalog/plants", headers=HEADERS).status_code == 401
    assert len(catalog.calls) == 1


def test_module_authorization_precedes_rate_limiting(http, monkeypatch):
    client, _, catalog, _ = http
    assert client.get("/api/v1/catalog/plants").status_code == 200
    monkeypatch.setattr(gateway, "GUEST_ENABLED_MODULES", set())
    assert client.get("/api/v1/catalog/plants").status_code == 403
    assert len(catalog.calls) == 1
