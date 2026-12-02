# Task board

One owner per task. Columns: **Owner** (accountable) · **Collab.** · **Labels** · **Depends** ·
**Acceptance criteria** · **Tests** · **Docs** · **DoD** (all tasks: code review by code owner, tests in CI,
docs/ADR updated, evidence recorded in `implementation-plan.md`) · **Status**.

| ID | Title | Owner | Collab. | Labels | Depends | Acceptance criteria | Tests | Docs | Status |
|---|---|---|---|---|---|---|---|---|---|
| P0-T1 | Repo, config, governance | Rasool | Mohammad | foundation | – | typed settings, CODEOWNERS, PR/issue templates | unit config, CI files | README, collaboration | Verified |
| P1-T1 | Compose stack + hardening + secrets bootstrap | Mohammad | Rasool | infra, security | P0-T1 | required secrets, cap_drop, read-only, localhost ports, migrate step | `test_infrastructure_config` | deployment | Verified* |
| P2-T1 | Simulator with fault scenario + admin auth | Mohammad | Rasool | simulator | P1-T1 | metrics/logs, trigger/reset/execute, 401/503 | `test_simulator` | telemetry-contracts | Verified |
| P3-T1 | Telemetry adapters + error semantics | Rasool | Mohammad | telemetry | P2-T1 | no-data ≠ 0, bounded, real scrape timestamps | `test_telemetry_adapters` | telemetry-contracts | Verified |
| P4-T1 | LangGraph workflow, evidence-driven hypotheses | Rasool | – | ai | P3-T1 | bounded loops, grounded citations, resume | `tests/graph` | graph-workflow, ADR 0003 | Verified |
| P4-T2 | Durable checkpointer | Rasool | Mohammad | ai, db | P5-T1 | survives restart | – | ADR 0003 | **Open** |
| P5-T1 | Schema + migrations 0001–0004 | Rasool | – | db | P0-T1 | constraints, JSONB, audit immutability, zero drift | `test_postgres_integration` | data-model | Verified |
| P6-T1 | Webhook, correlation, incident API | Rasool | Mohammad | backend | P5-T1 | async, one incident/service, resolved handling | `tests/integration`, `tests/database` | integration-contracts | Verified |
| P7-T1 | Policy, approvals, RBAC | Rasool | – | security | P6-T1 | credential identity, immutable decisions, expiry | `tests/security`, remediation unit | security | Verified |
| P8-T1 | Execution + verification | Rasool | – | safety | P7-T1 | claim-before-effect, preconditions, fresh samples | remediation + verification unit | architecture | Verified |
| P9-T1 | Prometheus/Alertmanager chain | Mohammad | Rasool | monitoring | P2-T1 | rules fire, authenticated webhook | `monitoring/tests`, `test_monitoring_config` | deployment | Verified |
| P10-T1 | Logging, metrics, tracing export | Rasool | Mohammad | observability | P6-T1 | redaction, `/metrics`, LangSmith env | unit | security | Verified |
| P11-T1 | Evaluation suite | Rasool | – | ai, quality | P4-T1 | 7 scenarios, action + injection checks | `test_evaluation_and_tracing` | evaluation | Verified |
| P12-T1 | CI/CD pipeline | Mohammad | Rasool | ci | all | 5 jobs, gates documented | `test_ci_workflow` | testing | Partial |
| P12-T2 | Execute CI + compose smoke on GitHub | Mohammad | – | ci | P12-T1 | green run link | – | implementation-plan | **Open** |
| P13-T1 | Edge hardening (TLS, rate limit) | Mohammad | Rasool | security | P1-T1 | documented reverse proxy config | – | security | **Open** |
| P13-T2 | Key rotation / OIDC | Rasool | – | security | P7-T1 | rotation procedure or OIDC | – | security | **Open** |
| P13-T3 | Retention job + scheduled backups | Mohammad | Rasool | ops, db | P5-T1 | scheduled, tested restore | – | data-model, deployment | **Open** |
