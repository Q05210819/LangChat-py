"""Redis-backed fixed-window rate limiting (SaaS Wave 1-G).

The limiter increments a per-key counter and expires it after the window. When Redis is
unavailable the call fails *open* (allows the request) with a warning: a broken rate-limit
dependency must not lock every user out of login or signup. Tests inject a fake Redis
object exposing ``incr``/``expire``.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class RateLimiter:
    def __init__(self, redis) -> None:
        self._redis = redis

    async def hit(
        self, key: str, limit: int, window_seconds: int, *, enabled: bool = True,
    ) -> bool:
        """Record one hit for ``key``; return True when still within ``limit``."""
        if not enabled:
            return True
        try:
            current = await self._redis.incr(key)
            if current == 1:
                await self._redis.expire(key, window_seconds)
            return int(current) <= limit
        except Exception:  # noqa: BLE001 - a missing Redis must not deny service
            logger.warning('rate limiter unavailable; allowing request', exc_info=True)
            return True
