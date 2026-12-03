"""Security hardening: log redaction, output scrubbing, quota fail-closed."""
from __future__ import annotations

import pytest

from blackbox.api.quotas import RedisTenantQuotaLimiter
from blackbox.api.rate_limit import RedisRateLimiter
from blackbox.config.settings import Settings
from blackbox.graph.output_guard import scrub_secrets
from blackbox.observability import metrics


def test_scrub_secrets_redacts_private_key_and_password():
    text = (
        "password=hunter2 api_key=abc123 "
        "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----"
    )
    scrubbed = scrub_secrets(text)
    assert "hunter2" not in scrubbed
    assert "abc123" not in scrubbed
    assert "BEGIN PRIVATE KEY" not in scrubbed
    assert "[redacted]" in scrubbed


def test_logging_redacts_pii_and_secret_keys():
    from blackbox.logging_setup import _redaction_processor

    event = _redaction_processor(
        None,
        "info",
        {
            "event": "test",
            "email": "user@example.com",
            "authorization": "Bearer abcdef1234567890",
            "nested": {"api_key": "sk-abcdefghijklmnop", "note": "safe"},
        },
    )

    assert "user@example.com" not in str(event)
    assert "abcdef1234567890" not in str(event)
    assert "sk-abcdefghijklmnop" not in str(event)
    assert event["authorization"] == "[redacted]"
    assert event["nested"]["api_key"] == "[redacted]"
    assert event["nested"]["note"] == "safe"


class _BrokenRedis:
    async def mget(self, *keys):
        raise RuntimeError("redis down")

    async def pipeline(self):
        raise RuntimeError("redis down")


@pytest.fixture(autouse=True)
def clean_metrics():
    metrics.reset_metrics()
    yield
    metrics.reset_metrics()


@pytest.mark.asyncio
async def test_quota_fail_closed_returns_unavailable():
    limiter = RedisTenantQuotaLimiter(
        _BrokenRedis(), token_limit=10, call_limit=10, fail_open=False
    )
    allowed, reason, retry_after = await limiter.check("tenant-a")
    assert allowed is False
    assert reason == "quota_backend_unavailable"
    assert retry_after >= 1
    text = metrics.render_metrics()
    assert (
        'blackbox_shared_backend_failures_total{component="tenant_quota",policy="fail_closed"} 1'
        in text
    )


@pytest.mark.asyncio
async def test_quota_fail_open_preserves_availability():
    limiter = RedisTenantQuotaLimiter(
        _BrokenRedis(), token_limit=10, call_limit=10, fail_open=True
    )
    allowed, reason, _ = await limiter.check("tenant-a")
    assert allowed is True
    assert reason == ""
    assert (
        'blackbox_shared_backend_failures_total{component="tenant_quota",policy="fail_open"} 1'
        in metrics.render_metrics()
    )
class _BrokenRateRedis:
    async def incr(self, key):
        raise RuntimeError("redis down")


@pytest.mark.asyncio
async def test_rate_limit_fail_closed_returns_retry_after():
    limiter = RedisRateLimiter(_BrokenRateRedis(), fail_open=False)
    allowed, retry_after = await limiter.check("client-a", limit=5, window_s=1.0)
    assert allowed is False
    assert retry_after == 30
    assert (
        'blackbox_shared_backend_failures_total{component="rate_limit",policy="fail_closed"} 1'
        in metrics.render_metrics()
    )


@pytest.mark.asyncio
async def test_rate_limit_fail_open_preserves_availability():
    limiter = RedisRateLimiter(_BrokenRateRedis(), fail_open=True)
    allowed, retry_after = await limiter.check("client-a", limit=5, window_s=1.0)
    assert allowed is True
    assert retry_after == 0

def test_prod_defaults_shared_backends_to_strict_when_redis_configured():
    settings = Settings(
        ENV="prod",
        OPENAI_API_KEY="x",
        AUTH_ENABLED=True,
        AUTH_JWT_SECRET="secret",
        REDIS_URL="redis://redis:6379/0",
    )
    assert settings.tenant_quota_fail_open is False
    assert settings.rate_limit_fail_open is False


def test_prod_explicit_fail_open_is_preserved():
    settings = Settings(
        ENV="prod",
        OPENAI_API_KEY="x",
        AUTH_ENABLED=True,
        AUTH_JWT_SECRET="secret",
        REDIS_URL="redis://redis:6379/0",
        TENANT_QUOTA_FAIL_OPEN="true",
        RATE_LIMIT_FAIL_OPEN="true",
    )
    assert settings.tenant_quota_fail_open is True
    assert settings.rate_limit_fail_open is True


def test_dev_defaults_remain_fail_open():
    settings = Settings(ENV="dev")
    assert settings.tenant_quota_fail_open is True
    assert settings.rate_limit_fail_open is True
