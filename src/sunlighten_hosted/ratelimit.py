"""In-memory token-bucket rate limiter (per process). See README for multi-instance notes."""
from __future__ import annotations

import time


class RateLimiter:
    def __init__(self, max_keys: int = 50_000):
        self._b: dict[str, tuple[float, float]] = {}
        self._max = max_keys

    def hit(self, key: str, per_min: int, cost: float = 1.0) -> float:
        """Spend `cost`. Returns 0 if allowed, else seconds until allowed."""
        now = time.monotonic()
        rate, cap = per_min / 60.0, float(per_min)
        tokens, last = self._b.get(key, (cap, now))
        tokens = min(cap, tokens + (now - last) * rate)
        if tokens < cost:
            self._b[key] = (tokens, now)
            return (cost - tokens) / rate
        if len(self._b) >= self._max and key not in self._b:
            self._b.clear()
        self._b[key] = (tokens - cost, now)
        return 0.0
