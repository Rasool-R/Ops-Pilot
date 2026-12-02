# Security model

## 1. Authentication and authorization (fail-closed)
`API_KEYS="principal:role:token,..."`, bearer tokens compared in constant time against every entry.
| Role | May |
|---|---|
| viewer | read incidents, lifecycle, report, HTML UI |
| operator | viewer + ingest, investigate, **execute** approved remediation |
| approver | viewer + approve/reject proposals |
- No credentials configured → `503` (never open). Unknown/missing token → `401`. Wrong role → `403`.
- **Approver identity is the credential's principal**, not a request field. Request bodies reject
  unknown fields (`422`), so a spoofed `approver_id` or execution-time `parameters` cannot be sent.
- Approver identities whose name — or leading token (`agent-1`, `system.admin`, `llm_worker`) — is an
  automation name (`agent`, `llm`, `system`, `auto`, `ai`, `bot`, `opspilot`, …) are rejected at
  configuration parse time and again at decision time. This is a naming guard, not a substitute
  for issuing approver credentials only to humans.
- Operators cannot approve; approvers cannot execute (separation of duties).
- **Webhook:** `Authorization: Bearer <WEBHOOK_SHARED_SECRET>` (also the legacy
  `X-OpsPilot-Webhook-Secret`). Unconfigured/placeholder secret → `503`. API tokens are *not* accepted.
  Alertmanager supplies the token from a mounted secret file (`credentials_file`).
- **Simulator admin endpoints** require `SIMULATOR_ADMIN_TOKEN` (fail-closed).
- `APP_ENV=production` refuses to start without `API_KEYS` and a real webhook secret, or with mock
  telemetry / mock executor; OpenAPI docs are disabled.

## 2. Remediation safety controls
1. Allowlisted actions/targets/parameter schemas (`policies/remediation_policy.py`).
2. LLM/agent identities cannot approve (`SELF_AUTHORIZATION_FORBIDDEN`).
3. Approval is bound to the parameters stored on the proposal; decisions are immutable and
   row-locked; approvals expire (default 30 min) and re-approval is required after expiry.
4. `REMEDIATION_DRY_RUN_ONLY=true` cannot be bypassed per request (`LIVE_EXECUTION_DISABLED`).
5. Preconditions use a strict grammar and are evaluated against **fresh telemetry** immediately
   before execution; unparseable or unverifiable preconditions block (fail-closed).
6. The execution record is committed before the side effect; crash leftovers block retries.
7. Recovery requires ≥ N fresh, distinct, healthy samples taken after the action finished; missing
   or stale data escalates and is never read as healthy.
8. Everything is written to an append-only audit trail.

## 3. Untrusted content
Logs are truncated, credential-redacted and injection-neutralized before becoming facts; only
sanitized facts reach the optional LLM, labelled as data; LLM output must cite supporting facts and
cannot influence policy. HTML reports escape all dynamic values (tested against `<script>` titles).
Dashboard links strip credentials embedded in base URLs.

## 4. Secrets and logging
No secrets in the repository: `.env.example` holds `<CHANGE_ME_*>` placeholders; compose requires
secrets (`${VAR:?…}`) and has no default passwords; `scripts/init_local_secrets.py` generates random
values; `.env` and `.secrets/` are git/docker-ignored. Settings use `SecretStr`. The JSON log
formatter redacts credentials and is installed at startup.

## 5. Database integrity
`audit_events` is append-only (ORM guard **and** PostgreSQL triggers for UPDATE/DELETE/TRUNCATE) and
its foreign key is `ON DELETE RESTRICT`. State columns have `CHECK` constraints; one active incident
per service is a unique partial index. Verified on PostgreSQL 16.

## 6. Containers and network
Non-root user, `cap_drop: ALL`, `no-new-privileges`, read-only root FS (+`/tmp` tmpfs) for app,
migrate and simulator, pids and resource limits, pinned third-party image tags, all published ports
on `127.0.0.1`, internal bridge network, no Prometheus lifecycle endpoint.

## 7. Known gaps (not implemented — do not call this production-ready)
- No TLS termination, rate limiting or request-size limits at the API edge (use a reverse proxy).
- Static API keys: no rotation workflow, expiry, hashing at rest, SSO/OIDC or per-user audit beyond
  the principal name.
- `/metrics` is unauthenticated (internal network only).
- LangGraph checkpoints are in memory by default (see graph-workflow.md).
- Image digests and GitHub Actions are pinned by tag, not by SHA/digest.
- `postgres` runs without `cap_drop` (the official image needs several capabilities at start-up).
- Retention is a documented manual procedure (data-model.md), not an automated job.
