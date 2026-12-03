#!/usr/bin/env bash
# Shared helpers for the free-tier VPS deployment scripts.
#
# Source this file from a script in this directory; do not run it directly.
# It is intentionally conservative: no command is run against a host until the
# caller has parsed flags and selected the managed or local Compose stack.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"

ENV_FILE="${BLACKBOX_ENV_FILE:-$REPO_ROOT/deploy/compose/.env.prod}"
LOCAL_STACK="${BLACKBOX_LOCAL_STACK:-}"
COMPOSE_CMD=()
COMPOSE_ARGS=()

log() {
  printf '[blackbox] %s\n' "$*"
}

warn() {
  printf '[blackbox] WARNING: %s\n' "$*" >&2
}

die() {
  printf '[blackbox] ERROR: %s\n' "$*" >&2
  exit 1
}

have() {
  command -v "$1" >/dev/null 2>&1
}

require_cmd() {
  have "$1" || die "required command not found: $1"
}

require_env_file() {
  [ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (copy deploy/compose/.env.prod.example)"
}

# Parse simple KEY=VALUE env files without evaluating shell code. Values are
# exported, so Docker Compose interpolation matches what the scripts read.
load_env_file() {
  local file="$1" line key value
  [ -r "$file" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      ''|'#'*) continue ;;
      'export '*) line="${line#export }" ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then
      value="${value:1:${#value}-2}"
    elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
      value="${value:1:${#value}-2}"
    fi
    export "$key=$value"
  done < "$file"
}

detect_compose() {
  if docker compose version >/dev/null 2>&1; then
    COMPOSE_CMD=(docker compose)
  elif have docker-compose; then
    COMPOSE_CMD=(docker-compose)
  else
    die "Docker Compose is not available (install the Compose plugin or docker-compose)"
  fi
}

# Resolve whether Postgres/Redis run in the Compose stack. An explicit flag wins;
# otherwise a DATABASE_URL pointing at the `postgres` service means local.
select_stack() {
  if [ -z "${LOCAL_STACK:-}" ]; then
    LOCAL_STACK="${BLACKBOX_LOCAL_STACK:-}"
  fi
  if [ -z "${LOCAL_STACK:-}" ]; then
    case "${DATABASE_URL:-}" in
      *"@postgres:"*|*"//postgres:"*) LOCAL_STACK=1 ;;
      *) LOCAL_STACK=0 ;;
    esac
  fi
  case "$LOCAL_STACK" in
    1|true|yes) LOCAL_STACK=1 ;;
    0|false|no) LOCAL_STACK=0 ;;
    *) die "BLACKBOX_LOCAL_STACK must be 0/1 (got: $LOCAL_STACK)" ;;
  esac

  COMPOSE_ARGS=(-f "$REPO_ROOT/deploy/compose/docker-compose.prod.yml")
  if [ "$LOCAL_STACK" = "1" ]; then
    COMPOSE_ARGS+=(-f "$REPO_ROOT/deploy/compose/docker-compose.prod-local.yml")
  fi
}

init_deploy() {
  require_cmd docker
  require_env_file
  ENV_FILE="$(cd -- "$(dirname -- "$ENV_FILE")" && pwd)/$(basename -- "$ENV_FILE")"
  load_env_file "$ENV_FILE"
  detect_compose
  select_stack
  # Compose reads service env_file from the compose directory; exporting the
  # resolved path lets --env-file point at a staging/production copy too.
  export BLACKBOX_ENV_FILE="$ENV_FILE"
}

compose() {
  ( cd "$REPO_ROOT" && "${COMPOSE_CMD[@]}" "${COMPOSE_ARGS[@]}" --env-file "$ENV_FILE" "$@" )
}

is_local_stack() {
  [ "$LOCAL_STACK" = "1" ]
}

require_local_postgres() {
  is_local_stack || die "this command needs the bundled local Postgres (use --local, or use your provider's snapshot tools for managed Postgres)"
  local running
  running="$(compose ps --status running --services 2>/dev/null || true)"
  if ! grep -qx 'postgres' <<<"$running"; then
    die "the postgres service is not running (start the stack first)"
  fi
}

dump_postgres() {
  local out="$1"
  require_local_postgres
  compose exec -T postgres pg_dump \
    -U "${POSTGRES_USER:-blackbox}" \
    -d "${POSTGRES_DB:-blackbox}" \
    --format=custom \
    --no-owner \
    --no-acl >"$out"
  [ -s "$out" ] || die "backup file is empty: $out"
}

default_base_url() {
  if [ -n "${BLACKBOX_BASE_URL:-}" ]; then
    printf '%s' "$BLACKBOX_BASE_URL"
    return
  fi
  case "${BLACKBOX_DOMAIN:-:80}" in
    :*) printf 'http://localhost%s' "${BLACKBOX_DOMAIN:-:80}" ;;
    *) printf 'https://%s' "$BLACKBOX_DOMAIN" ;;
  esac
}

wait_for_ready() {
  local url="$1" attempts="${2:-30}" delay="${3:-2}" i=0
  require_cmd curl
  until curl -fsS --max-time 5 "$url/health/ready" >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge "$attempts" ]; then
      return 1
    fi
    sleep "$delay"
  done
}

pick_python() {
  if [ -n "${PYTHON:-}" ]; then
    return
  fi
  if have python3; then
    PYTHON=python3
  elif have python; then
    PYTHON=python
  else
    die "python3/python not found; install Python 3 to run the smoke probe"
  fi
}

run_smoke_probe() {
  local url="$1" token="${2:-}" chat="${3:-0}" timeout="${4:-30}"
  pick_python
  local args=(scripts/smoke_probe.py --base-url "$url" --timeout "$timeout")
  if [ -n "$token" ]; then
    args+=(--token "$token")
  fi
  if [ "$chat" = "1" ]; then
    args+=(--chat)
  fi
  ( cd "$REPO_ROOT" && "$PYTHON" "${args[@]}" )
}

prune_backups() {
  local dir="$1" keep="$2" file
  case "$keep" in
    ''|*[!0-9]*) die "--keep must be a positive integer" ;;
  esac
  [ "$keep" -ge 1 ] || die "--keep must be at least 1"

  local old=()
  mapfile -t old < <(ls -1t "$dir"/blackbox-*.dump 2>/dev/null | tail -n +"$((keep + 1))")
  for file in "${old[@]}"; do
    [ -n "$file" ] || continue
    rm -f -- "$file" "$file.sha256"
    log "pruned old backup: $file"
  done
}
