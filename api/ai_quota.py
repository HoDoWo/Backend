"""Dynamic AI quota for the chat and ARCore endpoints.

Every signed-in user gets a 10-minute window of AI requests. The size of that
window is not fixed: it is derived from how many people are using the AI at
the same moment. With one or two users the full per-user allowance is
available; as more users join, the shared capacity is divided between them
(down to a floor), so a busy backend degrades gracefully instead of hitting
the provider quota and failing for everyone.

Only ``/api/chat``, ``/api/chat/stream`` and the AR camera endpoints
(``/api/ar/scan``, ``/api/guide/locate``) use this quota. The remaining AI
routes keep the plain slowapi limit configured in :mod:`config`.

The counters live in process memory, like the slowapi limiter: on Vercel each
instance keeps its own. That is enough to react to the load an instance is
serving; a shared store (Redis) would be needed for a single global count.
"""

from __future__ import annotations

import dataclasses
import functools
import math
import threading
import time
from typing import Any, Callable

import config
import fastapi
from fastapi import responses

CHAT_SCOPE = "chat"
AR_SCOPE = "ar"
SCOPES = (CHAT_SCOPE, AR_SCOPE)

# Replaced in tests to freeze time.
_now: Callable[[], float] = time.time


@dataclasses.dataclass(frozen=True)
class Quota:
    """Outcome of a quota check for one user and one scope."""

    scope: str
    limit: int
    used: int
    remaining: int
    reset_at: float
    window_seconds: int
    active_users: int
    allowed: bool

    @property
    def retry_after_seconds(self) -> int:
        return max(0, math.ceil(self.reset_at - _now()))

    def headers(self) -> dict[str, str]:
        """Quota headers sent with every limited response (2xx and 429)."""
        headers = {
            "X-AI-Limit-Scope": self.scope,
            "X-AI-Limit-Limit": str(self.limit),
            "X-AI-Limit-Remaining": str(self.remaining),
            "X-AI-Limit-Reset": str(int(self.reset_at)),
            "X-AI-Limit-Window": str(self.window_seconds),
            "X-AI-Limit-Active-Users": str(self.active_users),
        }
        if not self.allowed:
            headers["Retry-After"] = str(self.retry_after_seconds)
        return headers

    def body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "code": "ai_rate_limited",
            "scope": self.scope,
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
            "reset_at": int(self.reset_at),
            "retry_after_seconds": self.retry_after_seconds,
            "window_seconds": self.window_seconds,
            "active_users": self.active_users,
        }
        if not self.allowed:
            body["detail"] = (
                "AI request limit reached. "
                f"Try again in {_humanize(self.retry_after_seconds)}."
            )
        return body


def _humanize(seconds: int) -> str:
    if seconds >= 60:
        minutes = math.ceil(seconds / 60)
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{max(seconds, 1)} second{'s' if max(seconds, 1) != 1 else ''}"


@dataclasses.dataclass
class _Window:
    """Fixed window anchored at the user's first request in it."""

    started_at: float
    used: int


