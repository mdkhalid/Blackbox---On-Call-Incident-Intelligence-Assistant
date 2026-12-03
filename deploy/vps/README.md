# Free-tier VPS deployment

This path runs Blackbox on any small Linux VM (Oracle Always Free, Hetzner, DigitalOcean,
local homelab, etc.) using the existing Docker Compose production stack. It keeps the
dev workflow intact: no AWS account, no Kubernetes required.

## What you need

- A Linux VM with Docker Engine + Compose plugin.
- Ports 80/443 open (and 22 for SSH). Do **not** expose Postgres/Redis.
- A domain name if you want automatic HTTPS through Caddy. Without a domain, keep
  `BLACKBOX_DOMAIN=:80` and put the VM behind a private network or an external TLS proxy.
- An LLM provider key and an auth secret.

## Quick start

```bash
# on the VPS
git clone <your-repo> /opt/blackbox
cd /opt/blackbox
cp deploy/compose/.env.prod.example deploy/compose/.env.prod
# edit .env.prod: set AUTH_JWT_SECRET, OPENAI_API_KEY, domain, passwords, URLs
```

For an all-in-one single VM (Postgres + Redis on the same host):

```bash
# in .env.prod
# DATABASE_URL=postgresql://blackbox:<POSTGRES_PASSWORD>@postgres:5432/blackbox
# REDIS_URL=redis://redis:6379/0
# POSTGRES_PASSWORD=<strong password>

docker compose -f deploy/compose/docker-compose.prod.yml \
  -f deploy/compose/docker-compose.prod-local.yml \
  --env-file deploy/compose/.env.prod up -d --build
```

For managed Postgres/Redis (recommended when available), use only
`docker-compose.prod.yml` and point `DATABASE_URL`/`REDIS_URL` at those services.

## Operate

Every operation lives in `deploy/vps/*.sh`. They share `lib.sh`, source the env
file, auto-detect whether Postgres/Redis run inside the Compose stack (or set
`--local` / `--managed` explicitly), and expect all commands to run on the VPS
with Docker and Compose installed. On Oracle Always Free Ubuntu, that is
`sudo apt install docker.io docker-compose-v2` (v2 plugin required).

| Script | Purpose |
|---|---|
| `deploy/vps/smoke.sh` | Readiness + synthetic probe; non-zero exit for cron/systemd alerting |
| `deploy/vps/backup.sh` | Dump the bundled Postgres (custom format, mode 600, sha256, retention) |
| `deploy/vps/restore.sh` | Safety dump, stop API/worker, restore in one transaction, migrate, verify |
| `deploy/vps/upgrade.sh` | `git pull --ff-only`, pre-upgrade backup, build/deploy, verify, auto-rollback |

Common options: `--env-file PATH` (default `deploy/compose/.env.prod`),
`--local` / `--managed`, and `BLACKBOX_*` environment variables shown in each
script's `--help`.

### Deploy a new release

```bash
deploy/vps/upgrade.sh                # pull + backup + build + deploy + verify
deploy/vps/upgrade.sh --no-pull      # deploy the current checkout
deploy/vps/upgrade.sh --rollback     # back to the last recorded known-good commit
```

`upgrade.sh` records the last known-good commit in `deploy/vps/.state/` and
rolls the source back and redeploys automatically if readiness or the smoke
probe fails. With the bundled local stack it takes a pre-upgrade Postgres dump
as well.

### Backups and restore

```bash
deploy/vps/backup.sh --local --keep 14
deploy/vps/restore.sh backups/blackbox-20260101T000000Z.dump --yes
```

Backups are written to `backups/` (git-ignored, mode 600, with a `.sha256`).
`restore.sh` refuses to run without `--yes`, refuses to replace a database that
already has conversations without `--force`, and stops API/worker during the
restore. Managed Postgres: use the provider's snapshot/PITR instead of these
scripts, and keep the SQL dumps off the VM (sync `backups/` off-host).

### Schedule with systemd

Install the unit files as root and enable the timers:

```bash
sudo install -m 644 deploy/vps/systemd/*.service deploy/vps/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now blackbox-backup.timer blackbox-smoke.timer
```

- `blackbox-backup.timer` — daily 03:17 UTC Postgres dump, 7-day retention.
- `blackbox-smoke.timer` — synthetic probe every 5 minutes; check
  `systemctl status blackbox-smoke.service` after alerts.

Both units assume the repo at `/opt/blackbox` with an unprivileged user named
`blackbox` that is a member of the `docker` group; edit paths/user inline if
your host differs.

## Verify

Use the script, or run the pieces by hand:

```bash
deploy/vps/smoke.sh
curl -fsS http://localhost/health/ready
docker compose -f deploy/compose/docker-compose.prod.yml --env-file deploy/compose/.env.prod ps
docker compose -f deploy/compose/docker-compose.prod.yml --env-file deploy/compose/.env.prod logs --tail=100 api worker
```

## Production defaults

The compose prod example sets strict shared-backend failure policy:

- `TENANT_QUOTA_FAIL_OPEN=false`
- `RATE_LIMIT_FAIL_OPEN=false`

With Redis configured in `ENV=prod`, unset flags also default to strict. This prevents
silent cost/abuse overrun during Redis outages. If you intentionally choose availability,
set them to `true` explicitly and follow [`docs/shared-backend-failure-runbook.md`](../../docs/shared-backend-failure-runbook.md).

## Backups and updates

The scripts do this for you (see **Operate** above); the manual equivalents:

```bash
# Postgres backup (local compose override)
docker compose -f deploy/compose/docker-compose.prod.yml \
  -f deploy/compose/docker-compose.prod-local.yml \
  --env-file deploy/compose/.env.prod \
  exec -T postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > backup.sql

# Update
git pull --ff-only
docker compose -f deploy/compose/docker-compose.prod.yml \
  -f deploy/compose/docker-compose.prod-local.yml \
  --env-file deploy/compose/.env.prod up -d --build
```

`migrate` runs before API/worker start. Roll back by checking out the previous commit and
redeploying, or pinning `BLACKBOX_TAG` to a known-good image.

## Security checklist

- Keep `.env.prod` mode `600`; never commit it.
- Use a real JWT issuer/JWKS for multi-user production; HS256 secret is acceptable only for a small controlled deployment.
- Keep Postgres/Redis private. Only Caddy ports 80/443 should be public.
- Set `TRUSTED_PROXY_CIDRS` to the Docker network / reverse proxy CIDR that actually reaches the API.
- Run `deploy/vps/smoke.sh` (or `python scripts/smoke_probe.py`) after deploy and on a timer.
- Sync `backups/` off the VM (object storage/restic); a backup on the same disk is not a backup.
- Review [`docs/security-remaining-risks.md`](../../docs/security-remaining-risks.md) before exposing the service publicly.
