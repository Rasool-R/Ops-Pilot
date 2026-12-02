# ADR 0001 — MVP baseline architecture

Status: **Accepted** (parts superseded by ADR 0003 and ADR 0004)

## Context
OpsPilot must investigate incidents with evidence, propose safe remediation, require human approval
and prove recovery, with an auditable record.

## Decision
FastAPI + SQLAlchemy/PostgreSQL + LangGraph; five independent state machines; separate
facts/hypotheses/recommendations/unknowns; deterministic policy; human approval; fresh-telemetry
verification; Prometheus/Alertmanager and a disposable simulator for the demo scenario.

## Consequences
Clear safety boundaries and testability; more tables and state to keep consistent (addressed by
constraints and tests, see ADR 0004).
