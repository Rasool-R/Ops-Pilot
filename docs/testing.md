# Testing strategy and quality gates

## Commands
```bash
ruff check . && ruff format --check .
mypy app tests evaluation scripts
pytest -m "not postgres"                        # 132 tests, SQLite + in-process simulator
TEST_DATABASE_URL=postgresql+psycopg://user:pw@localhost:5432/db pytest -m postgres   # 5 tests, real PostgreSQL
python -m evaluation.run_eval && python -m scripts.verify_mvp_readiness
promtool test rules monitoring/tests/alert_rules_test.yaml
```
`TEST_DATABASE_URL` must point at a **disposable** database: the `public` schema is dropped.

## Suites
| Path | What it proves |
|---|---|
| `tests/unit` | policy, preconditions, verification freshness, telemetry adapters (HTTP mocked), executors, simulator, config/health, CI & infra files |
| `tests/graph` | real LangGraph, grounded citations, no scenario leakage, bounds, checkpoint resume, LLM guardrails |
| `tests/database` | repository idempotency/correlation/race handling, constraints (SQLite); migrations, drift, triggers, concurrency (PostgreSQL) |
| `tests/integration` | webhook (auth, async, correlation, resolved), persistence, lifecycle, approvals API |
| `tests/security` | authn/authz, webhook auth, production config guards, XSS, injection, idempotent bursts |
| `tests/scenarios` | end-to-end incident against the in-process simulator |
| `monitoring/tests` | promtool unit tests for alert rules (incl. the regression for the never-firing alert) |

Regression tests exist for every defect found in the review: dry run never resolving, approval
flip/replay, per-request dry-run bypass, execution-before-record, stale-data recovery claims,
state regression on re-investigation, missing-metric-as-zero, duplicate incidents, resolved
alerts after incident resolution.

## CI (`.github/workflows/ci.yml`)
`quality` (ruff, format, mypy, compose config, tests, evaluation + readiness gate) ·
`monitoring` (promtool config/rules/unit tests, amtool) · `postgres` (service container,
`pytest -m postgres`, `alembic upgrade head`, readiness = schema at head) ·
`security` (pip-audit of runtime deps in a clean venv) · `container` (build, packaged-asset smoke
test, non-root check, `alembic heads`, Trivy HIGH/CRITICAL).
