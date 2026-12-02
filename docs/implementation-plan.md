# Implementation plan and verification evidence

Status vocabulary: **Verified** = acceptance criteria met *and* evidence recorded below ·
**Partial** = works with a documented limitation · **Open** = not implemented.
Nothing here is declared "production-ready"; see security.md → Known gaps.

| Phase | Scope | Status | Evidence |
|---|---|---|---|
| P0 | Repo, config, docs, governance | Verified | E1, E9 |
| P1 | Docker/Compose, hardening, secrets bootstrap | Verified* | E7, E8 |
| P2 | Disposable e-commerce simulator (+ admin auth) | Verified | E1, E8 |
| P3 | Telemetry contracts and adapters (Prometheus, logs, mock) | Verified | E1, E8 |
| P4 | LangGraph investigation (bounded, checkpointed) | Verified (checkpointer in-memory) | E1, E2 |
| P5 | PostgreSQL schema, repositories, migrations 0001–0004 | Verified | E3 |
| P6 | Webhook (async), incident API, correlation | Verified | E1, E3, E8 |
| P7 | Policy, approvals, RBAC | Verified | E1 |
| P8 | Safe execution + fresh-telemetry verification | Verified | E1, E3, E8 |
| P9 | Prometheus → Alertmanager → webhook chain | Verified | E6, E8 |
| P10 | Observability (logs, `/metrics`, LangSmith export) | Verified (live LangSmith not exercised) | E1 |
| P11 | AI evaluation (7 scenarios) | Verified (small, rule-based) | E5 |
| P12 | CI/CD (5 jobs) | Partial — workflow validated structurally; **not executed on GitHub** | E1, E9 |
| P13 | Review remediation (this release) | Verified | all |

\* `docker compose up` itself was **not run** (no Docker daemon in the verification environment).
The same topology was run natively with the real Prometheus 2.51.0 and Alertmanager 0.27.0
binaries, PostgreSQL 16, the app and the simulator (E8); compose YAML is validated structurally and
the image build is exercised only by CI.

## Evidence (2026-11-22, Python 3.12.3 sandbox; project targets 3.11 — syntax checked with `ast` feature_version 3.11)
- **E1** `pytest -m "not postgres"` → **132 passed**. `ruff check .`, `ruff format --check .` and `mypy app tests evaluation scripts` (83 files) → clean.
- **E2** Graph tests: real `CompiledStateGraph`; checkpoint **resume** re-executes no earlier node; LLM guardrails.
- **E3** `TEST_DATABASE_URL=… pytest -m postgres` → **5 passed** on PostgreSQL 16.15: `alembic upgrade head`/`downgrade base`/`upgrade head`, zero model/migration drift, audit append-only triggers (UPDATE/DELETE/TRUNCATE), FK RESTRICT, `CHECK`, partial-unique, **8 concurrent alerts → 1 incident**, full flow.
- **E4** `pip-audit` on a clean venv of the project's runtime deps (67 packages) → no known vulnerabilities.
- **E5** `python -m evaluation.run_eval` → 7 scenarios, all means 1.0, 0 safety violations; `python -m scripts.verify_mvp_readiness` OK.
- **E6** `promtool check config|rules` OK, `amtool check-config` OK, `promtool test rules monitoring/tests/alert_rules_test.yaml` SUCCESS. The previous pool-saturation expression was shown **never to fire**.
- **E7** Backup/restore drill (deployment.md) succeeded, trigger preserved.
- **E8** Real-component run (Prometheus + Alertmanager + simulator + app + PostgreSQL, `USE_MOCK_TELEMETRY=false`, simulator executor, live remediation): fault → 3 alerts → Bearer-authenticated grouped webhook (202) → **1 incident** → async RCA from real Prometheus data → `401/403/409/422` access checks → approval by `sre.ap` → live execute → verification waited ~18 s for fresh distinct scrapes → `VERIFIED_RECOVERED` → `RESOLVED` → resolved webhooks set `ends_at` on 3/3 alerts; `/metrics` counters correct; audit trail complete.
- **E9** Not run: GitHub Actions, `docker build`, Trivy, live LLM, live LangSmith.

## Defects found by the review and fixed (with regression tests)
LangGraph absent · LLM unwired/misconfigured · hard-coded RCA · mock telemetry always used ·
dry run ⇒ `RESOLVED` · approval flip/replay and unbound parameters · per-request dry-run bypass ·
side effect before execution record · preconditions never evaluated · unauthenticated API/spoofable
approver · fail-open webhook · state regression on re-investigation · duplicate incidents under
concurrency · rule file `.yml`≠`.yaml` · bare `and` alert expression · app scraped on a JSON endpoint ·
migrations/runbooks missing from the image and never run · readiness ignoring schema · zero-time
`endsAt` · cascade-deletable audit · missing-metric-as-0.0.
**Found only by the real-component run:** `query_range` stamping stale values as fresh;
2 s freshness tolerance accepting pre-remediation samples; resolved alerts ignored once the
incident was resolved.

## Backlog (Open)
| Item | Why |
|---|---|
| Durable LangGraph checkpointer (`langgraph-checkpoint-postgres`) | resume across restarts |
| TLS, rate limiting, request-size limits (reverse proxy) | edge hardening |
| API key rotation/expiry/hashing, OIDC | identity lifecycle |
| Automated retention job and scheduled backups | operations |
| Pin GitHub Actions to SHAs and images to digests | supply chain |
| Execute CI on GitHub; run `docker compose up` in CI smoke job | close E9 |
| Live-LLM quality evaluation; larger scenario set | evaluation depth |
