# ADR 0002 — Advanced capabilities (LangSmith tracing, evaluation, HTML report)

Status: **Accepted**

## Decision
Trace correlation via metadata/tags (no secrets), a deterministic 8-dimension evaluation suite with
hidden labels, and an escaped HTML incident report with credential-stripped dashboard links.

## Update (ADR 0003/0004)
Tracing is now actually exported to the LangChain/LangSmith environment only with a real key;
evaluation covers 7 scenarios and checks action type, injection leakage and uses the production
verification function. The earlier claim "MVP complete and verified" was withdrawn: status is now
tracked with evidence in `docs/implementation-plan.md`.
