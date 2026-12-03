# Security Remaining Risks

This document tracks known security/cost-control risks that are **not fully eliminated** after the 2026-12-02 hardening pass. Keep it updated as mitigations land.

## 1. Pattern-based redaction is not exhaustive

- **Risk**: Redaction remains pattern-based; novel credential formats, encoded/binary blobs or a new unrecognised field name can still leak. It is a defence-in-depth control, not a guarantee.
- **Current controls**: `PII_REDACTION_ENABLED` (default `true`) drives both the structlog processor and a stdlib `LogRecord` filter installed on root loggers/handlers, so third-party libraries are covered too. `blackbox/pii.py` now masks emails, IPv4, Bearer/Basic headers, provider keys, JWTs, AWS/Google keys, private-key blocks and database-URL passwords; `safe_log_value` is the key-aware helper for fields assembled outside structlog. Output scrubbing and chat-route scrubbing before persist/emit are unchanged.
- **Next actions**: extend patterns only with tests that show legitimate incident text stays intact; audit new log call sites for high-risk field names; consider an allowlist for fields emitted by high-risk endpoints.

## 2. Shared-backend fail-open/fail-closed policy (mitigated 2026-12-03)

- **Risk**: Redis-backed rate limiting and tenant quotas can fail open on backend errors, allowing abuse/cost overrun during backend outages.
- **Current controls**: in `ENV=prod` with Redis configured, unset `TENANT_QUOTA_FAIL_OPEN` / `RATE_LIMIT_FAIL_OPEN` default to **strict** (fail closed). Operators can explicitly set them to `true` for availability-first environments. Backend failures increment `blackbox_shared_backend_failures_total{component,policy}`, logs include `fail_open`, and Prometheus rules alert on fail-closed and fail-open degradation. Runbook: [`docs/shared-backend-failure-runbook.md`](shared-backend-failure-runbook.md). VPS/compose prod example sets both flags explicitly.
- **Remaining risk**: concurrency admission and cache idempotency helpers still prefer availability on some Redis failures; flipping controls to fail-open during an incident is an operator decision that needs spend/abuse review.
- **Next actions**: review cache-idempotency failure policy for strict environments; add dashboards for `blackbox_shared_backend_failures_total`; rehearse Redis outage on staging/VPS.

## 3. Post-hoc quota accounting can overshoot (mitigated 2026-12-03)

- **Risk**: A turn that starts with almost no headroom can still spend a whole turn's budget, and concurrent turns can all spend against the same remainder. Daily counters were previously checked before the turn and updated only after it.
- **Current controls**: conservative preflight (`QUOTA_PREFLIGHT_ENABLED`, default `true`) prices the worst case from `max_llm_calls_per_turn`, `max_answer_tokens` and the budgeted context, then admits the turn only when the daily headroom covers it. The plan's call/token caps are carried into `GraphState` and enforced before each LLM call (mid-turn cancellation). Usage is settled once on **every** exit path, including client disconnect and errors, so failed turns still count. `blackbox_quota_preflight_rejections_total`, `blackbox_quota_overshoot_total` and `blackbox_tenant_quota_used` expose the outcome; overshoots are logged with a tenant id.
- **Remaining risk**: the estimate is deliberately pessimistic (a tight dollar budget can reject a turn that would have been cheap), and concurrent turns without a shared reservation can still overshoot by up to one admitted turn per in-flight request. The concurrency limit bounds that number.
- **Next actions**: tune the estimate against `blackbox_tenant_quota_used` samples; alert on `blackbox_quota_overshoot_total`; decide strict-vs-lenient dollar-budget policy per environment.

## 4. Prompt injection defense is heuristic

- **Risk**: Detection is still heuristic; novel phrasings and encoded payloads can evade it. Default mode flags but does not block; strict blocking is opt-in and may false-positive on legitimate incident text.
- **Current controls**: `blackbox/injection.py` (re-exported by `blackbox/api/guardrails.py`) normalises zero-width characters, leetspeak, whitespace and hyphen separators before matching eleven labelled heuristics, including delimiter and instruction-injection patterns. The same detector checks retrieved chunks: suspicious chunk ids/labels are surfaced in `GraphState.evidence_injection_flags`, the retrieve trace, logs and `blackbox_injection_flags_total{source,label}`; chunk text is never logged. The system prompt already treats evidence as data, and `guardrails.strict_injection_block` remains opt-in for user input. Output scrubbing and post-ground-check emission are unchanged.
- **Next actions**: evaluate model-based or layered classifiers for the cases heuristics miss; tune false positives against real incident prose before enabling strict blocking; decide whether flagged evidence should be dropped rather than merely surfaced (a product decision, not a silent filter).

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