# Deployment and operations

## Local / disposable stack
```bash
python scripts/init_local_secrets.py        # .env + .secrets/webhook_token (random, mode 0600 / 0644)
docker compose up --build -d
docker compose ps
curl -s http://127.0.0.1:8000/api/v1/health/ready
```
Start-up order: `postgres` (healthy) → `migrate` (`alembic upgrade head`, must succeed) →
`ecomm-simulator` (healthy) → `prometheus`, `alertmanager`, `opspilot-app`.
`/health/ready` is `503` until the schema is at the Alembic head, so a running container does not
imply a correct schema.

Defaults: real Prometheus telemetry (`USE_MOCK_TELEMETRY=false`), simulator executor,
`REMEDIATION_DRY_RUN_ONLY=true`. Set `REMEDIATION_DRY_RUN_ONLY=false` in `.env` **and** restart to
allow live remediation against the simulator.

## Migrations
```bash
docker compose run --rm migrate alembic upgrade head      # or: alembic upgrade head (host)
docker compose run --rm migrate alembic current
```
Rollback: `alembic downgrade 0003_remediation_schema` (tested). Take a backup first.

## Backup and restore (drilled on PostgreSQL 16)
```bash
# backup (custom format, consistent snapshot)
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > opspilot_$(date +%F).dump

# restore into a NEW database and verify
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" opspilot_restore'
docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d opspilot_restore --no-owner' < opspilot_2026-11-22.dump
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d opspilot_restore -tAc "select version_num from alembic_version"'
```
Drill result (2026-11-22): 1 incident and 3 audit events restored, `alembic_version =
0004_integrity_hardening`, the append-only trigger was present and blocked `DELETE`. Backup
scheduling/off-site copies are **not** automated here; run the drill on your real target before
relying on it.

## Operations
- Logs: `docker compose logs -f opspilot-app` (JSON, secrets redacted).
- Metrics: `http://127.0.0.1:8000/metrics` (scraped by Prometheus job `opspilot-app`).
- Rotate secrets: `python scripts/init_local_secrets.py --force`, then `docker compose up -d --force-recreate`.
- Production: terminate TLS in front of the API, set `APP_ENV=production`, supply secrets from a
  secret manager, use a durable LangGraph checkpointer, pin image digests (see security.md gaps).
