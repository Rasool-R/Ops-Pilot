# Troubleshooting

| Symptom | Likely cause | Check / fix |
|---|---|---|
| `/health/ready` 503, `schema_status: schema_not_initialized` or `schema_outdated` | migrations not applied | `docker compose run --rm migrate alembic upgrade head`; check `docker compose logs migrate` |
| `/health/ready` 503, `database_unreachable` | Postgres down / wrong `DATABASE_URL` | `docker compose ps postgres`, `pg_isready` |
| compose: `Bind for 127.0.0.1:<port> failed: port is already allocated` | host port in use by another process/container | find it: `docker ps` / `ss -ltnp` (Linux/mac) / `netstat -ano \| findstr :8001` (Windows); stop it or set `SIMULATOR_PORT`, `PROMETHEUS_PORT`, `ALERTMANAGER_PORT`, `APP_PORT`, `POSTGRES_PORT` in `.env` |
| compose: `required variable … is missing` | no secrets | `python scripts/init_local_secrets.py` |
| API `503 credentials not configured` | `API_KEYS` unset/malformed | see `.env.example` format `principal:role:token` |
| Webhook `401` from Alertmanager | token mismatch | `.secrets/webhook_token` must equal `WEBHOOK_SHARED_SECRET`; re-run init script with `--force` and recreate containers |
| Webhook `503` | `WEBHOOK_SHARED_SECRET` unset/placeholder | set a real value |
| Prometheus fires nothing | rules not loaded / expression | `curl :9090/api/v1/rules`; run `promtool test rules monitoring/tests/alert_rules_test.yaml`; rule path must be `/etc/prometheus/alert_rules.yaml` |
| One incident per alert instead of one per service | different `service_id` labels | all symptoms of a fault need the same `service_id` |
| Incident stuck `RUNNING` | worker died | reclaimed automatically after 10 min, or `POST /incidents/{id}/investigate` |
| Investigation `FAILED` | exception in a node | audit event `investigation.failed` has the thread id; re-POST `/investigate` resumes (same process only with the default in-memory saver) |
| `403 LIVE_EXECUTION_DISABLED` | dry-run-only mode | set `REMEDIATION_DRY_RUN_ONLY=false` and restart (intentional safety switch) |
| `403 PRECONDITION_NOT_MET` | fault already gone | check live metrics; nothing to remediate |
| `403 PRECONDITION_UNVERIFIABLE` | Prometheus unreachable / series missing | fix telemetry; execution fails closed |
| `409 EXECUTION_INDETERMINATE` | earlier execution crashed mid-action | inspect the target manually, reconcile, then resolve the incident by hand |
| Verification `ESCALATED` "poll budget" | no fresh scrape after the action | scrape interval vs `VERIFICATION_INTERVAL_SECONDS`/samples; check Prometheus target health |
| Simulator admin `401/503` | token wrong/unset | `SIMULATOR_ADMIN_TOKEN` must match in app and simulator |
| LLM never used | no real `LLM_API_KEY` | expected; deterministic wording is the fallback |
