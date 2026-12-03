"""Global, cross-pod per-tenant LLM and token quotas.

The per-pod admission control in `AppServices.try_acquire_tenant` only limits concurrent
turns on one replica. These quotas are the shared, durable version: they count tokens
and LLM calls against a Redis key with a daily expiry so every replica sees the same
budget. Redis is authoritative when available; a local counter keeps the feature working
in dev and fails open if Redis is down, the same policy as rate limiting.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from blackbox.logging_setup import get_logger
from blackbox.observability.metrics import record_shared_backend_failure

logger = get_logger(__name__)


class TenantQuotaExceeded(Exception):
    """Raised when a tenant has exhausted a daily quota."""


@dataclass(frozen=True)
class QuotaSnapshot:
    """A tenant's recorded usage for the current UTC day."""

    tokens: int
    llm_calls: int
    cost_usd: float


class TenantQuotaLimiter(Protocol):
    async def snapshot(self, tenant_id: str) -> QuotaSnapshot: ...

    async def check(self, tenant_id: str) -> tuple[bool, str, int]: ...

    async def record(
        self, tenant_id: str, *, tokens: int, llm_calls: int, cost_usd: float = 0.0
    ) -> None: ...


def _seconds_until_utc_midnight() -> int:
    """Seconds until the next UTC midnight.

    Computed from timestamps rather than date arithmetic: `date.replace(day=day + 1)`
    raises `ValueError` on the last day of a month, and the old code executed that
    branch before discarding its result, so quota accounting failed every month-end.
    """
    now = datetime.now(UTC)
    midnight_ts = int(
        now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    ) + 86400
    return max(1, midnight_ts - int(now.timestamp()))


def _day_key() -> str:
    return datetime.now(UTC).date().isoformat()


class LocalTenantQuotaLimiter:
    def __init__(
        self, *, token_limit: int, call_limit: int, cost_limit_usd: float = 0.0
    ) -> None:
        self.token_limit = max(1, token_limit)
        self.call_limit = max(1, call_limit)
        # 0 disables the dollar budget.
        self.cost_limit_usd = max(0.0, float(cost_limit_usd))
        self._usage: dict[str, dict[str, float]] = defaultdict(
            lambda: {"tokens": 0, "calls": 0, "cost": 0.0}
        )
        self._day: str = _day_key()
        self._lock = asyncio.Lock()

    def _rollover(self) -> None:
        day = _day_key()
        if day != self._day:
            self._usage.clear()
            self._day = day

    async def snapshot(self, tenant_id: str) -> QuotaSnapshot:
        async with self._lock:
            self._rollover()
            usage = self._usage[tenant_id]
            return QuotaSnapshot(
                tokens=int(usage["tokens"]),
                llm_calls=int(usage["calls"]),
                cost_usd=float(usage["cost"]),
            )

    async def check(self, tenant_id: str) -> tuple[bool, str, int]:
        snapshot = await self.snapshot(tenant_id)
        if snapshot.tokens >= self.token_limit:
            return False, "tokens", _seconds_until_utc_midnight()
        if snapshot.llm_calls >= self.call_limit:
            return False, "llm_calls", _seconds_until_utc_midnight()
        if self.cost_limit_usd > 0 and snapshot.cost_usd >= self.cost_limit_usd:
            return False, "budget_usd", _seconds_until_utc_midnight()
        return True, "", 0

    async def record(
        self, tenant_id: str, *, tokens: int, llm_calls: int, cost_usd: float = 0.0
    ) -> None:
        async with self._lock:
            self._rollover()
            usage = self._usage[tenant_id]
            usage["tokens"] += max(0, tokens)
            usage["calls"] += max(0, llm_calls)
            usage["cost"] += max(0.0, float(cost_usd))