class _MemoryStore:
    """Per-process counters: enough for one instance, reset by tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[tuple[str, str], _Window] = {}
        self._active: dict[str, float] = {}

    def _bucket(self, key: str, scope: str, now: float, window: float) -> _Window:
        bucket_key = (key, scope)
        bucket = self._windows.get(bucket_key)
        if bucket is None or now >= bucket.started_at + window:
            bucket = _Window(started_at=now, used=0)
            self._windows[bucket_key] = bucket
        return bucket

    def _active_users(self, now: float, load_window: float) -> int:
        expired = [key for key, seen in self._active.items() if now - seen > load_window]
        for key in expired:
            del self._active[key]
        return len(self._active)

    def active_users(self, now: float, load_window: float) -> int:
        with self._lock:
            return self._active_users(now, load_window)

    def snapshot(
        self, key: str, scope: str, now: float, window: float, limit: int, active: int
    ) -> Quota:
        with self._lock:
            bucket = self._windows.get((key, scope))
            if bucket is None or now >= bucket.started_at + window:
                used = 0
                reset_at = now + window
            else:
                used = bucket.used
                reset_at = bucket.started_at + window
        return _quota(scope, limit, used, reset_at, window, active, allowed=used < limit)

    def consume(
        self,
        key: str,
        scope: str,
        now: float,
        window: float,
        limit: int,
        load_window: float,
    ) -> Quota:
        with self._lock:
            bucket = self._bucket(key, scope, now, window)
            allowed = bucket.used < limit
            if allowed:
                bucket.used += 1
                # Rejected requests are not load: retrying must not keep the
                # limit down for everybody else.
                self._active[key] = now
            used = bucket.used
            reset_at = bucket.started_at + window
            active = self._active_users(now, load_window)
        return _quota(scope, limit, used, reset_at, window, active, allowed=allowed)

    def reset(self) -> None:
        with self._lock:
            self._windows.clear()
            self._active.clear()


def _quota(
    scope: str,
    limit: int,
    used: int,
    reset_at: float,
    window: float,
    active: int,
    allowed: bool = True,
) -> Quota:
    remaining = max(0, limit - used)
    return Quota(
        scope=scope,
        limit=limit,
        used=used,
        remaining=remaining,
        reset_at=reset_at,
        window_seconds=int(window),
        active_users=active,
        allowed=allowed,
    )


_store = _MemoryStore()


def reset() -> None:
    """Clear every counter. Used by the test suite."""
    _store.reset()


def current_limit(active_users: int) -> int:
    """Requests per user allowed in the window for the current load.

    One or two users get the full allowance. Beyond that the shared capacity
    is split between the active users, never below the configured floor.
    """
    settings = config.get_settings()
    if active_users <= 1:
        return settings.ai_limit_max_requests
    shared = settings.ai_limit_capacity // active_users
    return max(
        settings.ai_limit_min_requests,
        min(settings.ai_limit_max_requests, shared),
    )


def user_key(request: fastapi.Request) -> str:
    """Quota bucket key: the signed-in uid, or the client IP as a fallback."""
    user = getattr(request.state, "user", None) or {}
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    if uid:
        return f"user:{uid}"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return f"ip:{forwarded.split(',', 1)[0].strip()}"
    client = getattr(request, "client", None)
    return f"ip:{client.host}" if client else "ip:unknown"


def consume(request: fastapi.Request, scope: str) -> Quota:
    """Count one request for the caller and return the resulting quota."""
    settings = config.get_settings()
    now = _now()
    key = user_key(request)
    active = _store.active_users(now, settings.ai_limit_load_window_seconds)
    return _store.consume(
        key,
        scope,
        now,
        settings.ai_limit_window_seconds,
        current_limit(active),
        settings.ai_limit_load_window_seconds,
    )


def snapshot(request: fastapi.Request, scope: str) -> Quota:
    """Current quota for the caller without consuming a request."""
    settings = config.get_settings()
    now = _now()
    active = _store.active_users(now, settings.ai_limit_load_window_seconds)
    return _store.snapshot(
        user_key(request),
        scope,
        now,
        settings.ai_limit_window_seconds,
        current_limit(active),
        active,
    )


def status(request: fastapi.Request) -> dict[str, Any]:
    """Payload of ``GET /api/ai/limits``: both scopes, no request consumed."""
    settings = config.get_settings()
    now = _now()
    active = _store.active_users(now, settings.ai_limit_load_window_seconds)
    limit = current_limit(active)
    limits = {}
    for scope in SCOPES:
        quota = _store.snapshot(
            user_key(request),
            scope,
            now,
            settings.ai_limit_window_seconds,
            limit,
            active,
        )
        limits[scope] = {
            "limit": quota.limit,
            "used": quota.used,
            "remaining": quota.remaining,
            "reset_at": int(quota.reset_at),
            "retry_after_seconds": quota.retry_after_seconds,
            "window_seconds": quota.window_seconds,
            "active_users": quota.active_users,
        }
    return {
        "window_seconds": settings.ai_limit_window_seconds,
        "active_users": active,
        "limits": limits,
    }


def enforce(scope: str) -> Callable:
    """Decorator that applies the dynamic quota to an endpoint."""

    def decorator(endpoint: Callable) -> Callable:
        @functools.wraps(endpoint)
        async def wrapper(*args: Any, **kwargs: Any):
            request = kwargs.get("request")
            if request is None:
                request = next(
                    (arg for arg in args if isinstance(arg, fastapi.Request)), None
                )
            if request is None:
                raise RuntimeError("AI quota needs the endpoint to receive a Request")

            quota = consume(request, scope)
            request.state.ai_quota = quota
            if not quota.allowed:
                return responses.JSONResponse(
                    status_code=429,
                    content=quota.body(),
                    headers=quota.headers(),
                )
            return await endpoint(*args, **kwargs)

        return wrapper

    return decorator
