<div align="center">

# 🛰️ OpsPilot

### Stateful, Agentic AIOps Platform

**Alerts in → one correlated incident → evidence-based root cause → policy-gated fix → human approval → verified recovery.**


![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-agent%20workflow-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Prometheus](https://img.shields.io/badge/Prometheus-E6522C?logo=prometheus&logoColor=white)
![Docker](https://img.shields.io/badge/Docker%20Compose-2496ED?logo=docker&logoColor=white)
![Typing](https://img.shields.io/badge/mypy-strict-blue)
![Lint](https://img.shields.io/badge/ruff-checked-261230)

</div>

---

## Why OpsPilot?

Most "AI for ops" demos let an LLM talk to production directly. OpsPilot is built on the opposite premise:

> **The LLM proposes wording. It never holds authority.**

During an incident, OpsPilot ingests alerts, correlates them into a single incident, and runs a **LangGraph** root-cause investigation over bounded telemetry (Prometheus metrics, structured logs and approved runbooks). It then proposes a remediation that must pass **deterministic policy checks**, receive **explicit human approval**, execute **at most once**, and finally be **verified against fresh telemetry** before the incident can be marked `RESOLVED`.

Every step is persisted and auditable in PostgreSQL.

## ✨ Key Features

| | Feature | What it means |
|---|---|---|
| 🔗 | **Alert correlation** | Multiple Alertmanager alerts collapse into one incident instead of a page storm. |
| 🧠 | **Agentic RCA (LangGraph)** | A stateful graph investigates over metrics, logs and runbooks with bounded telemetry access. |
| 🔬 | **Epistemic separation** | Observed facts, hypotheses, recommendations and unknowns are distinct objects. Hypotheses are derived from evidence, never from a known scenario. |
| 🛡️ | **Policy-gated remediation** | Deterministic policy and live preconditions run immediately before any execution. |
| ✅ | **Human-in-the-loop approval** | Approver identity comes from the authenticated credential, and approval is bound to the exact proposal parameters. |
| 🔁 | **Execution ≠ Recovery** | A dry run, or an unchanged system, can never produce `RESOLVED`. Recovery is verified from fresh telemetry. |
| 🗃️ | **Auditable by design** | Separate state machines for incident lifecycle, investigation, approval, execution and verification, enforced with `CHECK` constraints. |
| 📈 | **Observable itself** | Exposes its own Prometheus metrics at `/metrics` and an HTML incident report at `/api/v1/incidents/{id}/ui`. |

## 🏗️ Architecture

```mermaid
flowchart LR
    SIM[Fault Simulator] --> PROM[Prometheus]
    PROM --> AM[Alertmanager]
    AM -- webhook --> API[FastAPI · OpsPilot]
    API --> COR[Correlation → Incident]
    COR --> RCA[LangGraph Investigation<br/>metrics · logs · runbooks]
    RCA --> PROP[Remediation Proposal]
    PROP --> POL{Policy Gate}
    POL -- pass --> APR[Human Approval]
    APR --> EXE[Execute at most once]
    EXE --> VER[Verify Recovery<br/>fresh telemetry]
    VER --> RES([RESOLVED])
    API <--> DB[(PostgreSQL<br/>audit trail)]
```

### Design principles

1. **Distinct state machines** for incident lifecycle, investigation, approval, remediation execution and recovery verification.
2. **Epistemic separation**: facts, hypotheses, recommendations and unknowns never get mixed.
3. **Authority is deterministic**: identity comes from credentials, approval is parameter-bound, policy is re-checked right before execution.
4. **Fail closed**: missing credentials or unsafe production settings reject the request or startup.

## 🧰 Tech Stack

| Layer | Technology |
|---|---|
| API | FastAPI, Uvicorn, Pydantic v2, pydantic-settings |
| Agent workflow | LangGraph, LangChain Core, langchain-openai, LangSmith |
| Persistence | PostgreSQL, SQLAlchemy 2.0, psycopg 3, Alembic migrations |
| Telemetry | Prometheus, Alertmanager, `prometheus-client`, httpx |
| Infra | Docker, Docker Compose |
| Quality | pytest, pytest-cov, ruff (incl. security `S` rules), mypy `strict`, pip-audit |

## 🚀 Quick Start (Docker Compose)

```bash
python scripts/init_local_secrets.py        # generates random secrets -> .env and .secrets/webhook_token
docker compose up --build -d                # postgres -> alembic migrate -> simulator / app / prometheus / alertmanager
curl -s localhost:8000/api/v1/health/ready  # {"status":"ready","schema_status":"ok", ...}
```

Credentials live in `.env` as `API_KEYS` using the format `principal:role:token`, with roles `viewer | operator | approver`.

### Walk through a demo incident

```bash
TOKEN_OP=...   # operator token from .env
TOKEN_AP=...   # approver token from .env
SIM=...        # SIMULATOR_ADMIN_TOKEN from .env

# 1. Inject a fault
curl -X POST localhost:8001/admin/scenario/trigger -H "Authorization: Bearer $SIM"

# 2. ~90s later Prometheus fires 3 alerts -> ONE incident, investigated in the background
curl -s localhost:8000/api/v1/incidents -H "Authorization: Bearer $TOKEN_OP"

# 3. Inspect the lifecycle and grab the proposal_id
curl -s localhost:8000/api/v1/incidents/<id>/lifecycle -H "Authorization: Bearer $TOKEN_OP"

# 4. Approve as a different principal (approver role)
curl -X POST localhost:8000/api/v1/approvals/proposals/<pid>/decide \
  -H "Authorization: Bearer $TOKEN_AP" -H 'content-type: application/json' \
  -d '{"decision":"APPROVED","reason":"Pool saturation confirmed."}'

# 5. Execute (dry run by default)
curl -X POST localhost:8000/api/v1/approvals/proposals/<pid>/execute \
  -H "Authorization: Bearer $TOKEN_OP" -H 'content-type: application/json' \
  -d '{"dry_run":false}'
```

> Live execution additionally requires `REMEDIATION_DRY_RUN_ONLY=false` in `.env`. The default is `true` (dry run only).

📄 HTML report: `GET /api/v1/incidents/<id>/ui` · 📊 Own metrics: `GET /metrics`

<details>
<summary><b>🪟 Windows (PowerShell)</b></summary>

Run from the project root with Docker Desktop running.

```powershell
python scripts\init_local_secrets.py
docker compose config -q; if ($LASTEXITCODE -eq 0) { "compose OK" }
docker compose up --build -d
docker compose logs migrate --tail 5
Invoke-RestMethod http://localhost:8000/api/v1/health/ready

# Full demo: fault -> alerts -> RCA -> approval -> dry run (add -Live for real remediation)
powershell -ExecutionPolicy Bypass -File .\scripts\demo_walkthrough.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\demo_walkthrough.ps1 -Live
```

`-Live` needs `REMEDIATION_DRY_RUN_ONLY=false` in `.env`, followed by `docker compose up -d opspilot-app`.

</details>

## 🔐 Safety Defaults

- `REMEDIATION_DRY_RUN_ONLY=true`, and it **cannot be overridden per request**.
- `USE_MOCK_TELEMETRY` and `REMEDIATION_EXECUTOR=mock` are **rejected** when `APP_ENV=production`.
- All ports bind to `127.0.0.1`.
- Every endpoint except `/health*` and `/metrics` requires credentials, and **fails closed** if none are configured.
- Role separation: `viewer` can read, `operator` can trigger execution, `approver` can approve.

See [`docs/security.md`](docs/security.md) for the full threat model and its **known gaps**.

## 🧪 Development & Quality

```bash
pip install -e ".[dev]"

ruff check . && ruff format --check . && mypy app tests evaluation scripts
pytest -m "not postgres"                                        # no external services needed
TEST_DATABASE_URL=postgresql+psycopg://... pytest -m postgres   # real PostgreSQL (⚠️ drops `public` schema!)

python -m evaluation.run_eval && python -m scripts.verify_mvp_readiness
```

## 🗂️ Project Structure

```text
.
├── app/            # FastAPI app, LangGraph workflow, policy, approval and execution logic
├── alembic/        # Database migrations
├── evaluation/     # RCA evaluation harness
├── monitoring/     # Prometheus / Alertmanager configuration
├── runbooks/       # Approved runbooks used as investigation context
├── scripts/        # Secrets bootstrap, demo walkthrough, readiness checks
├── tests/          # Unit and PostgreSQL-backed tests
├── docs/           # Architecture, security, data model, ADRs, ...
├── Dockerfile
└── docker-compose.yaml
```

## 📚 Documentation

[Architecture](docs/architecture.md) · [Graph workflow](docs/graph-workflow.md) · [Security](docs/security.md) · [Data model](docs/data-model.md) · [Integration contracts](docs/integration-contracts.md) · [Telemetry contracts](docs/telemetry-contracts.md) · [Testing](docs/testing.md) · [Evaluation](docs/evaluation.md) · [Deployment](docs/deployment.md) · [Troubleshooting](docs/troubleshooting.md) · [Implementation plan](docs/implementation-plan.md) · [Task board](docs/task-board.md) · [Collaboration](docs/collaboration.md) · [ADRs](docs/decisions)

## 🗺️ Roadmap

- [ ] Close the known gaps listed in `docs/security.md`
- [ ] Real remediation executors beyond the mock (e.g. Kubernetes)
- [ ] Additional telemetry sources and fault scenarios
- [ ] Grafana dashboard for OpsPilot's own metrics

---

<div align="center">
Built by <a href="https://github.com/Rasool-R"><b>Rasool-R</b></a> · If you find this useful, consider giving it a ⭐
</div>
