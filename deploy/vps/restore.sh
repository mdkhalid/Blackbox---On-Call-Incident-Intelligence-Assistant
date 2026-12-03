#!/usr/bin/env bash
# Restore the bundled local Postgres database from a backup.sh dump.
#
#   deploy/vps/restore.sh backups/blackbox-20260101T000000Z.dump --yes
#
# Restore is deliberately explicit: it takes a safety backup, stops API/worker,
# restores inside one transaction, re-runs migrations and waits for readiness.
# It refuses to replace a database that already contains conversations unless
# --force is given.

set -euo pipefail
# shellcheck source=deploy/vps/lib.sh
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

DUMP=""
ASSUME_YES=0
FORCE=0
STOP_SERVICES=1
SAFETY_BACKUP=1
OUTPUT_DIR="${BLACKBOX_BACKUP_DIR:-$REPO_ROOT/backups}"
SERVICES_STOPPED=0

usage() {
  cat <<'EOF'
Usage: restore.sh DUMP [options]

Options:
  --yes               Required; acknowledges the database will be replaced
  --force             Replace a database that already has conversations
  --no-safety-backup  Skip the pre-restore dump (not recommended)
  --no-stop           Leave API/worker running during restore (not recommended)
  --output-dir DIR    Where to write the safety backup
  --env-file PATH     Env file (default: deploy/compose/.env.prod)
  --local             Postgres/Redis run in the Compose stack (auto-detected)
  -h, --help          Show this help

Environment:
  BLACKBOX_ENV_FILE, BLACKBOX_BACKUP_DIR
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --env-file) ENV_FILE="${2:?--env-file needs a path}"; shift 2 ;;
    --local) LOCAL_STACK=1; shift ;;
    --managed) LOCAL_STACK=0; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    --force) FORCE=1; shift ;;
    --no-safety-backup) SAFETY_BACKUP=0; shift ;;
    --no-stop) STOP_SERVICES=0; shift ;;
    --output-dir) OUTPUT_DIR="${2:?--output-dir needs a path}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown option: $1 (see --help)" ;;
    *)
      [ -z "$DUMP" ] || die "only one dump file may be given"
      DUMP="$1"
      shift
      ;;
  esac
done

[ -n "$DUMP" ] || die "missing dump file (see --help)"
[ -f "$DUMP" ] && [ -s "$DUMP" ] || die "dump file is missing or empty: $DUMP"
[ "$ASSUME_YES" = "1" ] || die "refusing to replace the database without --yes"

init_deploy
require_local_postgres

if [ "$SAFETY_BACKUP" = "1" ]; then
  mkdir -p -- "$OUTPUT_DIR"
  chmod 700 -- "$OUTPUT_DIR"
  safety="$OUTPUT_DIR/pre-restore-$(date -u +%Y%m%dT%H%M%SZ).dump"
  log "safety backup: $safety"
  dump_postgres "$safety"
  chmod 600 -- "$safety"
fi

if [ "$FORCE" != "1" ]; then
  has_table="$(compose exec -T postgres psql \
    -U "${POSTGRES_USER:-blackbox}" \
    -d "${POSTGRES_DB:-blackbox}" \
    -tAc "SELECT to_regclass('public.conversations') IS NOT NULL" | tr -d '[:space:]')"
  if [ "$has_table" = "t" ]; then
    rows="$(compose exec -T postgres psql \
      -U "${POSTGRES_USER:-blackbox}" \
      -d "${POSTGRES_DB:-blackbox}" \
      -tAc "SELECT count(*) FROM conversations" | tr -d '[:space:]')"
    if [ "${rows:-0}" != "0" ]; then
      die "database has $rows conversations; pass --force after verifying the dump"
    fi
  fi
fi

restart_on_exit() {
  local rc=$?
  if [ "$SERVICES_STOPPED" = "1" ]; then
    log "restarting api/worker after restore attempt"
    compose up -d api worker >/dev/null 2>&1 || warn "could not restart api/worker; check compose logs"
  fi
  exit "$rc"
}
trap restart_on_exit EXIT

if [ "$STOP_SERVICES" = "1" ]; then
  log "stopping api/worker to release database connections"
  compose stop api worker
  SERVICES_STOPPED=1
fi

log "restoring $DUMP"
compose exec -T postgres pg_restore \
  -U "${POSTGRES_USER:-blackbox}" \
  -d "${POSTGRES_DB:-blackbox}" \
  --clean --if-exists --no-owner --no-acl --single-transaction <"$DUMP"

log "running migrations to bring an older dump up to date"
compose run --rm migrate

log "starting api/worker"
compose up -d api worker
SERVICES_STOPPED=0

if wait_for_ready "$(default_base_url)" "${BLACKBOX_SMOKE_RETRIES:-30}" 2; then
  log "restore complete; readiness probe passed"
else
  die "restore finished but /health/ready did not pass; check compose logs"
fi
