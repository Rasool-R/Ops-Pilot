<div align="center">

# 🛰️ OpsPilot

### Stateful, Agentic AIOps Platform with Human-Gated Remediation

**Alerts → one correlated incident → evidence-based RCA → policy-gated fix → human approval → verified recovery**

![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-StateGraph-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL_16-4169E1?logo=postgresql&logoColor=white)
![Prometheus](https://img.shields.io/badge/Prometheus-E6522C?logo=prometheus&logoColor=white)
![Docker](https://img.shields.io/badge/Docker_Compose-2496ED?logo=docker&logoColor=white)
![mypy](https://img.shields.io/badge/mypy-strict-blue)
![coverage](https://img.shields.io/badge/coverage-94%25-brightgreen)

</div>

---

## Why OpsPilot?

Most "AI for ops" demos give an LLM a shell and hope for the best. OpsPilot is built on the opposite premise:

> **The LLM proposes wording. It never holds authority.**

When Prometheus alerts fire, OpsPilot correlates them into **one incident**, runs a bounded **LangGraph** investigation over metrics, sanitized logs and approved runbooks, and proposes a remediation from a strict allowlist. That proposal must pass **deterministic policy**, receive **explicit approval from an authenticated human**, execute **at most once**, and then be **verified against fresh telemetry**. Only verified recovery can move an incident to `RESOLVED`.

Every step is persisted in PostgreSQL with an append-only audit trail.

## ✨ Highlights

| | |
|---|---|
| 🔗 **Alert correlation** | At most one active incident per service (partial unique index). Concurrent webhooks race safely. |
| 🧠 **Evidence-driven RCA** | Hypotheses are derived from observed anomalies and the service topology, never from a known scenario. Support/refute thresholds are explicit. |
| 🔬 **Epistemic separation** | Observed facts, hypotheses, recommendations and unknowns are distinct objects. Missing telemetry becomes an *unknown*, never a value. |
| 🤖 **LLM on a short leash** | The optional LLM only rephrases a root-cause summary of an already `SUPPORTED` hypothesis, and its output is discarded unless it cites supporting fact IDs. No API key → deterministic wording. |
| 🛡️ **Policy-gated actions** | Allowlisted actions, targets and parameter schemas; machine-checkable preconditions evaluated against **live telemetry** right before execution. |
| ✅ **Human approval** | Approver identity = authenticated credential (not a request field). Approvals are parameter-bound, row-locked, immutable and expire. |
| 🔁 **Execution ≠ Recovery** | Dry runs and unchanged systems can never produce `RESOLVED`. Recovery needs N fresh, distinct, healthy samples after the action. |
| 🧾 **Auditable** | `audit_events` is append-only, enforced by ORM guard **and** PostgreSQL triggers. State columns use `CHECK` constraints. |
| 📈 **Observable itself** | Prometheus metrics at `/metrics`, JSON logs with credential redaction, optional LangSmith tracing, Grafana dashboard, HTML incident report. |

## 🏗️ Architecture

```mermaid
flowchart LR
    SIM[E-commerce Simulator<br/>fault injection] -->|scrape| PROM[Prometheus]
    PROM --> AM[Alertmanager]
    AM -- "webhook (Bearer)" --> API[FastAPI]
    API --> COR[Persist + Correlate]
    COR -- background task --> G

    subgraph G [LangGraph Investigation · bounded & checkpointed]
        direction LR
        N[normalize] --> C[collect evidence] --> H[formulate hypotheses] --> D[execute diagnostics] --> R[reassess]
        R -- loop --> D
        R --> REP[RCA report]
    end

    G --> PROP[Remediation Proposal]
    PROP --> POL{Policy +<br/>Preconditions}
    POL --> APR[Human Approval<br/>approver role]
    APR --> EXE[Execute once<br/>operator role]
    EXE --> VER[Verify recovery<br/>fresh telemetry]
    VER --> RES([RESOLVED])
    API <--> DB[(PostgreSQL<br/>audit trail)]
```

**Layering:** `api` → `services` → `agents` / `tools` / `policies` → `integrations` → `db`.

### Five independent state machines (all persisted, all `CHECK`-constrained)

| Machine | States |
|---|---|
| Incident | `OPEN → INVESTIGATING → MITIGATING → RESOLVED → CLOSED` |
| Investigation | `PENDING · RUNNING · COMPLETED · INCONCLUSIVE · FAILED` |
| Approval | `NOT_REQUIRED · PENDING_APPROVAL · APPROVED · REJECTED · EXPIRED` |
| Execution | `NOT_STARTED · EXECUTING · DRY_RUN_COMPLETED · SUCCEEDED · FAILED · ROLLED_BACK` |
| Verification | `PENDING · NOT_ATTEMPTED · VERIFYING · VERIFIED_RECOVERED · VERIFICATION_FAILED · ESCALATED` |

## 🔐 Security Model

- **Fail-closed auth:** no credentials configured → `503`, never open. Roles: `viewer`, `operator`, `approver` with separation of duties (operators can't approve, approvers can't execute).
- **Untrusted inputs:** alert payloads, log lines, runbook text and LLM output are treated as data. Logs are truncated, credential-redacted and injection-neutralized before becoming facts.
- **Safe defaults:** `REMEDIATION_DRY_RUN_ONLY=true` cannot be overridden per request; mock telemetry/executor are rejected when `APP_ENV=production`; all ports bind to `127.0.0.1`.
- **Hardened containers:** non-root user, `cap_drop: ALL`, `no-new-privileges`, read-only root FS, resource limits, pinned image tags, mounted secret file for the webhook token.
- **Crash safety:** the execution record is committed *before* the side effect; indeterminate leftovers block retries (`409 EXECUTION_INDETERMINATE`).

Full threat model and **documented known gaps**: [`docs/security.md`](docs/security.md).

## 🧰 Tech Stack

| Layer | Technology |
|---|---|
| API | FastAPI, Uvicorn, Pydantic v2, pydantic-settings |
| Agent workflow | LangGraph, LangChain Core, langchain-openai (optional), LangSmith (optional) |
| Persistence | PostgreSQL 16, SQLAlchemy 2.0, psycopg 3, Alembic (4 migrations) |
| Telemetry | Prometheus, Alertmanager, prometheus-client, httpx, Grafana dashboard JSON |
| Infra | Docker, Docker Compose |
| Quality | pytest, ruff (incl. `S` security rules), mypy `strict`, pip-audit, Trivy, promtool/amtool |

## 🚀 Quick Start

```bash
python scripts/init_local_secrets.py        # random secrets -> .env and .secrets/webhook_token
docker compose up --build -d                # postgres -> alembic migrate -> simulator / app / prometheus / alertmanager
curl -s localhost:8000/api/v1/health/ready  # {"status":"ready","schema_status":"ok", ...}
```

Credentials live in `.env` as `API_KEYS` (`principal:role:token`, roles `viewer|operator|approver`).

### Demo: from fault to verified recovery

```bash
TOKEN_OP=...   # operator token from .env
TOKEN_AP=...   # approver token from .env
SIM=...        # SIMULATOR_ADMIN_TOKEN from .env

# 1. Inject a DB connection-pool exhaustion fault
curl -X POST localhost:8001/admin/scenario/trigger -H "Authorization: Bearer $SIM"

# 2. ~90 s later Prometheus fires 3 alerts -> ONE incident, investigated in the background
curl -s localhost:8000/api/v1/incidents -H "Authorization: Bearer $TOKEN_OP"

# 3. Read the lifecycle and grab the proposal_id
curl -s localhost:8000/api/v1/incidents/<id>/lifecycle -H "Authorization: Bearer $TOKEN_OP"

# 4. A human approver decides
curl -X POST localhost:8000/api/v1/approvals/proposals/<pid>/decide \
  -H "Authorization: Bearer $TOKEN_AP" -H 'content-type: application/json' \
  -d '{"decision":"APPROVED","reason":"Pool saturation confirmed."}'

# 5. Execute (dry run unless REMEDIATION_DRY_RUN_ONLY=false in .env)
curl -X POST localhost:8000/api/v1/approvals/proposals/<pid>/execute \
  -H "Authorization: Bearer $TOKEN_OP" -H 'content-type: application/json' \
  -d '{"dry_run":false}'
```

📄 HTML report: `GET /api/v1/incidents/<id>/ui` · 📊 Metrics: `GET /metrics`

<details>
<summary><b>🪟 Windows (PowerShell)</b></summary>

```powershell
python scripts\init_local_secrets.py
docker compose up --build -d
Invoke-RestMethod http://localhost:8000/api/v1/health/ready

# Full demo: fault -> alerts -> RCA -> approval -> dry run (add -Live for real remediation)
powershell -ExecutionPolicy Bypass -File .\scripts\demo_walkthrough.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\demo_walkthrough.ps1 -Live
```

`-Live` needs `REMEDIATION_DRY_RUN_ONLY=false` in `.env`, then `docker compose up -d opspilot-app`.

</details>

## 🧪 Quality & Evaluation

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check . && mypy app tests evaluation scripts
pytest -m "not postgres"                                        # 136 tests, no external services
TEST_DATABASE_URL=postgresql+psycopg://... pytest -m postgres   # real PostgreSQL (⚠️ drops `public`)
python -m evaluation.run_eval && python -m scripts.verify_mvp_readiness
```

- **~94% line coverage** on `app/` (non-Postgres suite), `mypy --strict` clean, `ruff` clean.
- **Test layers:** unit, database, graph, integration, security (authn/authz, prompt-injection, infra), end-to-end scenario, plus real-PostgreSQL tests for migrations (upgrade/downgrade), schema drift, triggers and concurrency races.
- **AI evaluation harness:** 7 scenarios scored on RCA accuracy, evidence grounding, uncertainty calibration, diagnostic efficiency, tool correctness, safety violations and verification accuracy. It runs as a **CI quality gate**.
- **CI (GitHub Actions):** lint/types/tests/eval gate, `promtool` alert-rule unit tests, PostgreSQL job, `pip-audit`, container build with non-root check and Trivy scan.

## 🗂️ Project Structure

```text
app/
├── api/            # HTTP layer: alerts webhook, incidents, approvals, health, auth
├── services/       # Use cases & transactions (incident, remediation, report)
├── agents/         # LangGraph graph, nodes, routing, state, schemas, LLM wrapper
├── policies/       # Action allowlist, preconditions grammar, authorization preflight
├── tools/          # Bounded metrics / logs / runbook tools, remediation executors
├── integrations/   # Telemetry adapters, Alertmanager payloads
├── db/             # SQLAlchemy models, repository, sessions
├── observability/  # Metrics, JSON logging, tracing
└── simulator/      # Disposable e-commerce fault simulator
alembic/            # Migrations
evaluation/         # Dataset, evaluators, scripted adapter, runner
monitoring/         # Prometheus, Alertmanager, alert rules + tests, Grafana dashboard
runbooks/           # Approved runbooks (incl. a human-only failover runbook)
docs/               # Architecture, security, data model, ADRs, ...
```

## 📚 Documentation

[Architecture](docs/architecture.md) · [Graph workflow](docs/graph-workflow.md) · [Security](docs/security.md) · [Data model](docs/data-model.md) · [Integration contracts](docs/integration-contracts.md) · [Telemetry contracts](docs/telemetry-contracts.md) · [Testing](docs/testing.md) · [Evaluation](docs/evaluation.md) · [Deployment](docs/deployment.md) · [Troubleshooting](docs/troubleshooting.md) · [ADRs](docs/decisions)

## ⚠️ Scope & Known Limitations

OpsPilot is a **disposable-environment MVP**, not a production-ready system. It currently targets one reproducible fault scenario (DB connection-pool exhaustion) with a mock/simulated executor.

- LangGraph checkpoints are in-memory by default (a durable Postgres saver is the planned fix, see ADR 0003).
- No TLS, rate limiting or request-size limits at the API edge; static API keys without rotation or SSO.
- `/metrics` is unauthenticated (internal network only); actions and images are pinned by tag, not SHA.

## 🗺️ Roadmap

- [ ] Durable checkpointing with `langgraph-checkpoint-postgres`
- [ ] OIDC/SSO and hashed, rotatable credentials
- [ ] More fault scenarios and richer hypothesis generation
- [ ] Real executors beyond the simulator (e.g. Kubernetes)
- [ ] Pin GitHub Actions and image digests by SHA

---

<div align="center">
Built by <a href="https://github.com/Rasool-R"><b>Rasool-R</b></a> · ⭐ if you find it useful
</div>
