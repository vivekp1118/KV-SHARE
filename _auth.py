# _auth.py
# Auth helpers: token generation, HMAC validation, IP rate limiting.
# INLINED into server.py — never imported at runtime.
from __future__ import annotations

import secrets
import hmac
import time
import threading


def generate_token() -> str:
    return secrets.token_urlsafe(16)


def validate_token(expected: str, received: str) -> bool:
    if not expected or not received:
        return False
    return hmac.compare_digest(expected.encode(), received.encode())


class RateLimiter:
    """Track failed auth attempts per source IP."""

    def __init__(self, max_failures: int = 3, window_seconds: int = 60):
        self._max = max_failures
        self._window = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, ip: str) -> None:
        cutoff = time.monotonic() - self._window
        self._failures[ip] = [t for t in self._failures.get(ip, []) if t > cutoff]

    def record_failure(self, ip: str) -> bool:
        """Record a failure. Returns True always."""
        with self._lock:
            self._prune(ip)
            self._failures.setdefault(ip, []).append(time.monotonic())
        return True

    def is_blocked(self, ip: str) -> bool:
        with self._lock:
            self._prune(ip)
            return len(self._failures.get(ip, [])) >= self._max
