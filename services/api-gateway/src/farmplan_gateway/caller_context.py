"""Signed caller context for internal gRPC calls (ADR 0007).

After Identity has verified the bearer token, the Gateway attaches a short-lived
`x-farmplan-caller: v1.<claims>.<HMAC-SHA256>` metadata entry signed with the shared
`INTERNAL_AUTH_SECRET`. Downstream services (Catalog) verify it locally and never trust
user ids or roles from request messages.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

METADATA_KEY = "x-farmplan-caller"
AUDIENCE = "farmplan-internal"
SERVICE_NAME = "api-gateway"
LIFETIME_SECONDS = 60
DEVELOPMENT_SECRET = "local-development-only-internal-auth-secret-change-me"


def load_secret(app_env: str) -> bytes:
    secret = os.environ.get("INTERNAL_AUTH_SECRET", "")
    if not secret and app_env in ("development", "test"):
        secret = DEVELOPMENT_SECRET
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("INTERNAL_AUTH_SECRET must contain at least 32 bytes.")
    if app_env == "production" and secret == DEVELOPMENT_SECRET:
        raise RuntimeError("Production must use a unique INTERNAL_AUTH_SECRET.")
    return secret.encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign(secret: bytes, subject: str, account_type: str, role: str, now: int | None = None) -> str:
    issued = int(time.time() if now is None else now)
    claims = {"sub": subject, "typ": account_type, "role": role, "svc": SERVICE_NAME, "aud": AUDIENCE,
              "iat": issued, "exp": issued + LIFETIME_SECONDS}
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64(hmac.new(secret, b"v1." + body.encode("ascii"), hashlib.sha256).digest())
    return f"v1.{body}.{signature}"


ANONYMOUS = "anonymous"


def metadata_for(secret: bytes, user) -> tuple[tuple[str, str], ...]:
    """Caller metadata for an Identity-verified user profile, or for an anonymous request."""
    if user.account_type == ANONYMOUS:
        return ((METADATA_KEY, sign(secret, ANONYMOUS, ANONYMOUS, ANONYMOUS)),)
    account_type = user.account_type if user.account_type in ("user", "guest") else "user"
    role = "guest" if account_type == "guest" else (user.role if user.role in ("user", "moderator", "admin") else "user")
    return ((METADATA_KEY, sign(secret, user.user_id, account_type, role)),)
