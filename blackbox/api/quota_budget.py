"""Conservative per-turn quota planning and overshoot accounting.

The daily quota used to be checked before a turn and updated only after it finished.
A turn that started with one token of headroom could spend a whole turn's budget, and
turns admitted concurrently could all spend against the same remaining allowance.
This module closes that gap in three steps:

1. estimate the worst case a turn can spend from the configured call/token caps;
2. admit the turn only when the daily headroom covers that estimate, and hand the
   graph per-turn caps clipped to the remaining headroom;
3. measure what the turn actually spent against the headroom it was admitted with.

The estimate is deliberately pessimistic. A rejected turn costs a retry; an
unbudgeted turn at 2 AM is the failure mode this controls.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from blackbox.api.quotas import QuotaSnapshot, _seconds_until_utc_midnight
from blackbox.config.settings import AppConfig, ModelPrice, Settings
from blackbox.observability.cost import PER_MILLION
from blackbox.observability.metrics import (
    record_quota_accounting as _record_metrics,
)
from blackbox.observability.metrics import (
    record_quota_rejection as _record_rejection,
)

# Prompt scaffolding around the context/evidence that the budget report does not count.
PROMPT_OVERHEAD_TOKENS = 256


@dataclass(frozen=True)
class TurnEstimate:
    """Worst-case tokens, calls and cost one turn can consume."""

    tokens: int
    llm_calls: int
    cost_usd: float
    per_call_tokens: int


@dataclass(frozen=True)
class TurnQuotaPlan:
    """Admission decision plus the caps the graph must enforce for this turn."""

    allowed: bool
    reason: str
    retry_after: int
    call_cap: int
    token_cap: int
    estimate: TurnEstimate
    remaining: QuotaSnapshot


class QuotaOvershoot(NamedTuple):
    tokens: int
    llm_calls: int
    cost_usd: float


def _prices(config: AppConfig, model: str) -> tuple[float, float]:
    price: ModelPrice | None = config.cost.models.get(model)
    if price is not None:
        return float(price.input_per_1m), float(price.output_per_1m)
    # An unpriced model is not free. Use the most expensive configured model so the
    # preflight estimate stays conservative rather than silently admitting a turn.
    if not config.cost.models:
        return 0.0, 0.0
    return (
        max(float(p.input_per_1m) for p in config.cost.models.values()),
        max(float(p.output_per_1m) for p in config.cost.models.values()),
    )


def estimate_turn_usage(
    settings: Settings,
    config: AppConfig,
    *,
    context_tokens: int,
    question_tokens: int = 0,
) -> TurnEstimate:
    """Price the maximum one turn can spend under the configured guardrails."""
    guardrails = config.guardrails
    calls = max(1, int(guardrails.max_llm_calls_per_turn))
    prompt = (
        int(context_tokens)
        + int(question_tokens)
        + int(config.budget.retrieved_chunks_tokens)
        + PROMPT_OVERHEAD_TOKENS
    )
    completion = max(1, int(guardrails.max_answer_tokens))
    per_call = prompt + completion
    cost = 0.0
    if config.cost.enabled:
        input_price, output_price = _prices(config, settings.generation_model)
        cost = round(
            calls * (prompt * input_price + completion * output_price) / PER_MILLION,
            6,
        )
    return TurnEstimate(
        tokens=calls * per_call,
        llm_calls=calls,
        cost_usd=cost,
        per_call_tokens=per_call,
    )


def _remaining(snapshot: QuotaSnapshot, settings: Settings) -> QuotaSnapshot:
    cost_limit = float(settings.tenant_budget_usd_per_day)
    return QuotaSnapshot(
        tokens=max(0, int(settings.tenant_quota_tokens_per_day) - snapshot.tokens),
        llm_calls=max(0, int(settings.tenant_quota_llm_calls_per_day) - snapshot.llm_calls),
        # 0 disables the dollar budget, so it cannot become a hard zero headroom.
        cost_usd=(
            max(0.0, cost_limit - snapshot.cost_usd) if cost_limit > 0 else float("inf")
        ),
    )


def plan_turn_quota(
    snapshot: QuotaSnapshot,
    settings: Settings,
    config: AppConfig,
    *,
    context_tokens: int,
    question_tokens: int = 0,
) -> TurnQuotaPlan:
    """Decide admission and derive the per-turn LLM caps from daily headroom."""
    estimate = estimate_turn_usage(
        settings,
        config,
        context_tokens=context_tokens,
        question_tokens=question_tokens,
    )
    remaining = _remaining(snapshot, settings)
    retry_after = _seconds_until_utc_midnight()
    reason = ""
    if remaining.tokens < estimate.per_call_tokens:
        reason = "tokens"
    elif remaining.llm_calls < 1:
        reason = "llm_calls"
    elif remaining.cost_usd < estimate.cost_usd:
        reason = "budget_usd"
    if reason:
        return TurnQuotaPlan(
            allowed=False,
            reason=reason,
            retry_after=retry_after,
            call_cap=0,
            token_cap=0,
            estimate=estimate,
            remaining=remaining,
        )
    return TurnQuotaPlan(
        allowed=True,
        reason="",
        retry_after=0,
        call_cap=max(1, min(int(config.guardrails.max_llm_calls_per_turn), remaining.llm_calls)),
        token_cap=max(1, min(estimate.tokens, remaining.tokens)),
        estimate=estimate,
        remaining=remaining,
    )


def measure_overshoot(
    before: QuotaSnapshot, actual: QuotaSnapshot, settings: Settings
) -> QuotaOvershoot:
    """How much of each daily limit the turn consumed beyond its admitted headroom."""
    limit_tokens = int(settings.tenant_quota_tokens_per_day)
    limit_calls = int(settings.tenant_quota_llm_calls_per_day)
    limit_cost = float(settings.tenant_budget_usd_per_day)
    headroom_tokens = max(0, limit_tokens - before.tokens)
    headroom_calls = max(0, limit_calls - before.llm_calls)
    headroom_cost = max(0.0, limit_cost - before.cost_usd) if limit_cost > 0 else float("inf")
    return QuotaOvershoot(
        tokens=max(0, actual.tokens - headroom_tokens),
        llm_calls=max(0, actual.llm_calls - headroom_calls),
        cost_usd=max(0.0, actual.cost_usd - headroom_cost) if limit_cost > 0 else 0.0,
    )


def record_quota_rejection(reason: str) -> None:
    _record_rejection(reason)


def record_quota_accounting(
    actual: QuotaSnapshot, overshoot: QuotaOvershoot
) -> None:
    _record_metrics(actual, overshoot)
