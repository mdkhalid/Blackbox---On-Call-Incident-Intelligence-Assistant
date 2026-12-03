#!/usr/bin/env bash
# Back up the bundled local Postgres database to a compressed custom-format dump.
#
#   deploy/vps/backup.sh                     # auto-detect the local stack
#   deploy/vps/backup.sh --local --keep 14
#
# Managed Postgres should use the provider's snapshot/backup feature instead.
# The dump is written with mode 600 because it contains tenant data.

set -euo pipefail
# shellcheck source=deploy/vps/lib.sh
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

OUTPUT_DIR="${BLACKBOX_BACKUP_DIR:-$REPO_ROOT/backups}"
KEEP="${BLACKBOX_BACKUP_KEEP:-7}"
INCLUDE_ENV=0

usage() {
  cat <<'EOF'
Usage: backup.sh [options]

Options:
  --env-file PATH     Env file (default: deploy/compose/.env.prod)
  --local             Postgres/Redis run in the Compose stack (auto-detected)
  --managed           Postgres is external; use the provider's backup tooling
  --output-dir DIR    Where to write blackbox-<timestamp>.dump
  --keep N            Keep the N newest dumps (default: 7; minimum 1)
  --include-env       Also copy the env file (contains secrets) to the backup dir
  -h, --help          Show this help

Environment:
  BLACKBOX_ENV_FILE, BLACKBOX_BACKUP_DIR, BLACKBOX_BACKUP_KEEP
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --env-file) ENV_FILE="${2:?--env-file needs a path}"; shift 2 ;;
    --local) LOCAL_STACK=1; shift ;;
    --managed) LOCAL_STACK=0; shift ;;
    --output-dir) OUTPUT_DIR="${2:?--output-dir needs a path}"; shift 2 ;;
    --keep) KEEP="${2:?--keep needs a number}"; shift 2 ;;
    --include-env) INCLUDE_ENV=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

init_deploy
if ! is_local_stack; then
  die "managed Postgres detected; use your provider's snapshot/backup feature instead"
fi

mkdir -p -- "$OUTPUT_DIR"
chmod 700 -- "$OUTPUT_DIR"

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
dump="$OUTPUT_DIR/blackbox-$timestamp.dump"

log "dumping Postgres to $dump"
dump_postgres "$dump"
chmod 600 -- "$dump"

if have sha256sum; then
  sha256sum -- "$dump" >"$dump.sha256"
elif have shasum; then
  shasum -a 256 -- "$dump" >"$dump.sha256"
else
  warn "no sha256sum/shasum; backup written without a checksum"
fi

if [ "$INCLUDE_ENV" = "1" ]; then
  env_copy="$OUTPUT_DIR/blackbox-$timestamp.env"
  install -m 600 "$ENV_FILE" "$env_copy"
  warn "env copy contains secrets: $env_copy (store it encrypted/offline)"
fi

prune_backups "$OUTPUT_DIR" "$KEEP"
log "backup complete: $dump"
