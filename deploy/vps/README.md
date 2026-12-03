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

## Verify

```bash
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

## Backups

Back up Postgres regularly and keep `.env.prod` in a secret manager/offline vault.

```bash
# Postgres backup (local compose override)
docker compose -f deploy/compose/docker-compose.prod.yml \
  -f deploy/compose/docker-compose.prod-local.yml \
  --env-file deploy/compose/.env.prod \
  exec -T postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > backup.sql
```

Test restores on a throwaway VM before trusting the backup.

## Updates

```bash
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
- Run `python scripts/smoke_probe.py --base-url https://your-domain` after deploy.
- Review [`docs/security-remaining-risks.md`](../../docs/security-remaining-risks.md) before exposing the service publicly.
