"""First-start setup, roles and instance settings against a real PostgreSQL database.

Requires IDENTITY_TEST_DATABASE_URL (or CATALOG_TEST_DATABASE_URL) pointing at a
disposable server where the user may create databases; skipped otherwise.
"""
import asyncio
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import pytest_asyncio

from farmplan_identity import main as identity
from identity.v1 import identity_pb2

ADMIN_URL = os.environ.get("IDENTITY_TEST_DATABASE_URL") or os.environ.get("CATALOG_TEST_DATABASE_URL")
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
PASSWORD = "long-test-password-123"

pytestmark = [pytest.mark.skipif(not ADMIN_URL, reason="IDENTITY_TEST_DATABASE_URL is not set"),
              pytest.mark.asyncio(loop_scope="function")]


class RpcAborted(Exception):
    def __init__(self, code, details):
        super().__init__(details)
        self.code, self.details = code, details


class Context:
    async def abort(self, code, details):
        raise RpcAborted(code, details)


async def apply_migrations(url: str) -> None:
    connection = await asyncpg.connect(url)
    try:
        async with connection.transaction():
            for path in sorted(MIGRATIONS.glob("*.sql")):
                await connection.execute(path.read_text())
    finally:
        await connection.close()


@pytest_asyncio.fixture(loop_scope="function")
async def service():
    name = f"identity_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(ADMIN_URL)
    await admin.execute(f'CREATE DATABASE "{name}"')
    parts = urlsplit(ADMIN_URL)
    url = urlunsplit(parts._replace(path=f"/{name}"))
    pool = None
    try:
        await apply_migrations(url)
        await apply_migrations(url)  # repeatable
        pool = await asyncpg.create_pool(url, min_size=1, max_size=5)
        yield identity.IdentityService(pool)
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


def setup_request(email="admin@example.test", **extra):
    return identity_pb2.CompleteSetupRequest(email=email, password=PASSWORD, display_name="Admin", **extra)


def register_request(email):
    return identity_pb2.RegisterRequest(email=email, password=PASSWORD, display_name="Grower")


async def expect(code, reason, call):
    with pytest.raises(RpcAborted) as error:
        await call
    assert error.value.code.name == code
    if reason:
        assert reason in error.value.details
    return error.value


async def test_first_start_setup_creates_admin_exactly_once(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "")
    status = await service.GetSetupStatus(identity_pb2.GetSetupStatusRequest(), Context())
    assert status.setup_required and not status.setup_token_required and not status.public_registration_enabled
    await expect("FAILED_PRECONDITION", "setup_required", service.Register(register_request("early@example.test"), Context()))

    auth = await service.CompleteSetup(setup_request(public_registration_enabled=True), Context())
    assert auth.user.role == "admin" and auth.access_token and auth.refresh_token
    status = await service.GetSetupStatus(identity_pb2.GetSetupStatusRequest(), Context())
    assert not status.setup_required and status.public_registration_enabled
    await expect("FAILED_PRECONDITION", "setup_completed",
                 service.CompleteSetup(setup_request("second@example.test"), Context()))
    user = await service.Register(register_request("grower@example.test"), Context())
    assert user.user.role == "user"


async def test_concurrent_setup_attempts_create_one_admin(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "")
    results = await asyncio.gather(*(service.CompleteSetup(setup_request(f"admin{i}@example.test"), Context())
                                     for i in range(4)), return_exceptions=True)
    assert sum(1 for r in results if isinstance(r, identity_pb2.AuthResponse)) == 1
    assert all(isinstance(r, RpcAborted) and "setup_completed" in r.details
               for r in results if not isinstance(r, identity_pb2.AuthResponse))
    assert await service.pool.fetchval("SELECT count(*) FROM users WHERE role = 'admin'") == 1


async def test_setup_token_is_enforced_when_configured(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "operator-provided-setup-token")
    status = await service.GetSetupStatus(identity_pb2.GetSetupStatusRequest(), Context())
    assert status.setup_token_required
    await expect("PERMISSION_DENIED", "invalid_setup_token", service.CompleteSetup(setup_request(setup_token="wrong"), Context()))
    auth = await service.CompleteSetup(setup_request(setup_token="operator-provided-setup-token"), Context())
    assert auth.user.role == "admin"


async def test_setup_can_start_with_registration_disabled_and_admin_toggles_it(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "")
    admin = await service.CompleteSetup(setup_request(public_registration_enabled=False), Context())
    await expect("PERMISSION_DENIED", "registration_disabled", service.Register(register_request("a@example.test"), Context()))
    settings = await service.UpdateInstanceSettings(identity_pb2.UpdateInstanceSettingsRequest(
        access_token=admin.access_token, public_registration_enabled=True), Context())
    assert settings.public_registration_enabled and settings.setup_completed_at
    user = await service.Register(register_request("a@example.test"), Context())
    await expect("PERMISSION_DENIED", "admin_required", service.UpdateInstanceSettings(
        identity_pb2.UpdateInstanceSettingsRequest(access_token=user.access_token, public_registration_enabled=False),
        Context()))
    unchanged = await service.GetInstanceSettings(identity_pb2.GetInstanceSettingsRequest(
        access_token=admin.access_token), Context())
    assert unchanged.public_registration_enabled


