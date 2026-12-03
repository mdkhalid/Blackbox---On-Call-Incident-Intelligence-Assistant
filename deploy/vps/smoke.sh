#!/usr/bin/env bash
# Verify a running VPS deployment: service state, readiness and a synthetic probe.
#
#   deploy/vps/smoke.sh --base-url https://blackbox.example.com
#   deploy/vps/smoke.sh --chat --token "$TOKEN"   # full turn, needs a valid token
#
# Exit code is non-zero on the first failed check, so a cron/systemd timer can alert.

set -euo pipefail
# shellcheck source=deploy/vps/lib.sh
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

BASE_URL=""
TOKEN="${BLACKBOX_SMOKE_TOKEN:-}"
CHAT=0
RETRIES="${BLACKBOX_SMOKE_RETRIES:-30}"
TIMEOUT="${BLACKBOX_SMOKE_TIMEOUT:-30}"
SHOW_COMPOSE=1

usage() {
  cat <<'EOF'
Usage: smoke.sh [options]

Options:
  --base-url URL      Public base URL (default: from BLACKBOX_DOMAIN)
  --token TOKEN       Bearer token for authenticated checks and --chat
  --chat              Run a full chat turn (requires a valid token)
  --retries N         Readiness attempts (default: 30, 2s apart)
  --timeout SECONDS   Per-request probe timeout (default: 30)
  --no-compose        Skip the docker compose ps summary
  --env-file PATH     Env file (default: deploy/compose/.env.prod)
  --local             Postgres/Redis run in the Compose stack (auto-detected)
  -h, --help          Show this help

Environment:
  BLACKBOX_ENV_FILE, BLACKBOX_BASE_URL, BLACKBOX_SMOKE_TOKEN,
  BLACKBOX_SMOKE_RETRIES, BLACKBOX_SMOKE_TIMEOUT
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --env-file) ENV_FILE="${2:?--env-file needs a path}"; shift 2 ;;
    --local) LOCAL_STACK=1; shift ;;
    --managed) LOCAL_STACK=0; shift ;;
    --base-url) BASE_URL="${2:?--base-url needs a value}"; shift 2 ;;
    --token) TOKEN="${2:?--token needs a value}"; shift 2 ;;
    --chat) CHAT=1; shift ;;
    --retries) RETRIES="${2:?--retries needs a number}"; shift 2 ;;
    --timeout) TIMEOUT="${2:?--timeout needs a number}"; shift 2 ;;
    --no-compose) SHOW_COMPOSE=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

init_deploy
[ -n "$BASE_URL" ] || BASE_URL="$(default_base_url)"

if [ "$SHOW_COMPOSE" = "1" ]; then
  log "service state:"
  compose ps || warn "could not read compose service state"
fi

log "waiting for $BASE_URL/health/ready"
if ! wait_for_ready "$BASE_URL" "$RETRIES" 2; then
  die "readiness did not pass after $RETRIES attempts"
fi

log "running synthetic probe"
if ! run_smoke_probe "$BASE_URL" "$TOKEN" "$CHAT" "$TIMEOUT"; then
  warn "recent api/worker logs:"
  compose logs --tail=50 api worker || true
  exit 1
fi

log "smoke OK: $BASE_URL"
