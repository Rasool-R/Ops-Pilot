# Shared integration contracts

All endpoints are under `/api/v1`. Auth: `Authorization: Bearer <token>` (see security.md).
Request bodies reject unknown fields (`422`).

| Method & path | Role | Success | Notes |
|---|---|---|---|
| `GET /health` | – | 200 | liveness |
| `GET /health/ready` | – | 200 / **503** | DB reachable **and** schema at Alembic head |
| `GET /metrics` (root path) | – | 200 | Prometheus text, internal network |
| `POST /alerts/webhook` | webhook secret | **202** | Alertmanager v4; persists + correlates; investigations run in background |
| `POST /incidents/ingest` | operator | 201 | normalized alert; investigates synchronously (manual/demo path) |
| `GET /incidents`, `/{id}`, `/{id}/lifecycle`, `/{id}/report`, `/{id}/ui` | viewer+ | 200 | UI is escaped HTML |
| `POST /incidents/{id}/investigate` | operator | 200 | idempotent; resumes FAILED runs |
| `POST /approvals/proposals/{id}/decide` | approver | 200 | body: `decision` (APPROVED/REJECTED), `reason` (3–500), `expiry_minutes?`; approver = credential |
| `POST /approvals/proposals/{id}/execute` | operator | 200 | body: `dry_run?` only |

## Webhook response (202)
`{firing_processed, resolved_processed, stale_skipped, incidents_created, incident_ids[], investigations_scheduled}`.
Alertmanager `endsAt=0001-01-01` on firing alerts is treated as "not ended". Resolved
notifications set `ends_at_utc` on matching alerts **even if the incident is already RESOLVED**; they
never resolve an incident by themselves (only verified remediation or a human does).

## Error contract
| Status | Meaning |
|---|---|
| 401 | missing/invalid credentials |
| 403 | wrong role, or `{"detail":{"violation_code":…,"message":…}}` for policy/approval/precondition blocks |
| 404 | unknown incident/proposal |
| 409 | `{"detail":{"conflict_code":…}}`: `DECISION_ALREADY_RECORDED`, `INCIDENT_NOT_ACTIVE`, `EXECUTION_INDETERMINATE`, `EXECUTION_ALREADY_CLAIMED` |
| 422 | validation, unknown field, unknown service id |
| 503 | authentication not configured (fail-closed) |

`violation_code` values: `APPROVAL_REQUIRED`, `APPROVAL_EXPIRED`, `SELF_AUTHORIZATION_FORBIDDEN`,
`LIVE_EXECUTION_DISABLED`, `PRECONDITION_NOT_MET`, `PRECONDITION_UNVERIFIABLE`,
`MAX_EXECUTION_ATTEMPTS`, `INCIDENT_NOT_ACTIVE`, plus policy codes (`UNALLOWLISTED_ACTION_TYPE`,
`TARGET_NOT_PERMITTED_FOR_ACTION`, `INVALID_ACTION_PARAMETERS`, `UNEVALUABLE_PRECONDITION`, …).

## Execute response
`{execution_id, execution_status, dry_run, verification_status, recovered, verification_summary, …}`.
A dry run returns `DRY_RUN_COMPLETED` / `NOT_ATTEMPTED` / `recovered=false` and leaves the incident
unchanged. A live run returns `recovered=true` only when ≥ `VERIFICATION_SAMPLES` fresh, distinct,
healthy samples were observed after the action finished.

## Remediation action contract (persisted on the proposal)
`action_id`(=proposal id), `incident_id`, `action_type` (allowlisted), `parameters` (fixed at proposal
time), `target_service`, `risk_level`, `preconditions` (grammar below), `requested_by`,
`approval_status`, `idempotency_key`.
Precondition grammar: `metric:<metric>@<service><op><number>` (`>= <= > <`) or `approval:active`.

## Alert rule contract
Labels `service_id` (required, one of the known services), `severity`, optional `component`.
Annotations `summary` (≥ 3 chars). All symptoms of one fault carry the same `service_id`.