async def test_admin_changes_roles_and_last_admin_is_protected(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "")
    admin = await service.CompleteSetup(setup_request(), Context())
    grower = await service.Register(register_request("grower@example.test"), Context())
    await expect("PERMISSION_DENIED", "admin_required", service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=grower.access_token, user_id=grower.user_id, role="admin"), Context()))

    profile = await service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=admin.access_token, user_id=grower.user_id, role="moderator"), Context())
    assert profile.role == "moderator"
    # Roles are read live: the existing token reflects the change without re-login.
    assert (await service.GetUser(identity_pb2.GetUserRequest(access_token=grower.access_token), Context())).role == "moderator"

    await expect("FAILED_PRECONDITION", "last_admin", service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=admin.access_token, user_id=admin.user_id, role="user"), Context()))
    await expect("FAILED_PRECONDITION", "last_admin",
                 service.DeleteSelf(identity_pb2.DeleteSelfRequest(access_token=admin.access_token), Context()))

    await service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=admin.access_token, user_id=grower.user_id, role="admin"), Context())
    demoted = await service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=admin.access_token, user_id=admin.user_id, role="user"), Context())
    assert demoted.role == "user"
    await expect("PERMISSION_DENIED", "admin_required", service.ListUsers(identity_pb2.ListUsersRequest(
        access_token=admin.access_token), Context()))
    await expect("NOT_FOUND", None, service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=grower.access_token, user_id=str(uuid.uuid4()), role="user"), Context()))


async def test_concurrent_demotions_keep_one_admin(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "")
    first = await service.CompleteSetup(setup_request(), Context())
    second = await service.Register(register_request("second@example.test"), Context())
    await service.SetUserRole(identity_pb2.SetUserRoleRequest(
        access_token=first.access_token, user_id=second.user_id, role="admin"), Context())
    results = await asyncio.gather(
        service.SetUserRole(identity_pb2.SetUserRoleRequest(access_token=first.access_token, user_id=second.user_id,
                                                            role="user"), Context()),
        service.SetUserRole(identity_pb2.SetUserRoleRequest(access_token=second.access_token, user_id=first.user_id,
                                                            role="user"), Context()),
        return_exceptions=True)
    assert await service.pool.fetchval("SELECT count(*) FROM users WHERE role = 'admin'") == 1
    failures = [r for r in results if isinstance(r, Exception)]
    # The loser either lost the last-admin check or was demoted before it could act.
    assert len(failures) == 1 and isinstance(failures[0], RpcAborted)
    assert failures[0].code.name in ("FAILED_PRECONDITION", "PERMISSION_DENIED")


async def test_list_users_pages_filters_and_escapes_wildcards(service, monkeypatch):
    monkeypatch.setattr(identity, "SETUP_TOKEN", "")
    admin = await service.CompleteSetup(setup_request(), Context())
    for index in range(5):
        await service.Register(register_request(f"grower{index}@example.test"), Context())
    await service.Register(register_request("percent_100%@example.test"), Context())
    seen, token = [], ""
    while True:
        page = await service.ListUsers(identity_pb2.ListUsersRequest(
            access_token=admin.access_token, page_size=2, page_token=token), Context())
        seen += [user.email for user in page.users]
        token = page.next_page_token
        if not token:
            break
    assert seen == sorted(seen) and len(seen) == 7
    admins = await service.ListUsers(identity_pb2.ListUsersRequest(access_token=admin.access_token, role="admin"),
                                     Context())
    assert [user.email for user in admins.users] == ["admin@example.test"]
    literal = await service.ListUsers(identity_pb2.ListUsersRequest(access_token=admin.access_token, query="100%"),
                                      Context())
    assert [user.email for user in literal.users] == ["percent_100%@example.test"]
    wildcard = await service.ListUsers(identity_pb2.ListUsersRequest(access_token=admin.access_token, query="_"),
                                       Context())
    assert [user.email for user in wildcard.users] == ["percent_100%@example.test"]
    await expect("INVALID_ARGUMENT", "invalid_page_token", service.ListUsers(identity_pb2.ListUsersRequest(
        access_token=admin.access_token, page_token="%%%"), Context()))


async def test_migration_marks_existing_installations_with_an_admin_as_set_up():
    name = f"identity_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(ADMIN_URL)
    await admin.execute(f'CREATE DATABASE "{name}"')
    url = urlunsplit(urlsplit(ADMIN_URL)._replace(path=f"/{name}"))
    try:
        connection = await asyncpg.connect(url)
        try:
            for path in sorted(MIGRATIONS.glob("*.sql")):
                if path.name < "004":
                    await connection.execute(path.read_text())
            await connection.execute("INSERT INTO users (id, email, display_name, password_hash, role) "
                                     "VALUES ($1, 'old-admin@example.test', 'Old', 'x$y', 'admin')", uuid.uuid4())
            await connection.execute((MIGRATIONS / "004_instance_settings.sql").read_text())
            assert await connection.fetchval("SELECT setup_completed_at IS NOT NULL FROM identity_instance") is True
        finally:
            await connection.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
