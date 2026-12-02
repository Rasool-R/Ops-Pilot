# OpsPilot — Architecture

## 1. Components and trust boundaries
```
Prometheus ──alerts──> Alertmanager ──POST /alerts/webhook (Bearer)──> FastAPI (opspilot-app)
     ^                                                                    │ persist + correlate (sync, fast)
     │ scrape                                                             │ BackgroundTask
ecomm-simulator <── HTTP admin (Bearer) ── remediation executor <──────── LangGraph investigation
     │  /metrics, /telemetry/logs                                         │ bounded tools (metrics, logs, runbooks)
     └──────────────> Prometheus adapter / log adapter ──────────────────>│
                                                                          v
                                                                    PostgreSQL (JSONB, constraints, audit)
Humans (viewer / operator / approver) ──Bearer──> REST API + HTML report
```
- **Untrusted inputs:** alert payloads, log lines, runbook text, LLM output. Logs are sanitized
  (credential redaction + injection neutralization) before they become facts; LLM output is discarded
  unless it cites supporting fact ids.
- **Trusted decisions:** deterministic policy, live preconditions, authenticated human approval.

## 2. Layering
`api` (HTTP, auth) → `services` (use cases, transactions) → `agents` (LangGraph) / `tools` / `policies`
→ `integrations` (telemetry, Alertmanager) → `db` (models, repository, session).
The persistence layer only sees the *shape* of the final investigation state (`TYPE_CHECKING` import).

## 3. State machines (all persisted, all `CHECK`-constrained)
| Machine | Values |
|---|---|
| incident | OPEN → INVESTIGATING → MITIGATING → RESOLVED → CLOSED |
| investigation | PENDING, RUNNING, COMPLETED, INCONCLUSIVE, FAILED |
| approval | NOT_REQUIRED, PENDING_APPROVAL, APPROVED, REJECTED, EXPIRED |
| remediation execution | NOT_STARTED, EXECUTING, DRY_RUN_COMPLETED, SUCCEEDED, FAILED, ROLLED_BACK |
| recovery verification | PENDING, NOT_ATTEMPTED, VERIFYING, VERIFIED_RECOVERED, VERIFICATION_FAILED, ESCALATED |

Only `VERIFIED_RECOVERED` from a **live, successful** execution moves an incident to `RESOLVED`.
Re-running an investigation never regresses incident or approval state.

## 4. Correlation rule
At most **one active incident per service** (partial unique index). Alerts for the same service
(any fingerprint) attach to it; concurrent requests that race to create it lose gracefully.
Alert rules attribute all symptoms of one fault to the user-facing service (`order-service`) and
record the saturated resource in a `component` label. Alertmanager groups by `service_id`.

## 5. Asynchrony
The webhook persists and correlates, returns `202`, and runs investigations as background jobs
(own DB session). An atomic `UPDATE … WHERE status != RUNNING` claim prevents duplicate runs; a stale
`RUNNING` claim (> 10 min) can be reclaimed. A failed run records its LangGraph checkpoint thread id
in the audit log and is resumed from the last good node on the next attempt.

## 6. Remediation execution sequence
1. `decide` (approver): row-locked, only from `PENDING_APPROVAL`/`EXPIRED`; identity = credential.
2. `execute` (operator): global dry-run switch → latest-attempt check → incident active →
   authorization preflight (policy, approval, expiry, human approver) → **live preconditions**
   against fresh telemetry → **commit `EXECUTING` row** → executor → record outcome →
   verification (live success only) → incident transition.
3. Retries: success/dry-run are idempotent; `EXECUTING` leftovers block with `409`
   (`EXECUTION_INDETERMINATE`); failures retry up to 3 attempts; approval expiry requires re-approval.
