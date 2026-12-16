"""Identity gRPC service: account registration, login and anonymous sessions."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import NoReturn
from urllib.parse import urlparse

import asyncpg
import grpc
from grpc import aio

from identity.v1 import identity_pb2, identity_pb2_grpc
from .health import create_health

DATABASE_URL = os.environ["DATABASE_URL"]
JWT_SECRET_TEXT = os.environ["JWT_SECRET"]
JWT_SECRET = JWT_SECRET_TEXT.encode("utf-8")
APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
TOKEN_ISSUER = os.environ.get("TOKEN_ISSUER", "farmplan-identity")
DEVELOPMENT_JWT_SECRET = "local-development-only-change-this-secret"
if len(JWT_SECRET) < 32:
    raise RuntimeError("JWT_SECRET must contain at leeast 32 bytes.")
if APP_ENV == "production" and JWT_SECRET_TEXT == DEVELOPMENT_JWT_SECRET:
    raise RuntimeError("Production must use a unique JWT_SECRET supplied by the deployment environment.")
if APP_ENV == "production" and urlparse(DATABASE_URL).password == "farmplan-dev-only":
    raise RuntimeError("Production must use a unique PostgreSQL password supplied by the deployment environment.")
if APP_ENV not in {"development", "test", "production"}:
    raise RuntimeError("APP_ENV must be development, test, or production.")
# Optional one-time token protecting first-start setup against whoever reaches a fresh
# instance first. Required in production while setup is pending (see CompleteSetup).
SETUP_TOKEN = os.environ.get("SETUP_TOKEN", "")
if SETUP_TOKEN and len(SETUP_TOKEN.encode("utf-8")) < 16:
    raise RuntimeError("SETUP_TOKEN must contain at least 16 bytes.")
ROLES = ("user", "moderator", "admin")
# Transaction-scoped advisory lock serializing role changes and admin deletions, so two
# admins demoting each other cannot deadlock or both succeed.
ROLE_CHANGE_LOCK = 0x49444E54
EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
DEFAULT_USER_PAGE_SIZE = 50
MAX_USER_PAGE_SIZE = 200


async def abort(context, code: grpc.StatusCode, details: str) -> NoReturn:
    await context.abort(code, details)
    raise AssertionError("gRPC context.abort returned unexpectedly")


async def abort_reason(context, code: grpc.StatusCode, reason: str, message: str) -> NoReturn:
    """Abort with a machine-readable reason the Gateway forwards as an error detail code."""
    await abort(context, code, json.dumps({"reason": reason, "message": message}))


def _iso(value) -> str:
    return value.isoformat().replace("+00:00", "Z") if value is not None else ""


def _encode_cursor(email: str) -> str:
    return _b64encode(email.encode("utf-8"))


def _decode_cursor(token: str) -> str:
    if len(token) > 700:
        raise ValueError("page token too long")
    value = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True).decode("utf-8")
    if not value:
        raise ValueError("empty page token")
    return value


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def issue_token(user_id: str, account_type: str, token_version: int = 0) -> str:
    try:
        uuid.UUID(user_id)
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError("Token subject must be a UUID.") from error
    if account_type not in {"user", "guest"}:
        raise ValueError("Token account type is invalid.")
    now = int(time.time())
    header = _b64encode(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64encode(
        json.dumps(
            {
                "sub": user_id,
                "ver": token_version,
                "account_type": account_type,
                "iss": TOKEN_ISSUER,
                "iat": now,
                "exp": now + (86400 if account_type == "guest" else 3600),
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(JWT_SECRET, signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64encode(signature)}"


def verify_token(token: str) -> dict[str, object]:
    try:
        if not isinstance(token, str) or len(token) > 8192:
            raise ValueError("Invalid token length")
        header_part, payload, signature = token.split(".")
        header = json.loads(base64.urlsafe_b64decode(header_part + "=" * (-len(header_part) % 4)))
        if not isinstance(header, dict) or header.get("alg") != "HS256" or header.get("typ") != "JWT":
            raise ValueError("Unsupported token header")
        signing_input = f"{header_part}.{payload}".encode("ascii")
        expected = _b64encode(hmac.new(JWT_SECRET, signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid signature")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict):
            raise TypeError("Invalid token claims")
        now = int(time.time())
        issued_at = claims.get("iat")
        expires_at = claims.get("exp")
        if (claims.get("iss") != TOKEN_ISSUER
                or claims.get("account_type") not in {"user", "guest"}
                or not isinstance(issued_at, int) or isinstance(issued_at, bool)
                or not isinstance(expires_at, int) or isinstance(expires_at, bool)
                or issued_at > now + 60 or expires_at <= now or expires_at <= issued_at):
            raise ValueError("Expired or invalid token claims")
        uuid.UUID(str(claims["sub"]))
        return claims
    except (ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError, OverflowError, binascii.Error) as error:
        raise ValueError("Invalid access token") from error


def hash_password(password: str, salt: bytes | None = None) -> str:
    actual_salt = salt or secrets.token_bytes(16)
    password_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), actual_salt, 310_000)
    return f"{_b64encode(actual_salt)}${_b64encode(password_hash)}"


def verify_password(password: str, encoded_hash: str) -> bool:
    try:
        salt_text, hash_text = encoded_hash.split("$", 1)
        salt = base64.urlsafe_b64decode(salt_text + "=" * (-len(salt_text) % 4))
        expected = base64.urlsafe_b64decode(hash_text + "=" * (-len(hash_text) % 4))
    except (ValueError, TypeError, binascii.Error):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return hmac.compare_digest(actual, expected)


DUMMY_PASSWORD_HASH = hash_password("nonexistent-account-dummy-password")


class IdentityService(identity_pb2_grpc.IdentityServiceServicer):
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @staticmethod
    async def _account_fields(request, context):
        email = request.email.strip().lower()
        if len(email) > 320 or not EMAIL_PATTERN.fullmatch(email):
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "A valid email address is required.")
        if not 12 <= len(request.password) <= 256:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "Password must be between 12 and 256 characters.")
        display_name = request.display_name.strip()
        if not display_name or len(display_name) > 120:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "Display name must be between 1 and 120 characters.")
        return email, display_name

    @staticmethod
    async def _instance(db, lock: str = ""):
        """The single settings row; created on demand so a missing seed never opens setup twice."""
        await db.execute("INSERT INTO identity_instance (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
        return await db.fetchrow(
            "SELECT setup_completed_at, public_registration_enabled, updated_at FROM identity_instance WHERE id = 1"
            + (f" FOR {lock}" if lock else ""))

    async def _create_account(self, db, email, display_name, password_hash, role="user"):
        user_id = uuid.uuid4()
        await db.execute(
            "INSERT INTO users (id, email, display_name, password_hash, role) VALUES ($1, $2, $3, $4, $5)",
            user_id, email, display_name, password_hash, role,
        )
        row = await db.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
        return await self._persist_session(db, row)

    async def Register(self, request, context):
        email, display_name = await self._account_fields(request, context)
        password_hash = await asyncio.to_thread(hash_password, request.password)
        try:
            async with self.pool.acquire() as db:
                async with db.transaction():
                    # FOR SHARE serializes with CompleteSetup/UpdateInstanceSettings (FOR UPDATE).
                    instance = await self._instance(db, "SHARE")
                    if instance is None or instance["setup_completed_at"] is None:
                        await abort_reason(context, grpc.StatusCode.FAILED_PRECONDITION, "setup_required",
                                           "The first administrator must be created before registration opens.")
                    if not instance["public_registration_enabled"]:
                        await abort_reason(context, grpc.StatusCode.PERMISSION_DENIED, "registration_disabled",
                                           "Public registration is disabled.")
                    response = await self._create_account(db, email, display_name, password_hash)
        except asyncpg.UniqueViolationError:
            await abort(context, grpc.StatusCode.ALREADY_EXISTS, "An account with this email already exists.")
        return response

    async def Login(self, request, context):
        email = request.email.strip().lower()
        if (not 1 <= len(request.password) <= 256
                or len(email) > 320
                or not EMAIL_PATTERN.fullmatch(email)):
            await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid email or password.")
        row = await self.pool.fetchrow(
            "SELECT id, password_hash FROM users WHERE email = $1", email
        )
        encoded_hash = row["password_hash"] if row is not None else DUMMY_PASSWORD_HASH
        password_matches = await asyncio.to_thread(verify_password, request.password, encoded_hash)
        if row is None or not password_matches:
            await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid email or password.")
        return await self._new_session(str(row["id"]), context, row["password_hash"])

    async def CreateGuestSession(self, request, context):
        return self._auth_response(str(uuid.uuid4()), "guest")

    async def GetUser(self, request, context):
        try:
            claims = verify_token(request.access_token)
        except ValueError:
            await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid or expired access token.")
        user_id = str(claims["sub"])
        account_type = str(claims["account_type"])
        if account_type == "guest":
            return identity_pb2.UserProfile(
                user_id=user_id, display_name="Guest", account_type="guest", role="guest",
                created_at=datetime.fromtimestamp(claims["iat"], timezone.utc).isoformat().replace("+00:00", "Z"),
                updated_at=datetime.fromtimestamp(claims["iat"], timezone.utc).isoformat().replace("+00:00", "Z")
            )
        row = await self._authenticated(request.access_token, context)
        return self._profile(row)

    @staticmethod
    def _profile(row):
        return identity_pb2.UserProfile(
            user_id=str(row["id"]), email=row["email"],
            display_name=row["display_name"], account_type="user",
            role=row.get("role") or "user",
            created_at=row["created_at"].isoformat().replace("+00:00", "Z"),
            updated_at=row["updated_at"].isoformat().replace("+00:00", "Z"),
        )

    async def _authenticated(self, token, context, connection=None):
        try:
            claims = verify_token(token)
        except ValueError:
            await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid or expired access token.")
        if claims["account_type"] != "user":
            await abort(context, grpc.StatusCode.PERMISSION_DENIED, "A registered account is required.")
        db = connection if connection is not None else self.pool
        row = await db.fetchrow("SELECT * FROM users WHERE id = $1" +
                                (" FOR UPDATE" if connection is not None else ""), uuid.UUID(claims["sub"]))
        if row is None or claims.get("ver", 0) != row["token_version"]:
            await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid or expired access token.")
        return row

    async def _new_session(self, user_id, context, password_hash=None):
        async with self.pool.acquire() as db:
            async with db.transaction():
                row = await db.fetchrow("SELECT * FROM users WHERE id = $1 FOR UPDATE", uuid.UUID(user_id))
                if row is None or (password_hash is not None and row["password_hash"] != password_hash):
                    await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Account credentials changed.")
                return await self._persist_session(db, row)

    async def _persist_session(self, db, row):
        refresh = secrets.token_urlsafe(48)
        await db.execute("INSERT INTO identity_refresh_tokens (token_hash, user_id, expires_at) "
                         "VALUES ($1, $2, now() + interval '30 days')",
                         hashlib.sha256(refresh.encode()).hexdigest(), row["id"])
        return identity_pb2.AuthResponse(
            access_token=issue_token(str(row["id"]), "user", row["token_version"]),
            token_type="Bearer", user_id=str(row["id"]), account_type="user",
            expires_in=3600, user=self._profile(row), refresh_token=refresh,
            refresh_expires_in=30 * 86400,
        )

    @staticmethod
    def _refresh_hash(token):
        if not 32 <= len(token) <= 256:
            return ""
        return hashlib.sha256(token.encode()).hexdigest()

    async def Refresh(self, request, context):
        token_hash = self._refresh_hash(request.refresh_token)
        async with self.pool.acquire() as db:
            async with db.transaction():
                # Lock the user before consuming the token, matching password/delete lock order.
                row = await db.fetchrow(
                    "SELECT u.* FROM users u JOIN identity_refresh_tokens r ON r.user_id = u.id "
                    "WHERE r.token_hash = $1 AND r.expires_at > now() FOR UPDATE OF u", token_hash)
                if row is None:
                    await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid or expired refresh token.")
                consumed = await db.fetchrow(
                    "DELETE FROM identity_refresh_tokens WHERE token_hash = $1 AND expires_at > now() RETURNING user_id", token_hash)
                if consumed is None:
                    await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid or expired refresh token.")
                return await self._persist_session(db, row)

    async def Logout(self, request, context):
        await self.pool.execute("DELETE FROM identity_refresh_tokens WHERE token_hash = $1",
                                self._refresh_hash(request.refresh_token))
        return identity_pb2.EmptyResponse()

    async def UpdateProfile(self, request, context):
        if request.HasField("display_name") and not 1 <= len(request.display_name.strip()) <= 120:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "Display name must be between 1 and 120 characters.")
        async with self.pool.acquire() as db:
            async with db.transaction():
                row = await self._authenticated(request.access_token, context, db)
                if request.HasField("display_name"):
                    row = await db.fetchrow("UPDATE users SET display_name = $2, updated_at = now() WHERE id = $1 RETURNING *",
                                            row["id"], request.display_name.strip())
                return self._profile(row)

    async def ChangePassword(self, request, context):
        if not 12 <= len(request.new_password) <= 256 or not 1 <= len(request.current_password) <= 256:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "Invalid password length.")
        new_hash = await asyncio.to_thread(hash_password, request.new_password)
        async with self.pool.acquire() as db:
            async with db.transaction():
                row = await self._authenticated(request.access_token, context, db)
                if not await asyncio.to_thread(verify_password, request.current_password, row["password_hash"]):
                    await abort(context, grpc.StatusCode.UNAUTHENTICATED, "Invalid current password.")
                await db.execute("UPDATE users SET password_hash = $2, token_version = token_version + 1, updated_at = now() WHERE id = $1", row["id"], new_hash)
                await db.execute("DELETE FROM identity_refresh_tokens WHERE user_id = $1", row["id"])
        return identity_pb2.EmptyResponse()

    async def DeleteSelf(self, request, context):
        async with self.pool.acquire() as db:
            async with db.transaction():
                await db.execute("SELECT pg_advisory_xact_lock($1)", ROLE_CHANGE_LOCK)
                row = await self._authenticated(request.access_token, context, db)
                if row.get("role") == "admin":
                    await self._require_other_admin(db, row["id"], context)
                await db.execute("DELETE FROM users WHERE id = $1", row["id"])
        return identity_pb2.EmptyResponse()

    # ----- first-start setup -----

    async def GetSetupStatus(self, request, context):
        async with self.pool.acquire() as db:
            instance = await self._instance(db)
        required = instance["setup_completed_at"] is None
        return identity_pb2.SetupStatus(
            setup_required=required,
            setup_token_required=required and (bool(SETUP_TOKEN) or APP_ENV == "production"),
            public_registration_enabled=instance["public_registration_enabled"] and not required,
        )

    async def CompleteSetup(self, request, context):
        if SETUP_TOKEN:
            if not hmac.compare_digest(request.setup_token.encode("utf-8"), SETUP_TOKEN.encode("utf-8")):
                await abort_reason(context, grpc.StatusCode.PERMISSION_DENIED, "invalid_setup_token",
                                   "The setup token is invalid.")
        elif APP_ENV == "production":
            await abort_reason(context, grpc.StatusCode.FAILED_PRECONDITION, "setup_token_not_configured",
                               "Production setup requires SETUP_TOKEN to be configured.")
        email, display_name = await self._account_fields(request, context)
        password_hash = await asyncio.to_thread(hash_password, request.password)
        try:
            async with self.pool.acquire() as db:
                async with db.transaction():
                    # Row lock: concurrent setup attempts serialize; only the first succeeds.
                    instance = await self._instance(db, "UPDATE")
                    if instance["setup_completed_at"] is not None:
                        await abort_reason(context, grpc.StatusCode.FAILED_PRECONDITION, "setup_completed",
                                           "Setup has already been completed.")
                    response = await self._create_account(db, email, display_name, password_hash, role="admin")
                    await db.execute(
                        "UPDATE identity_instance SET setup_completed_at = now(), public_registration_enabled = $1, "
                        "updated_at = now() WHERE id = 1",
                        request.public_registration_enabled if request.HasField("public_registration_enabled") else True)
        except asyncpg.UniqueViolationError:
            await abort(context, grpc.StatusCode.ALREADY_EXISTS, "An account with this email already exists.")
        print(json.dumps({"service": "identity-service", "event": "setup_completed",
                          "admin_user_id": response.user_id}), flush=True)
        return response

    # ----- administration -----

    async def _admin(self, token, context, connection=None):
        row = await self._authenticated(token, context, connection)
        if row.get("role") != "admin":
            await abort_reason(context, grpc.StatusCode.PERMISSION_DENIED, "admin_required",
                               "Administrator role required.")
        return row

    @staticmethod
    async def _require_other_admin(db, user_id, context):
        # Lock every admin row so concurrent demotions/deletions cannot remove the last admin.
        admins = await db.fetch("SELECT id FROM users WHERE role = 'admin' ORDER BY id FOR UPDATE")
        if not any(admin["id"] != user_id for admin in admins):
            await abort_reason(context, grpc.StatusCode.FAILED_PRECONDITION, "last_admin",
                               "At least one administrator must remain.")

    async def ListUsers(self, request, context):
        await self._admin(request.access_token, context)
        size = request.page_size or DEFAULT_USER_PAGE_SIZE
        if not 1 <= size <= MAX_USER_PAGE_SIZE:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, f"page_size must be between 1 and {MAX_USER_PAGE_SIZE}.")
        if request.role and request.role not in ROLES:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "Unknown role.")
        query = request.query.strip()
        if len(query) > 120:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "query must be at most 120 characters.")
        try:
            after = _decode_cursor(request.page_token) if request.page_token else None
        except (ValueError, UnicodeDecodeError, binascii.Error):
            await abort_reason(context, grpc.StatusCode.INVALID_ARGUMENT, "invalid_page_token", "Invalid page token.")
        pattern = None
        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
        rows = await self.pool.fetch(
            "SELECT * FROM users WHERE ($1::text IS NULL OR email > $1) AND ($2::text = '' OR role = $2) "
            "AND ($3::text IS NULL OR email ILIKE $3 OR display_name ILIKE $3) ORDER BY email LIMIT $4",
            after, request.role, pattern, size + 1)
        page = rows[:size]
        return identity_pb2.ListUsersResponse(
            users=[self._profile(row) for row in page],
            next_page_token=_encode_cursor(page[-1]["email"]) if len(rows) > size else "")

    async def SetUserRole(self, request, context):
        if request.role not in ROLES:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "Unknown role.")
        try:
            target_id = uuid.UUID(request.user_id)
        except ValueError:
            await abort(context, grpc.StatusCode.INVALID_ARGUMENT, "user_id must be a UUID.")
        async with self.pool.acquire() as db:
            async with db.transaction():
                await db.execute("SELECT pg_advisory_xact_lock($1)", ROLE_CHANGE_LOCK)
                admin = await self._admin(request.access_token, context, db)
                target = await db.fetchrow("SELECT * FROM users WHERE id = $1 FOR UPDATE", target_id)
                if target is None:
                    await abort(context, grpc.StatusCode.NOT_FOUND, "User not found.")
                if target["role"] == request.role:
                    return self._profile(target)
                if target["role"] == "admin":
                    await self._require_other_admin(db, target_id, context)
                row = await db.fetchrow("UPDATE users SET role = $2, updated_at = now() WHERE id = $1 RETURNING *",
                                        target_id, request.role)
        # Ids only; never log email addresses.
        print(json.dumps({"service": "identity-service", "event": "role_changed", "user_id": str(target_id),
                          "role": request.role, "changed_by": str(admin["id"])}), flush=True)
        return self._profile(row)

    @staticmethod
    def _settings(instance):
        return identity_pb2.InstanceSettings(
            public_registration_enabled=instance["public_registration_enabled"],
            setup_completed_at=_iso(instance["setup_completed_at"]), updated_at=_iso(instance["updated_at"]))

    async def GetInstanceSettings(self, request, context):
        await self._admin(request.access_token, context)
        async with self.pool.acquire() as db:
            return self._settings(await self._instance(db))

    async def UpdateInstanceSettings(self, request, context):
        async with self.pool.acquire() as db:
            async with db.transaction():
                await self._admin(request.access_token, context, db)
                instance = await self._instance(db, "UPDATE")
                if request.HasField("public_registration_enabled"):
                    instance = await db.fetchrow(
                        "UPDATE identity_instance SET public_registration_enabled = $1, updated_at = now() WHERE id = 1 "
                        "RETURNING setup_completed_at, public_registration_enabled, updated_at",
                        request.public_registration_enabled)
                return self._settings(instance)

    @staticmethod
    def _auth_response(user_id: str, account_type: str):
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return identity_pb2.AuthResponse(
            access_token=issue_token(user_id, account_type), token_type="Bearer",
            user_id=user_id, account_type=account_type, expires_in=86400,
            user=identity_pb2.UserProfile(user_id=user_id, display_name="Guest",
                                          account_type="guest", role="guest", created_at=now, updated_at=now),
        )


async def serve() -> None:
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)

    server = aio.server()
    identity_pb2_grpc.add_IdentityServiceServicer_to_server(IdentityService(pool), server)
    diagnostics = create_health(pool)
    diagnostics.register(server)
    server.add_insecure_port("[::]:50051")
    try:
        await server.start()
        print(json.dumps({"service": "identity-service", "event": "started", "port": 50051}), flush=True)
        await server.wait_for_termination()
    finally:
        await diagnostics.shutdown()
        try:
            await server.stop(grace=5)
        finally:
            await pool.close()


if __name__ == "__main__":
    asyncio.run(serve())
