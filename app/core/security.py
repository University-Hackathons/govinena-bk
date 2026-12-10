"""Per-process rate limiting and baseline security headers (pure ASGI middleware)."""

import hashlib
import math
from collections import OrderedDict
from time import monotonic

from app.core.errors import error_response

# Endpoints that run the agent, routing or comparisons, or accept uploads.
EXPENSIVE = (
    ("POST", "/api/v1/agent/recommendations"),
    ("POST", "/api/v1/agent/runs/"),
    ("POST", "/api/v1/comparisons"),
    ("POST", "/api/v1/logistics"),
    ("POST", "/api/v1/crop-risk"),
    ("POST", "/api/v1/prices/imports"),
    ("POST", "/api/v1/monitoring"),
)
EXEMPT = ("/health", "/ready")


class TokenBuckets:
    """Fixed-memory token buckets keyed by client; least recently used keys are evicted."""

    def __init__(self, per_minute: int, max_keys: int = 10_000, clock=monotonic):
        self.capacity, self.rate = per_minute, per_minute / 60
        self.max_keys, self.clock = max_keys, clock
        self.buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def take(self, key: str) -> float:
        """Return 0 when allowed, otherwise seconds until the next token."""
        now = self.clock()
        tokens, updated = self.buckets.pop(key, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - updated) * self.rate)
        allowed = tokens >= 1
        self.buckets[key] = (tokens - 1 if allowed else tokens, now)
        while len(self.buckets) > self.max_keys:
            self.buckets.popitem(last=False)
        return 0 if allowed else (1 - tokens) / self.rate


def client_key(scope) -> str:
    """A hashed bearer token identifies a signed-in client; otherwise the client address.

    Only a truncated hash is kept in memory, never the token itself.
    """
    for name, value in scope.get("headers", []):
        if name == b"authorization" and value[:7].lower() == b"bearer ":
            return "t:" + hashlib.sha256(value[7:]).hexdigest()[:24]
    client = scope.get("client")
    return "ip:" + (client[0] if client else "unknown")


class RateLimitMiddleware:
    def __init__(self, app, settings):
        self.app, self.enabled = app, settings.rate_limiting
        self.general = TokenBuckets(settings.rate_limit_per_minute)
        self.expensive = TokenBuckets(settings.rate_limit_expensive_per_minute)

    async def __call__(self, scope, receive, send):
        if not self.enabled or scope["type"] != "http" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        path, method = scope["path"], scope["method"]
        if path in EXEMPT:
            await self.app(scope, receive, send)
            return
        key = client_key(scope)
        wait = self.general.take(key)
        if not wait and any(method == m and path.startswith(p) for m, p in EXPENSIVE):
            wait = self.expensive.take(key)
        if wait:
            response = error_response(
                429,
                "rate_limited",
                "Too many requests. Please wait and try again.",
                headers={"Retry-After": str(max(1, math.ceil(wait))), "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    def __init__(self, app, settings):
        self.app = app
        self.headers = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"cross-origin-resource-policy", b"same-site"),
        ]
        if settings.environment == "production":
            self.headers.append(
                (b"strict-transport-security", b"max-age=31536000; includeSubDomains")
            )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message):
            if message["type"] == "http.response.start":
                existing = {name.lower() for name, _ in message.get("headers", [])}
                message.setdefault("headers", []).extend(
                    (name, value) for name, value in self.headers if name not in existing
                )
            await send(message)

        await self.app(scope, receive, with_headers)
