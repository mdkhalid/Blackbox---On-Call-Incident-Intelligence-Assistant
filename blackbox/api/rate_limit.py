"""Rate limiting that works across API replicas.

Redis is authoritative when available; a local limiter preserves behavior for dev and keeps
the API available if Redis is down (rate limiting fails open rather than taking down chat).
"""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from typing import Protocol

from blackbox.logging_setup import get_logger
from blackbox.observability.metrics import record_shared_backend_failure

logger = get_logger(__name__)


class RateLimiter(Protocol):
    async def check(
        self, key: str, *, limit: int, window_s: float
    ) -> tuple[bool, int]: ...


class LocalRateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def check(
        self, key: str, *, limit: int, window_s: float
    ) -> tuple[bool, int]:
        now = time.monotonic()
        async with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= window_s:
                hits.popleft()
            if len(hits) >= limit:
                retry_after = max(1, int(window_s - (now - hits[0])) + 1)
                return False, retry_after
            hits.append(now)
            if len(self._hits) > 4096:
                self._hits = defaultdict(
                    deque, {k: v for k, v in self._hits.items() if v}
                )
            return True, 0


class RedisRateLimiter:
    """Fixed-window counter shared by all pods.

    `INCR` is atomic; the first increment sets the expiry. On Redis failure the limiter
    can fail open for availability or fail closed for stricter abuse control.
    """

    def __init__(self, client, *, prefix: str = "bb:rl:", fail_open: bool = True) -> None:
        self.client = client
        self.prefix = prefix
        self.fail_open = fail_open

    async def check(
        self, key: str, *, limit: int, window_s: float
    ) -> tuple[bool, int]:
        bucket = int(time.time() // max(1.0, window_s))
        full_key = f"{self.prefix}{key}:{bucket}"
        try:
            count = await self.client.incr(full_key)
            if count == 1:
                await self.client.expire(full_key, int(window_s) + 1)
            if count > limit:
                ttl = await self.client.ttl(full_key)
                return False, max(1, int(ttl) if ttl and ttl > 0 else 1)
            return True, 0
        except Exception as exc:  # noqa: BLE001 - rate limiter backend policy
            record_shared_backend_failure("rate_limit", fail_open=self.fail_open)
            logger.warning(
                "rate_limit_backend_failed",
                error=str(exc),
                fail_open=self.fail_open,
            )
            if self.fail_open:
                return True, 0
            return False, 30


async def build_rate_limiter(settings, config, fallback: RateLimiter) -> RateLimiter:
    if not config.redis.enabled or not settings.redis_url:
        return fallback
    try:
        from blackbox.redis_factory import build_async_client

        client = build_async_client(
            settings.redis_url, timeout_s=config.redis.timeout_ms / 1000
        )
        await asyncio.wait_for(client.ping(), timeout=config.redis.timeout_ms / 1000)
        logger.info("rate_limiter_backend", backend="redis")
        return RedisRateLimiter(client, fail_open=settings.rate_limit_fail_open)
    except Exception as exc:  # noqa: BLE001 - local fallback
        logger.warning("rate_limiter_redis_unavailable", error=str(exc), fallback="local")
        return fallback
