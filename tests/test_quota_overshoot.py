"""Preflight quota planning, conservative estimates and overshoot accounting.

A turn must not start with less daily headroom than it can consume, and every turn must
be accounted for even if the client disconnects. These tests pin that contract before
the implementation lands (security-remaining-risks.md #3).
"""
from __future__ import annotations

import asyncio

import pytest

from blackbox.api.quota_budget import (
    QuotaOvershoot,
    estimate_turn_usage,
    measure_overshoot,
    plan_turn_quota,
)
from blackbox.api.quotas import LocalTenantQuotaLimiter, QuotaSnapshot
from blackbox.config.settings import AppConfig, CostConfig, ModelPrice, Settings
from blackbox.graph.nodes import GraphDeps, _over_budget, grade_node
from blackbox.graph.state import initial_state
from blackbox.llm import FakeLLMProvider
from blackbox.observability import metrics


def _settings(**overrides) -> Settings:
    defaults = {
        "tenant_quota_tokens_per_day": 100_000,
        "tenant_quota_llm_calls_per_day": 100,
        "tenant_budget_usd_per_day": 0.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _config() -> AppConfig:
    return AppConfig(
        cost=CostConfig(
            enabled=True,
            models={
                "gpt-4o": ModelPrice(input_per_1m=2.5, output_per_1m=10.0),
                "gpt-4o-mini": ModelPrice(input_per_1m=0.15, output_per_1m=0.6),
            },
        )
    )


# ---- snapshots ----


def test_local_snapshot_reports_recorded_usage():
    limiter = LocalTenantQuotaLimiter(token_limit=100, call_limit=10, cost_limit_usd=5)

    async def scenario():
        await limiter.record("t1", tokens=12, llm_calls=2, cost_usd=1.25)
        assert await limiter.snapshot("t1") == QuotaSnapshot(12, 2, 1.25)
        assert await limiter.snapshot("t2") == QuotaSnapshot(0, 0, 0.0)

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_redis_snapshot_reads_shared_counters():
    from blackbox.api.quotas import RedisTenantQuotaLimiter

    class _FakeRedis:
        async def mget(self, *keys):
            return [b"30", b"3", b"0.75"]

    limiter = RedisTenantQuotaLimiter(
        _FakeRedis(), token_limit=100, call_limit=10, fail_open=False
    )
    assert await limiter.snapshot("t1") == QuotaSnapshot(30, 3, 0.75)


# ---- conservative estimate ----


def test_turn_estimate_is_worst_case_and_priced():
    settings = _settings()
    config = _config()
    estimate = estimate_turn_usage(
        settings, config, context_tokens=1000, question_tokens=100
    )
    calls = config.guardrails.max_llm_calls_per_turn
    per_call = 1000 + 100 + config.budget.retrieved_chunks_tokens + config.guardrails.max_answer_tokens
    assert estimate.llm_calls == calls
    assert estimate.per_call_tokens >= per_call
    assert estimate.tokens >= calls * per_call
    assert estimate.cost_usd > 0.0


def test_turn_estimate_uses_most_expensive_price_when_model_is_unpriced():
    settings = _settings(generation_model="unknown-model")
    config = _config()
    estimate = estimate_turn_usage(settings, config, context_tokens=500, question_tokens=50)
    assert estimate.cost_usd > 0.0


# ---- admission plan ----


def test_plan_rejects_when_headroom_cannot_cover_one_call():
    settings = _settings(tenant_quota_tokens_per_day=100)
    snapshot = QuotaSnapshot(tokens=99, llm_calls=0, cost_usd=0.0)
    plan = plan_turn_quota(
        snapshot, settings, _config(), context_tokens=1000, question_tokens=10
    )
    assert plan.allowed is False
    assert plan.reason == "tokens"
    assert plan.retry_after >= 1


def test_plan_rejects_when_call_budget_is_spent():
    snapshot = QuotaSnapshot(tokens=0, llm_calls=100, cost_usd=0.0)
    plan = plan_turn_quota(
        snapshot, _settings(), _config(), context_tokens=100, question_tokens=10
    )
    assert plan.allowed is False
    assert plan.reason == "llm_calls"


def test_plan_rejects_when_dollar_budget_cannot_cover_estimate():
    settings = _settings(tenant_budget_usd_per_day=0.000001)
    plan = plan_turn_quota(
        QuotaSnapshot(0, 0, 0.0), settings, _config(), context_tokens=100, question_tokens=10
    )
    assert plan.allowed is False
    assert plan.reason == "budget_usd"


def test_plan_caps_a_turn_to_remaining_headroom():
    snapshot = QuotaSnapshot(tokens=95_000, llm_calls=99, cost_usd=0.0)
    plan = plan_turn_quota(
        snapshot, _settings(), _config(), context_tokens=100, question_tokens=10
    )
    assert plan.allowed is True
    assert plan.call_cap == 1
    assert plan.token_cap == 5_000
    assert plan.remaining.tokens == 5_000


def test_zero_dollar_budget_does_not_block_on_cost():
    plan = plan_turn_quota(
        QuotaSnapshot(0, 0, 10_000.0),
        _settings(tenant_budget_usd_per_day=0.0),
        _config(),
        context_tokens=100,
        question_tokens=10,
    )
    assert plan.allowed is True


# ---- mid-turn enforcement ----


def test_over_budget_respects_state_caps():
    config = _config()
    deps = GraphDeps(retriever=None, llm=FakeLLMProvider(), config=config, settings=_settings())
    state = initial_state("x")
    state["usage"] = {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9}
    state["llm_calls"] = 0

    assert _over_budget(state, deps) is False
    state["call_cap"] = 1
    assert _over_budget(state, deps) is False
    state["llm_calls"] = 1
    assert _over_budget(state, deps) is True

    state["llm_calls"] = 0
    state["call_cap"] = 0
    state["token_cap"] = 9
    assert _over_budget(state, deps) is True


@pytest.mark.asyncio
async def test_grade_node_does_not_call_llm_when_cap_is_reached():
    llm = FakeLLMProvider()
    deps = GraphDeps(retriever=None, llm=llm, config=_config(), settings=_settings())
    state = initial_state("x")
    state["call_cap"] = 1
    state["llm_calls"] = 1
    result = await grade_node(state, deps)
    assert result["error"] == "llm_call_cap"
    assert llm.calls == []


# ---- post-turn accounting ----


def test_overshoot_is_measured_against_daily_headroom():
    settings = _settings(tenant_quota_tokens_per_day=100, tenant_quota_llm_calls_per_day=2)
    before = QuotaSnapshot(tokens=99, llm_calls=1, cost_usd=0.0)
    actual = QuotaSnapshot(tokens=3, llm_calls=2, cost_usd=0.0)
    overshoot = measure_overshoot(before, actual, settings)
    assert overshoot.tokens == 2
    assert overshoot.llm_calls == 1
    assert overshoot.cost_usd == 0.0


def test_overshoot_zero_when_within_budget():
    settings = _settings()
    overshoot = measure_overshoot(
        QuotaSnapshot(0, 0, 0.0), QuotaSnapshot(10, 1, 0.1), settings
    )
    assert overshoot == (0, 0, 0.0)


@pytest.fixture(autouse=True)
def clean_metrics():
    metrics.reset_metrics()
    yield
    metrics.reset_metrics()


def test_quota_metrics_are_exposed():
    from blackbox.api.quota_budget import record_quota_accounting, record_quota_rejection

    record_quota_rejection("tokens")
    record_quota_accounting(
        QuotaSnapshot(10, 1, 0.2), QuotaOvershoot(0, 1, 0.0)
    )
    text = metrics.render_metrics()
    assert 'blackbox_quota_preflight_rejections_total{reason="tokens"} 1' in text
    assert 'blackbox_quota_overshoot_total{dimension="llm_calls"} 1' in text
    assert 'blackbox_tenant_quota_used{dimension="tokens"} 10' in text
