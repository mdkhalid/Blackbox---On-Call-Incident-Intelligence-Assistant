#!/usr/bin/env bash
# Build and deploy an upgrade from the current git checkout, with a pre-upgrade
# database backup and automatic rollback to the previous commit if readiness or
# the smoke probe fails.
#
#   deploy/vps/upgrade.sh                 # git pull --ff-only, backup, deploy, verify
#   deploy/vps/upgrade.sh --no-pull       # deploy the checkout as-is
#   deploy/vps/upgrade.sh --rollback      # return to the last known-good commit
#
# Managed Postgres/Redis should be backed up with the provider's tooling; this
# script only takes a dump when the bundled local stack is detected.

set -euo pipefail
# shellcheck source=deploy/vps/lib.sh
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

PULL=1
ALLOW_DIRTY=0
SKIP_BACKUP=0
SKIP_SMOKE=0
ROLLBACK=0
KEEP="${BLACKBOX_BACKUP_KEEP:-7}"
STATE_DIR="${BLACKBOX_STATE_DIR:-$REPO_ROOT/deploy/vps/.state}"

usage() {
  cat <<'EOF'
Usage: upgrade.sh [options]

Options:
  --no-pull           Do not run `git pull --ff-only`
  --allow-dirty       Allow deploying with uncommitted changes
  --skip-backup       Skip the pre-upgrade Postgres dump (not recommended)
  --skip-smoke        Wait for readiness but skip the synthetic probe
  --rollback          Redeploy the last known-good commit recorded by this script
  --keep N            Keep the N newest backups (default: 7)
  --env-file PATH     Env file (default: deploy/compose/.env.prod)
  --local             Postgres/Redis run in the Compose stack (auto-detected)
  --managed           Postgres is external
  -h, --help          Show this help

Environment:
  BLACKBOX_ENV_FILE, BLACKBOX_BACKUP_KEEP, BLACKBOX_STATE_DIR,
  BLACKBOX_SMOKE_TOKEN, BLACKBOX_SMOKE_RETRIES
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --env-file) ENV_FILE="${2:?--env-file needs a path}"; shift 2 ;;
    --local) LOCAL_STACK=1; shift ;;
    --managed) LOCAL_STACK=0; shift ;;
    --no-pull) PULL=0; shift ;;
    --allow-dirty) ALLOW_DIRTY=1; shift ;;
    --skip-backup) SKIP_BACKUP=1; shift ;;
    --skip-smoke) SKIP_SMOKE=1; shift ;;
    --rollback) ROLLBACK=1; shift ;;
    --keep) KEEP="${2:?--keep needs a number}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

require_cmd git
init_deploy
mkdir -p -- "$STATE_DIR"
chmod 700 -- "$STATE_DIR"
LAST_GOOD="$STATE_DIR/last-good-sha"

deploy_stack() {
  log "building images and starting services"
  compose up -d --build --remove-orphans || return 1

  log "waiting for readiness"
  wait_for_ready "$(default_base_url)" "${BLACKBOX_SMOKE_RETRIES:-60}" 2 || return 1

  if [ "$SKIP_SMOKE" != "1" ]; then
    log "running synthetic probe"
    run_smoke_probe \
      "$(default_base_url)" \
      "${BLACKBOX_SMOKE_TOKEN:-}" \
      0 \
      "${BLACKBOX_SMOKE_TIMEOUT:-30}" || return 1
  fi
}

if [ "$ROLLBACK" = "1" ]; then
  [ -s "$LAST_GOOD" ] || die "no last-good commit recorded in $LAST_GOOD"
  target="$(cat "$LAST_GOOD")"
  current="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  [ "$target" != "$current" ] || die "already at the last-good commit: $target"
  log "rolling back source to $target"
  git -C "$REPO_ROOT" checkout --detach "$target"
  deploy_stack || die "rollback deploy failed; inspect compose logs"
  log "rollback complete: $target (detached HEAD; switch back to your branch when done)"
  exit 0
fi

if [ -n "$(git -C "$REPO_ROOT" status --porcelain)" ] && [ "$ALLOW_DIRTY" != "1" ]; then
  die "working tree has uncommitted changes; commit/stash them or pass --allow-dirty"
fi

branch="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
previous_sha="$(git -C "$REPO_ROOT" rev-parse HEAD)"

if [ "$PULL" = "1" ]; then
  log "pulling fast-forward on $branch"
  git -C "$REPO_ROOT" pull --ff-only
fi
new_sha="$(git -C "$REPO_ROOT" rev-parse HEAD)"

if [ "$SKIP_BACKUP" = "1" ]; then
  warn "skipping the pre-upgrade backup (--skip-backup)"
elif is_local_stack; then
  log "taking a pre-upgrade Postgres backup"
  "$SCRIPT_DIR/backup.sh" --env-file "$ENV_FILE" --local --keep "$KEEP"
else
  warn "managed Postgres detected; take a provider snapshot before continuing"
fi

if deploy_stack; then
  printf '%s\n' "$new_sha" >"$LAST_GOOD"
  log "upgrade complete: $new_sha"
  exit 0
fi

warn "deploy failed; rolling source back to $previous_sha"
if [ "$branch" = "HEAD" ]; then
  git -C "$REPO_ROOT" checkout --detach "$previous_sha"
else
  git -C "$REPO_ROOT" checkout "$branch"
  git -C "$REPO_ROOT" reset --hard "$previous_sha"
fi

if deploy_stack; then
  die "upgrade failed; rolled back to $previous_sha (previous version is running)"
fi
die "upgrade failed and the rollback deploy also failed; manual intervention required"