class RedisTenantQuotaLimiter:
    def __init__(
        self,
        client,
        *,
        token_limit: int,
        call_limit: int,
        cost_limit_usd: float = 0.0,
        prefix: str = "bb:quota:",
        fail_open: bool = True,
    ) -> None:
        self.client = client
        self.token_limit = max(1, token_limit)
        self.call_limit = max(1, call_limit)
        self.cost_limit_usd = max(0.0, float(cost_limit_usd))
        self.prefix = prefix
        self.fail_open = fail_open

    def _keys(self, tenant_id: str) -> tuple[str, str, str]:
        day = _day_key()
        return (
            f"{self.prefix}tokens:{tenant_id}:{day}",
            f"{self.prefix}calls:{tenant_id}:{day}",
            f"{self.prefix}cost:{tenant_id}:{day}",
        )

    async def snapshot(self, tenant_id: str) -> QuotaSnapshot:
        token_key, call_key, cost_key = self._keys(tenant_id)
        token_raw, call_raw, cost_raw = await self.client.mget(
            token_key, call_key, cost_key
        )
        return QuotaSnapshot(
            tokens=int(token_raw) if token_raw is not None else 0,
            llm_calls=int(call_raw) if call_raw is not None else 0,
            cost_usd=float(cost_raw) if cost_raw is not None else 0.0,
        )

    async def check(self, tenant_id: str) -> tuple[bool, str, int]:
        try:
            snapshot = await self.snapshot(tenant_id)
            if snapshot.tokens >= self.token_limit:
                return False, "tokens", _seconds_until_utc_midnight()
            if snapshot.llm_calls >= self.call_limit:
                return False, "llm_calls", _seconds_until_utc_midnight()
            if self.cost_limit_usd > 0 and snapshot.cost_usd >= self.cost_limit_usd:
                return False, "budget_usd", _seconds_until_utc_midnight()
            return True, "", 0
        except Exception as exc:  # noqa: BLE001 - quota backend policy
            record_shared_backend_failure("tenant_quota", fail_open=self.fail_open)
            logger.warning(
                "tenant_quota_backend_failed",
                error=str(exc),
                fail_open=self.fail_open,
            )
            if self.fail_open:
                return True, "", 0
            return False, "quota_backend_unavailable", 30

    async def record(
        self, tenant_id: str, *, tokens: int, llm_calls: int, cost_usd: float = 0.0
    ) -> None:
        token_key, call_key, cost_key = self._keys(tenant_id)
        ttl = _seconds_until_utc_midnight()
        try:
            pipe = self.client.pipeline()
            if tokens > 0:
                pipe.incrby(token_key, tokens)
            if llm_calls > 0:
                pipe.incrby(call_key, llm_calls)
            if cost_usd > 0:
                pipe.incrbyfloat(cost_key, float(cost_usd))
            await pipe.execute()
            # Set the expiry on first write. EXPIRE ... NX avoids clobbering a
            # shorter TTL on a later increment.
            if tokens > 0:
                await self.client.expire(token_key, ttl, nx=True)
            if llm_calls > 0:
                await self.client.expire(call_key, ttl, nx=True)
            if cost_usd > 0:
                await self.client.expire(cost_key, ttl, nx=True)
        except Exception as exc:
            record_shared_backend_failure("tenant_quota", fail_open=self.fail_open)
            logger.warning(
                "tenant_quota_record_failed",
                error=str(exc),
                fail_open=self.fail_open,
            )
            if not self.fail_open:
                raise


async def build_tenant_quota_limiter(settings, config, fallback: TenantQuotaLimiter) -> TenantQuotaLimiter:
    if not settings.tenant_quota_enabled:
        return fallback
    if not settings.redis_url:
        logger.info("tenant_quota_backend", backend="local")
        return fallback
    try:
        from blackbox.redis_factory import build_async_client

        client = build_async_client(
            settings.redis_url, timeout_s=config.redis.timeout_ms / 1000
        )
        await asyncio.wait_for(client.ping(), timeout=config.redis.timeout_ms / 1000)
        logger.info("tenant_quota_backend", backend="redis")
        return RedisTenantQuotaLimiter(
            client,
            token_limit=settings.tenant_quota_tokens_per_day,
            call_limit=settings.tenant_quota_llm_calls_per_day,
            cost_limit_usd=settings.tenant_budget_usd_per_day,
            fail_open=settings.tenant_quota_fail_open,
        )
    except Exception as exc:  # noqa: BLE001 - local fallback
        logger.warning("tenant_quota_redis_unavailable", error=str(exc), fallback="local")
        return fallback