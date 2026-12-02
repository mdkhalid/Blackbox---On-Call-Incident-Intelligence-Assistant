# Security Remaining Risks

This document tracks known security/cost-control risks that are **not fully eliminated** after the 2026-12-02 hardening pass. Keep it updated as mitigations land.

## 1. Pattern-based redaction is not exhaustive

- **Risk**: PII/secret redaction is regex/pattern-based. Sensitive data can still leak if it appears in unexpected formats, binary/encoded blobs, non-standard keys, or through non-structlog/stdout logging paths.
- **Current controls**: `PII_REDACTION_ENABLED` (default `true`) enables structlog redaction in `blackbox/logging_setup.py`; `blackbox/pii.py` masks common PII/tokens; `blackbox/graph/output_guard.py` scrubs common secret patterns in generated answers; chat route applies defense-in-depth scrubbing before persist/emit.
- **Next actions**: extend patterns carefully with tests; add redaction for stdlib logging handlers if needed; consider a centralized “safe log value” helper for high-risk fields; audit new log call sites for secret/PII fields.

## 2. Quota/rate limiter fail-open behavior

- **Risk**: Redis-backed rate limiting fails open on backend errors. Tenant quotas can also fail open when `TENANT_QUOTA_FAIL_OPEN=true` (default), preserving availability but allowing cost/abuse overrun during backend outages.
- **Current controls**: local fallbacks where possible; Redis quota backend supports `TENANT_QUOTA_FAIL_OPEN=false` for fail-closed behavior; warnings logged on backend failures.
- **Next actions**: decide prod policy per environment (availability vs strict cost/security). For strict environments, set `TENANT_QUOTA_FAIL_OPEN=false` and add alerting/runbooks for quota backend outages. Consider a similar explicit fail-open/fail-closed option for rate limiting.

## 3. Post-hoc quota accounting can overshoot

- **Risk**: Daily token/LLM-call/cost quotas are checked before a turn and recorded after completion. A single expensive turn can overshoot the remaining daily budget/call allowance.
- **Current controls**: pre-turn quota check blocks already-exhausted tenants; per-turn `max_llm_calls_per_turn` and `max_answer_tokens`; concurrency limits; budgeted context building.
- **Next actions**: add budget reservation/estimated preflight (conservative token/cost estimate), mid-turn cancellation on budget breach, or post-turn hard lockout with alerting. Record overshoot metrics for tuning.

## 4. Prompt injection defense is heuristic

- **Risk**: Input guardrails detect common injection patterns, but prompt injection/jailbreaks can evade heuristics. Default mode flags but does not block; strict blocking is opt-in and may false-positive on legitimate incident text.
- **Current controls**: `blackbox/api/guardrails.py` heuristics; `guardrails.strict_injection_block` option; output secret scrubbing; SSE excludes ungrounded node fields; answers are grounded/verified before emission.
- **Next actions**: evaluate model-based or layered prompt-injection classifiers where appropriate; add tests for known evasions; keep strict-block policy tenant/configurable; continue to treat retrieved content and user input as untrusted.

## 5. No Content Security Policy for trace viewer

- **Risk**: The trace viewer currently uses inline script and no CSP, increasing XSS blast radius if untrusted content is ever rendered unsafely.
- **Current controls**: security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`); UI renders untrusted values with `textContent` in key paths.
- **Next actions**: move inline script to static JS with nonce/hash-based CSP, or add a strict CSP compatible with the viewer; add frontend XSS tests for trace/feedback/related fields.

## Review checklist

When touching logging, auth, quotas, streaming, or UI rendering:

- [ ] Are secrets/PII excluded or redacted from logs?
- [ ] Is unverified model text withheld before ground check?
- [ ] Are tenant boundaries enforced at API, store, and DB/RLS layers?
- [ ] Are token/cost/concurrency limits enforced and observable?
- [ ] Are new UI fields rendered safely (`textContent`, no unsafe HTML)?