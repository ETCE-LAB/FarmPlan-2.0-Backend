"""Bounded, anonymous-only Catalog protection, local to one gateway process.

Each process/worker/replica has independent buckets; restarts reset them. This is
not a distributed quota or protection for Identity verification itself. Verified
registered users and guest sessions are deliberately exempt (not anonymous).

Environment settings (all strictly positive; invalid settings fail startup):
CATALOG_ANONYMOUS_PER_IP_PER_MINUTE=120, CATALOG_ANONYMOUS_PER_IP_BURST=120,
CATALOG_ANONYMOUS_GLOBAL_PER_MINUTE=600, CATALOG_ANONYMOUS_GLOBAL_BURST=600,
CATALOG_ANONYMOUS_MAX_CLIENTS=10000, CATALOG_ANONYMOUS_CLIENT_TTL_SECONDS=300.
There is no disable switch. TTL is extended to at least a full per-IP refill so
expiry cannot reset a depleted bucket early. At capacity, unknown peers are denied
with a Retry-After capped at 60 seconds; active clients are never evicted early.
No peer addresses are logged, included in errors, or used as metric labels.

Only the ASGI transport peer (request.client.host) is used, never Forwarded or
X-Forwarded-For headers. Missing peers fail closed. Reverse proxies share their
peer quota. Deploy with proxy-header rewriting DISABLED (e.g. uvicorn
--no-proxy-headers), including middleware that rewrites scope['client']; otherwise
ASGI cannot distinguish the real peer from a forwarded address. Distributed or
trusted-proxy client quotas require separate edge enforcement, not this limiter.
"""

import math
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Callable, Mapping

from fastapi import HTTPException, Request


@dataclass(frozen=True)
class CatalogRateLimitConfig:
    per_ip_per_minute: float = 120
    per_ip_burst: int = 120
    global_per_minute: float = 600
    global_burst: int = 600
    max_clients: int = 10000
    client_ttl_seconds: float = 300

    def __post_init__(self):
        for name in ("per_ip_burst", "global_burst", "max_clients"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
        for name in ("per_ip_per_minute", "global_per_minute", "client_ttl_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive.")
        for burst, rate in ((self.per_ip_burst, self.per_ip_per_minute),
                            (self.global_burst, self.global_per_minute)):
            if rate / 60 == 0 or not math.isfinite(burst / (rate / 60)):
                raise ValueError("Bucket refill duration must be finite.")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None):
        env = os.environ if env is None else env
        prefix = "CATALOG_ANONYMOUS_"
        defaults = cls()
        values = {}
        for name in cls.__dataclass_fields__:
            convert = int if name in {"per_ip_burst", "global_burst", "max_clients"} else float
            values[name] = convert(env.get(prefix + name.upper(), str(getattr(defaults, name))))
        return cls(**values)


@dataclass
class _Bucket:
    tokens: float
    updated_at: float

    def refill(self, now: float, burst: int, rate: float):
        self.tokens = min(burst, self.tokens + (now - self.updated_at) * rate)
        self.updated_at = now


class CatalogRateLimiter:
    """Lock-protected token buckets; consume both or neither for each accepted read.

    The ordered store is bounded by max_clients. Its timestamps track every
    attempt, including denials, and expiration scans only the oldest entries.
    clock is injectable for tests and must have monotonic, finite readings.
    """

    def __init__(self, config: CatalogRateLimitConfig | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.config = config if config is not None else CatalogRateLimitConfig.from_env()
        self._clock = clock
        self._lock = Lock()
        self._clients: OrderedDict[str, _Bucket] = OrderedDict()
        self._global = _Bucket(self.config.global_burst, clock())
        self._ttl = max(self.config.client_ttl_seconds,
                        self.config.per_ip_burst / (self.config.per_ip_per_minute / 60))

    def retry_after(self, peer: str | None) -> int | None:
        """Return None on admission, otherwise positive Retry-After seconds.

        Missing transport peers fail closed without allocating state. Saturation
        denies new peers rather than granting fresh bursts via LRU eviction.
        """
        if not peer:
            return 1
        with self._lock:
            now = self._clock()
            config = self.config
            while self._clients:
                oldest = next(iter(self._clients))
                if now - self._clients[oldest].updated_at < self._ttl:
                    break
                self._clients.popitem(last=False)

            global_rate = config.global_per_minute / 60
            self._global.refill(now, config.global_burst, global_rate)
            global_wait = max(0.0, (1 - self._global.tokens) / global_rate)
            bucket = self._clients.get(peer)
            if bucket is None:
                if global_wait:
                    return max(1, math.ceil(global_wait))
                if len(self._clients) >= config.max_clients:
                    oldest_bucket = next(iter(self._clients.values()))
                    return max(1, math.ceil(min(60, self._ttl - (now - oldest_bucket.updated_at))))
                bucket = _Bucket(config.per_ip_burst, now)
                self._clients[peer] = bucket
            else:
                self._clients.move_to_end(peer)

            rate = config.per_ip_per_minute / 60
            bucket.refill(now, config.per_ip_burst, rate)
            wait = max(global_wait, (1 - bucket.tokens) / rate)
            if wait > 0:
                return max(1, math.ceil(wait))
            bucket.tokens -= 1
            self._global.tokens -= 1
            return None


def enforce_anonymous_catalog_limit(request: Request, user) -> None:
    """Call ONLY after optional_user verification and Catalog module authorization.

    The reader resolves app.state dynamically so per-app/test replacements work
    even after route registration. Only Identity's account_type is consulted;
    request headers never choose an exemption or a source bucket.
    """
    if user.account_type != "anonymous":
        return
    peer = request.client.host if request.client is not None else None
    retry = request.app.state.catalog_rate_limiter.retry_after(peer)
    if retry is not None:
        raise HTTPException(429, "Too many requests.", headers={"Retry-After": str(retry)})
