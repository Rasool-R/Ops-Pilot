# OpsPilot — Stateful Agentic AIOps Platform

OpsPilot ingests alerts, correlates them into incidents, runs a **LangGraph** root-cause investigation
over bounded telemetry (Prometheus metrics + structured logs + approved runbooks), proposes
**policy-gated** remediation, requires **explicit human approval**, executes at most once, and
**verifies recovery from fresh telemetry** before an incident can be marked resolved. Every step is
persisted and auditable in PostgreSQL.

## 1. Core principles
- **Distinct state machines** for incident lifecycle, investigation, approval, remediation execution
  and recovery verification (enforced by `CHECK` constraints).
- **Epistemic separation:** observed facts, hypotheses, recommendations and unknowns are separate
  objects. Hypotheses are derived from evidence, never from a known scenario.
- **The LLM proposes wording, never authority.** Approval identity comes from the authenticated
  credential; approval is bound to the proposal's parameters; deterministic policy and live
  preconditions run immediately before execution.
- **Execution ≠ recovery.** A dry run or an unchanged system never produces `RESOLVED`.

## 2. Quick start (Docker Compose)
```bash
python scripts/init_local_secrets.py      # random secrets -> .env and .secrets/webhook_token
docker compose up --build -d              # postgres -> migrate (alembic) -> simulator/app/prometheus/alertmanager
curl -s localhost:8000/api/v1/health/ready   # {"status":"ready", "schema_status":"ok", ...}
```
Credentials live in `.env` (`API_KEYS`: `principal:role:token`, roles `viewer|operator|approver`).

Walk through the demo incident:
```bash
TOKEN_OP=...   # operator token from .env      TOKEN_AP=...   # approver token from .env
SIM=...        # SIMULATOR_ADMIN_TOKEN from .env
curl -X POST localhost:8001/admin/scenario/trigger -H "Authorization: Bearer $SIM"
# ~90 s later Prometheus fires 3 alerts -> ONE incident, investigated in the background
curl -s localhost:8000/api/v1/incidents -H "Authorization: Bearer $TOKEN_OP"
curl -s localhost:8000/api/v1/incidents/<id>/lifecycle -H "Authorization: Bearer $TOKEN_OP"   # -> proposal_id
curl -X POST localhost:8000/api/v1/approvals/proposals/<pid>/decide -H "Authorization: Bearer $TOKEN_AP" \
     -H 'content-type: application/json' -d '{"decision":"APPROVED","reason":"Pool saturation confirmed."}'
# Live execution additionally requires REMEDIATION_DRY_RUN_ONLY=false in .env (default: true = dry run only)
curl -X POST localhost:8000/api/v1/approvals/proposals/<pid>/execute -H "Authorization: Bearer $TOKEN_OP" \
     -H 'content-type: application/json' -d '{"dry_run":false}'
```
HTML report: `GET /api/v1/incidents/<id>/ui`. Own metrics: `GET /metrics`.

### Windows (PowerShell)
Run everything from the project root in PowerShell with Docker Desktop running (`&&`, `tail`, `grep`
and `curl -H` are bash-only; use the forms below).
```powershell
python scripts\init_local_secrets.py
docker compose config -q; if ($LASTEXITCODE -eq 0) { "compose OK" }
docker compose up --build -d
docker compose logs migrate --tail 5
Invoke-RestMethod http://localhost:8000/api/v1/health/ready
# full demo (fault -> alerts -> RCA -> approval -> dry run); add -Live for real remediation
powershell -ExecutionPolicy Bypass -File .\scripts\demo_walkthrough.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\demo_walkthrough.ps1 -Live
```
`-Live` needs `REMEDIATION_DRY_RUN_ONLY=false` in `.env` followed by `docker compose up -d opspilot-app`.

## 3. Local development
```bash
pip install -e ".[dev]"
ruff check . && ruff format --check . && mypy app tests evaluation scripts
pytest -m "not postgres"                                  # no external services needed
TEST_DATABASE_URL=postgresql+psycopg://... pytest -m postgres   # real PostgreSQL (drops `public`!)
python -m evaluation.run_eval && python -m scripts.verify_mvp_readiness
```

## 4. Safety defaults
`REMEDIATION_DRY_RUN_ONLY=true` (cannot be overridden per request), `USE_MOCK_TELEMETRY` and
`REMEDIATION_EXECUTOR=mock` are rejected when `APP_ENV=production`, all ports bind to `127.0.0.1`,
every endpoint except `/health*` and `/metrics` requires credentials and fails closed if none are
configured. See [docs/security.md](docs/security.md) for the model and its **known gaps**.

## 5. Documentation
[Architecture](docs/architecture.md) · [Graph workflow](docs/graph-workflow.md) ·
[Security](docs/security.md) · [Data model](docs/data-model.md) ·
[Integration contracts](docs/integration-contracts.md) · [Telemetry contracts](docs/telemetry-contracts.md) ·
[Testing](docs/testing.md) · [Evaluation](docs/evaluation.md) · [Deployment](docs/deployment.md) ·
[Troubleshooting](docs/troubleshooting.md) · [Implementation plan & evidence](docs/implementation-plan.md) ·
[Task board](docs/task-board.md) · [Collaboration](docs/collaboration.md) ·
[ADRs](docs/decisions/)
