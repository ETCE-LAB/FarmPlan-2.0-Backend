"""Signed service caller context for Farm's outgoing internal gRPC calls (ADR 0007).

Mirrors `services/api-gateway/src/farmplan_gateway/caller_context.py`; Farm signs as the
service `farm-service` (typ=service, role=service), never on behalf of a user.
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
SERVICE_NAME = "farm-service"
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


def service_metadata(secret: bytes, now: int | None = None) -> tuple[tuple[str, str], ...]:
    issued = int(time.time() if now is None else now)
    claims = {"sub": SERVICE_NAME, "typ": "service", "role": "service", "svc": SERVICE_NAME,
              "aud": AUDIENCE, "iat": issued, "exp": issued + LIFETIME_SECONDS}
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64(hmac.new(secret, b"v1." + body.encode("ascii"), hashlib.sha256).digest())
    return ((METADATA_KEY, f"v1.{body}.{signature}"),)
