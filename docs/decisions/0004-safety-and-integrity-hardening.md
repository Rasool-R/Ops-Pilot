# ADR 0004 — Safety and integrity hardening

Status: **Accepted**

## Decisions
| Topic | Decision | Rationale |
|---|---|---|
| Identity | bearer API keys with roles; approver = credential principal; unknown body fields rejected | prevents spoofed approvals/parameters |
| Webhook | `Authorization: Bearer` from a mounted secret file; fail-closed | Alertmanager 0.27 cannot send custom headers |
| Correlation | one active incident per service (partial unique index) | symptoms of one fault must not fan out; makes races safe |
| Approvals | immutable decisions, row-locked, history table (no unique) | allows re-approval after expiry without flips |
| Parameters | stored on the proposal, never accepted at execution | approval is bound to what runs |
| Dry run | global switch cannot be bypassed; dry run records `NOT_ATTEMPTED` | execution ≠ recovery |
| Execution | claim (`EXECUTING`) committed before the side effect; leftovers block retries | no silent duplicates after a crash |
| Preconditions | strict grammar, evaluated live, fail-closed | a stale proposal cannot act on a healed system |
| Verification | fresh (after completion, **no tolerance**), distinct samples, bounded polling; Prometheus raw samples | stale data can never prove recovery |
| Audit | append-only via ORM guard and DB triggers; FK RESTRICT | tamper resistance |
| Investigation | background jobs with atomic claim and stale-claim reclaim | webhook latency, no duplicate runs |

## Consequences
Stricter and more verbose API behaviour (409/403 codes), additional migration (0004), and a
documented manual retention procedure because the audit table cannot be pruned by the app.
