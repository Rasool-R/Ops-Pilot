# Changelog

## 0.2.0 — Review remediation (2026-11-22)

Every finding of the review of the 0.1 code base was fixed; each has a regression test. See
`docs/implementation-plan.md` for evidence and the remaining backlog.

### Breaking changes
- All endpoints except `/health*` and `/metrics` require `Authorization: Bearer` (`API_KEYS`).
- `approver_id` removed from the decide request (identity = credential); `parameters` removed from
  the execute request; unknown request fields return 422.
- Webhook returns **202** and investigates in the background; auth is `Authorization: Bearer`.
- One active incident per service (alerts for the same service correlate).
- `REMEDIATION_DRY_RUN_ONLY=true` can no longer be overridden per request.
- Compose requires secrets (`python scripts/init_local_secrets.py`); migrations run in a `migrate` service.
- Migration `0004_integrity_hardening` (JSONB, constraints, audit triggers, new columns).

### Fixed — AI / agent
LangGraph is now a real dependency and the workflow a `StateGraph` with checkpointing/resume ·
hypotheses derived from evidence (no hard-coded scenario, selective supporting facts, dynamic service) ·
`INCONCLUSIVE` without recommendation when evidence is missing/partial · real bounded retries ·
LangChain `ChatOpenAI` wired (key/base-URL/temperature honored) behind citation guardrails ·
LangSmith env actually exported, placeholders ignored.

### Fixed — remediation safety
Dry run never resolves an incident · approvals immutable/row-locked and bound to proposal
parameters · execution claim committed before the side effect · preconditions parsed and
evaluated live · live telemetry (not hard-coded healthy mocks) used for verification with
fresh/distinct/no-tolerance samples · re-investigation no longer regresses approval/lifecycle ·
bounded execution retries · approver naming guard.

### Fixed — telemetry & monitoring
Prometheus adapter (raw samples with real timestamps) · missing metric is `NO_DATA`, never `0.0` ·
`USE_MOCK_TELEMETRY`/`REMEDIATION_EXECUTOR` actually select backends · alert rule file path ·
`and on()` in the pool-saturation rule (+ promtool tests) · symptom correlation labels ·
app `/metrics` endpoint · zero-time `endsAt` · resolved alerts matched after incident resolution.

### Fixed — platform
Authn/authz, fail-closed webhook, authenticated simulator admin · race-safe ingestion ·
append-only audit with DB triggers · CHECK constraints · readiness verifies schema at Alembic head ·
image contains migrations/runbooks · hardened compose · CI expanded to 5 jobs · evaluation expanded
(7 scenarios, action/injection checks, production verification function) · CODEOWNERS, issue
templates, honest docs.

### Housekeeping
Line endings normalized to LF (`.gitattributes`); `app/simulator/__init__.py` no longer a copy of
`service.py`; ruff-formatted code base.
