"""Phase 11 — Broker API rate-limit guard.

A small, dependency-free token-bucket limiter for broker HTTP calls. Applied
today to the READ-ONLY Kite fetchers (orderbook / tradebook / order-history);
the SAME abstraction is intended to gate any FUTURE broker mutation call so the
limit is single-sourced.

HARD GUARANTEES:
  - Pure / no network / no broker SDK. Injectable clock for deterministic tests.
  - FAIL-CLOSED and NON-BLOCKING: when the bucket is empty, ``allow()`` returns
    False immediately (no sleep, no busy loop, no broker call). The caller turns
    that into an AMBIGUOUS / RATE_LIMITED result — never a retry storm.
  - Per-broker configurable limits via a small registry.
  - Logs decisions WITHOUT secrets (broker name only — never api_key/token).
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)


class TokenBucketRateLimiter:
    """Classic token bucket. ``capacity`` tokens, refilled at ``refill_rate``
    tokens/second up to capacity. ``allow(n)`` consumes n tokens if available.

    Thread-safe (a single lock); the check is O(1) and never sleeps.
    """

    def __init__(self, capacity: int, refill_rate: float,
                 *, clock: Callable[[], float] | None = None, name: str = "broker") -> None:
        if capacity <= 0:
            raise ValueError("capacity must be > 0")
        if refill_rate <= 0:
            raise ValueError("refill_rate must be > 0")
        import time
        self._clock = clock or time.monotonic
        self.capacity = float(capacity)
        self.refill_rate = float(refill_rate)
        self.name = name
        self._tokens = float(capacity)
        self._last = self._clock()
        self._lock = threading.Lock()

    def _refill_locked(self) -> None:
        now = self._clock()
        elapsed = now - self._last
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_rate)
            self._last = now

    def allow(self, n: int = 1) -> bool:
        """Try to consume n tokens. Returns True if granted, False if the limit
        is reached (fail-closed, non-blocking)."""
        with self._lock:
            self._refill_locked()
            if self._tokens >= n:
                self._tokens -= n
                return True
            logger.warning("BROKER_RATE_LIMITED | broker=%s | tokens=%.2f | need=%d",
                           self.name, self._tokens, n)
            return False

    def tokens_available(self) -> float:
        with self._lock:
            self._refill_locked()
            return self._tokens

    def reset(self) -> None:
        with self._lock:
            self._tokens = self.capacity
            self._last = self._clock()


# Per-broker limiter registry. Conservative defaults for Kite read endpoints
# (Kite documents ~3 req/s for most endpoints; we stay under that). Mutation
# limits will register here too when a live mutation path is built.
_DEFAULT_LIMITS: dict[str, tuple[int, float]] = {
    # broker: (capacity, refill_rate_per_sec). Capacity is the burst allowance
    # (a full reconciliation pass reads order-history + tradebook per strike);
    # refill_rate is the sustained ceiling that prevents any retry storm /
    # busy loop. Kite documents ~3 sustained req/s for these endpoints.
    "ZERODHA": (60, 3.0),
    "FYERS": (60, 5.0),
}

_LIMITERS: dict[str, TokenBucketRateLimiter] = {}
_REGISTRY_LOCK = threading.Lock()


def get_rate_limiter(broker: str) -> TokenBucketRateLimiter:
    """Return (creating if needed) the shared limiter for ``broker``."""
    key = (broker or "ZERODHA").upper()
    with _REGISTRY_LOCK:
        lim = _LIMITERS.get(key)
        if lim is None:
            cap, rate = _DEFAULT_LIMITS.get(key, (3, 3.0))
            lim = TokenBucketRateLimiter(cap, rate, name=key)
            _LIMITERS[key] = lim
        return lim


def configure_rate_limit(broker: str, capacity: int, refill_rate: float,
                         *, clock: Callable[[], float] | None = None) -> TokenBucketRateLimiter:
    """Replace the limiter for a broker (used by config wiring and tests)."""
    key = (broker or "ZERODHA").upper()
    with _REGISTRY_LOCK:
        lim = TokenBucketRateLimiter(capacity, refill_rate, clock=clock, name=key)
        _LIMITERS[key] = lim
        return lim


def reset_all_limiters() -> None:
    """Test helper — drop all registered limiters."""
    with _REGISTRY_LOCK:
        _LIMITERS.clear()
