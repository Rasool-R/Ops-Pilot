# Data model

PostgreSQL 16, SQLAlchemy 2 models in `app/db/models.py`, Alembic migrations `0001`→`0004`.
JSON columns are `JSONB` on PostgreSQL (generic `JSON` on SQLite test databases).

| Table | Purpose / key constraints |
|---|---|
| `incidents` | 5 independent status columns (`CHECK`), unique **partial** index: one active incident per service |
| `alerts` | unique `idempotency_key`; `ends_at_utc` NULL while firing |
| `evidence_records` | observed facts; unique per (incident, fact id) |
| `hypotheses` | statuses, confidence, supporting/contradicting fact ids |
| `diagnostic_runs` | executed diagnostic steps |
| `incident_reports` | final RCA payload (one per incident) |
| `remediation_proposals` | `parameters_json` (bound at proposal time), `requested_by`, `risk_level` (`CHECK`), unique idempotency key |
| `approval_decisions` | human decisions with expiry; history only — effective decision enforced by the proposal row lock + state machine |
| `action_executions` | unique `idempotency_key` (`exec-<proposal key>-<dry|live>-<attempt>`), `completed_at_utc` |
| `verification_results` | unique per execution, `samples_evaluated` |
| `audit_events` | append-only (ORM guard + DB triggers), FK `ON DELETE RESTRICT` |

Migration `0004_integrity_hardening` is tested on PostgreSQL: `upgrade head`, `downgrade base`,
`upgrade head`, **zero drift** between models and migrations (`compare_metadata`), append-only
triggers, FK restriction, check and partial-unique constraints. It refuses to run (with an actionable
message) if existing rows would violate the new unique index.

## Idempotency
Alert `idempotency_key`; proposal key; execution key per proposal/mode/attempt; verification per
execution. Races are handled with savepoints + `IntegrityError` fallback (true multi-thread test on
PostgreSQL: 8 concurrent alerts → exactly one incident).

## Retention and deletion policy
| Data | Retention | Notes |
|---|---|---|
| incidents, alerts, evidence, reports, proposals, approvals, executions, verifications, audit | **≥ 13 months** | needed for post-incident review and audit |
| raw logs / raw telemetry | **not stored** | only sanitized, bounded facts are persisted |
| Prometheus TSDB | 24 h (compose) | operational telemetry only |

Deletion is a **manual, privileged procedure** executed by the database owner: export, then delete
child rows in dependency order; deleting `audit_events` requires temporarily disabling the
`trg_audit_events_*` triggers and must itself be recorded in the change log. Automated retention is
not implemented. Backup/restore is documented and drilled in `deployment.md`.
