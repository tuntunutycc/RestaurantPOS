"""In-memory server-side brute-force lockout for PIN and password logins (B4)."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request

DEFAULT_MAX_FAILED_ATTEMPTS = 5
DEFAULT_LOCKOUT_SECONDS = 300


@dataclass
class _ThrottleEntry:
    failures: int = 0
    locked_until: float | None = None


class LoginThrottle:
    """Thread-safe consecutive-failure lockout tracker with injectable clock."""

    def __init__(
        self,
        *,
        max_attempts: int = DEFAULT_MAX_FAILED_ATTEMPTS,
        lockout_seconds: int = DEFAULT_LOCKOUT_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_attempts = max_attempts
        self.lockout_seconds = lockout_seconds
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: dict[str, _ThrottleEntry] = {}

    def set_clock(self, clock: Callable[[], float] | None) -> None:
        """Override clock for tests (pass None to restore time.monotonic)."""
        with self._lock:
            self._clock = clock or time.monotonic

    def _now(self) -> float:
        return self._clock()

    def check_locked(self, key: str) -> int | None:
        """Return remaining lockout seconds if ``key`` is currently locked, else None."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.locked_until is None:
                return None
            now = self._now()
            if now >= entry.locked_until:
                self._entries.pop(key, None)
                return None
            return max(1, math.ceil(entry.locked_until - now))

    def record_failure(self, key: str) -> int | None:
        """Record a failed attempt.

        After ``max_attempts`` consecutive failures, locks ``key`` for
        ``lockout_seconds`` so subsequent attempts fail with 429.
        Returns remaining lockout seconds if already locked, else None if this
        attempt triggered (or incremented toward) lockout.
        """
        with self._lock:
            now = self._now()
            entry = self._entries.get(key)
            if entry is not None and entry.locked_until is not None:
                if now >= entry.locked_until:
                    self._entries.pop(key, None)
                    entry = None
                else:
                    return max(1, math.ceil(entry.locked_until - now))

            if entry is None:
                entry = _ThrottleEntry()
                self._entries[key] = entry
            entry.failures += 1
            if entry.failures >= self.max_attempts:
                entry.locked_until = now + float(self.lockout_seconds)
            return None

    def reset(self, key: str) -> None:
        """Clear failure state for ``key`` (e.g., on valid login)."""
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        """Reset all tracked keys (test isolation helper)."""
        with self._lock:
            self._entries.clear()


login_throttle = LoginThrottle()


def client_ip_from_request(request: Request | None) -> str:
    """Return the socket client IP without trusting spoofable forwarding headers."""
    if request is not None and request.client and request.client.host:
        return str(request.client.host).strip() or "unknown"
    return "unknown"


def pin_throttle_key(request: Request | None) -> str:
    return f"pin:{client_ip_from_request(request)}"


def password_throttle_key(request: Request | None, username: str) -> str:
    normalized = (username or "").strip().lower()
    return f"pw:{client_ip_from_request(request)}:{normalized}"
