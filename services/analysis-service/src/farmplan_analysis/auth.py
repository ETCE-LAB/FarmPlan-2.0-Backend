"""Signed internal caller context (ADR 0007), verified locally by Analysis.

Callers attach `x-farmplan-caller: v1.<claims>.<signature>` metadata signed with the shared
`INTERNAL_AUTH_SECRET` (HMAC-SHA256). The verification logic mirrors
`services/catalog-service/src/farmplan_catalog/auth.py`; keep both in sync until a shared
package exists. Client-supplied identities in request messages are never trusted.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass

METADATA_KEY = "x-farmplan-caller"
AUDIENCE = "farmplan-internal"
MAX_LIFETIME_SECONDS = 300
CLOCK_LEEWAY_SECONDS = 30
ACCOUNT_TYPES = {"user", "guest", "service", "anonymous"}
ROLES = {"user", "moderator", "admin", "guest", "service", "anonymous"}
ANONYMOUS_SUBJECT = "anonymous"
_SERVICE_NAME = re.compile(r"^[a-z][a-z0-9-]{1,62}$")


class Unauthenticated(Exception):
    pass


class PermissionDenied(Exception):
    pass


@dataclass(frozen=True)
class Caller:
    subject: str
    account_type: str
    role: str
    service: str | None = None

    @property
    def is_registered_user(self) -> bool:
        return self.account_type == "user"

    @property
    def is_admin(self) -> bool:
        return self.account_type == "user" and self.role == "admin"

    @property
    def is_moderator(self) -> bool:
        return self.account_type == "user" and self.role in ("moderator", "admin")

    @property
    def is_anonymous(self) -> bool:
        return self.account_type == "anonymous"

    @property
    def is_service(self) -> bool:
        return self.account_type == "service"

    @property
    def user_id(self) -> uuid.UUID | None:
        return uuid.UUID(self.subject) if self.account_type in ("user", "guest") else None

    def scope(self) -> dict:
        """Authorization scope bound into pagination tokens."""
        return {"sub": self.subject, "typ": self.account_type, "role": self.role}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(secret: bytes, body: str) -> str:
    return _b64(hmac.new(secret, b"v1." + body.encode("ascii"), hashlib.sha256).digest())


def sign_caller(secret: bytes, subject: str, account_type: str, role: str, service: str,
                lifetime: int = 60, now: int | None = None) -> str:
    issued = int(time.time() if now is None else now)
    claims = {"sub": subject, "typ": account_type, "role": role, "svc": service,
              "aud": AUDIENCE, "iat": issued, "exp": issued + lifetime}
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"v1.{body}.{_signature(secret, body)}"


def verify_caller(secret: bytes, token: str | None, now: float | None = None) -> Caller:
    if not token or len(token) > 2048:
        raise Unauthenticated("missing caller context")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise Unauthenticated("malformed caller context")
    body, signature = parts[1], parts[2]
    if not hmac.compare_digest(signature, _signature(secret, body)):
        raise Unauthenticated("invalid caller signature")
    try:
        claims = json.loads(_unb64(body))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise Unauthenticated("malformed caller context") from None
    current = time.time() if now is None else now
    try:
        issued, expires = claims["iat"], claims["exp"]
        if (claims["aud"] != AUDIENCE or not isinstance(issued, int) or not isinstance(expires, int)
                or isinstance(issued, bool) or isinstance(expires, bool)
                or expires - issued > MAX_LIFETIME_SECONDS or expires <= issued
                or issued > current + CLOCK_LEEWAY_SECONDS or expires < current - CLOCK_LEEWAY_SECONDS):
            raise Unauthenticated("expired caller context")
        account_type, role, subject = claims["typ"], claims["role"], claims["sub"]
        service = claims.get("svc")
    except (KeyError, TypeError):
        raise Unauthenticated("malformed caller context") from None
    if account_type not in ACCOUNT_TYPES or role not in ROLES or not isinstance(subject, str):
        raise Unauthenticated("invalid caller claims")
    if account_type == "service":
        if role != "service" or not _SERVICE_NAME.fullmatch(subject):
            raise Unauthenticated("invalid service caller")
    elif account_type == "anonymous":
        if role != "anonymous" or subject != ANONYMOUS_SUBJECT:
            raise Unauthenticated("invalid anonymous caller")
    else:
        try:
            subject = str(uuid.UUID(subject))
        except ValueError:
            raise Unauthenticated("invalid caller subject") from None
        if account_type == "guest" and role != "guest":
            raise Unauthenticated("invalid guest role")
        if account_type == "user" and role not in ("user", "moderator", "admin"):
            raise Unauthenticated("invalid user role")
    if service is not None and (not isinstance(service, str) or not _SERVICE_NAME.fullmatch(service)):
        raise Unauthenticated("invalid caller service")
    return Caller(subject=subject, account_type=account_type, role=role, service=service)


# ----- Authorization rules for Analysis resources -----

def require_service(caller: Caller, allowed: frozenset[str]) -> None:
    """Archive registration is an internal side effect of Farm writes, never a user action."""
    if not caller.is_service or caller.subject not in allowed:
        raise PermissionDenied("an allow-listed internal service is required")


def require_service_or_registered(caller: Caller, allowed: frozenset[str]) -> None:
    if caller.is_registered_user:
        return
    require_service(caller, allowed)
