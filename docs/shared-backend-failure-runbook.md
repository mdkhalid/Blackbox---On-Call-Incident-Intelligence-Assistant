# Shared backend failure runbook

This runbook covers Redis-backed shared controls used by the API: rate limiting and
tenant quotas. It applies to the Docker Compose/VPS deployment and any equivalent
production environment.

## Signals

- **Critical**: `BlackboxSharedBackendFailingClosed` — requests are rejected because a
  strict shared control cannot reach Redis.
- **Warning**: `BlackboxSharedBackendFailingOpen` — availability is preserved, but
  cost/abuse controls are degraded.
- Metric: `blackbox_shared_backend_failures_total{component,policy}`.
- Logs: `rate_limit_backend_failed`, `tenant_quota_backend_failed`,
  `tenant_quota_record_failed` with `fail_open`.

## Policy

| Env | Redis configured | Flag unset | Default |
|---|---:|---:|---|
| `dev` | any | yes | fail open (availability) |
| `prod` | yes | yes | **fail closed** (strict cost/abuse control) |
| any | any | explicitly set | use the configured value |

Flags:

- `RATE_LIMIT_FAIL_OPEN=true|false`
- `TENANT_QUOTA_FAIL_OPEN=true|false`

In production, keep these explicit in `.env.prod`. Do not flip to fail-open during an
outage without an operator decision; it trades abuse/cost risk for availability.

## Triage

1. **Confirm impact**
   - Check `/health/ready` and API 429/503 rates.
   - Check Prometheus: `increase(blackbox_shared_backend_failures_total[5m])`.
2. **Check Redis**
   - Compose/VPS: `docker compose ... ps redis`, `docker compose ... logs redis --tail=200`.
   - `redis-cli -u "$REDIS_URL" ping` from a trusted shell.
3. **Check network/DNS/TLS**
   - Verify `REDIS_URL`, security group/firewall, TLS (`rediss://` for managed Redis).
4. **Check app config**
   - Confirm `TRUSTED_PROXY_CIDRS` is correct (bad client IPs can look like quota/rate issues).
   - Confirm quota env vars are sane for the tenant load.

## Recovery

- **Preferred**: restore Redis. No config change required; counters resume on the shared backend.
- **Temporary availability override** (approved only): set the affected `*_FAIL_OPEN=true`,
  redeploy, and create an incident follow-up to revert after Redis recovery.
- **After recovery**: confirm failures stop incrementing, check 429 rate normalises, and
  review tenant spend/abuse logs for the fail-open window.

## VPS notes

- Keep Redis on a private network/interface; do not publish 6379 publicly.
- Use `appendonly yes` and `maxmemory-policy noeviction` for the queue/idempotency store.
- Back up the Postgres volume and `.env.prod` (secret) separately. Redis data is
  reconstructible for caches but queue/idempotency keys should be treated carefully.
