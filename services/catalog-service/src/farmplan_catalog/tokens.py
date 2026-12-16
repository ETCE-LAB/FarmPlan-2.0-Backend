"""Opaque, tamper-resistant keyset pagination tokens.

A token carries the keyset position of the last returned row and a hash of everything
the page depends on (catalog version, filters, query, sort order and the caller's
authorization scope). Tokens are HMAC-SHA256 signed; a token presented with a different
binding, a modified payload or after expiry is rejected with `InvalidPageToken`.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time

MAX_TOKEN_LENGTH = 2048
TOKEN_VERSION = 1
_TOKEN_PART = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)


class InvalidPageToken(ValueError):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def binding_hash(binding: dict) -> str:
    return hashlib.sha256(canonical_json(binding).encode("utf-8")).hexdigest()[:32]


class PageTokenCodec:
    def __init__(self, secret: bytes, ttl_seconds: int = 86400, clock=time.time):
        if len(secret) < 32:
            raise ValueError("Page token secret must contain at least 32 bytes")
        self._secret = secret
        self._ttl = ttl_seconds
        self._clock = clock

    def _sign(self, body: str) -> str:
        return _b64(hmac.new(self._secret, b"pt1." + body.encode("ascii"), hashlib.sha256).digest())

    def encode(self, kind: str, binding: dict, position: list) -> str:
        payload = {"v": TOKEN_VERSION, "k": kind, "b": binding_hash(binding), "p": position, "t": int(self._clock())}
        body = _b64(canonical_json(payload).encode("utf-8"))
        return f"{body}.{self._sign(body)}"

    def decode(self, token: str, kind: str, binding: dict) -> list:
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH or token.count(".") != 1:
            raise InvalidPageToken("malformed")
        body, signature = token.split(".")
        if not _TOKEN_PART.fullmatch(body) or not _TOKEN_PART.fullmatch(signature):
            raise InvalidPageToken("malformed")
        if not hmac.compare_digest(signature, self._sign(body)):
            raise InvalidPageToken("signature")
        try:
            payload = json.loads(_unb64(body))
        except (ValueError, binascii.Error, UnicodeDecodeError):
            raise InvalidPageToken("malformed") from None
        if not isinstance(payload, dict) or payload.get("v") != TOKEN_VERSION or payload.get("k") != kind:
            raise InvalidPageToken("kind")
        if payload.get("b") != binding_hash(binding):
            raise InvalidPageToken("binding")
        issued = payload.get("t")
        if not isinstance(issued, int) or issued > self._clock() + 60 or self._clock() - issued > self._ttl:
            raise InvalidPageToken("expired")
        position = payload.get("p")
        if not isinstance(position, list):
            raise InvalidPageToken("malformed")
        return position
