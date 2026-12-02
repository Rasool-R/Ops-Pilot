# LangGraph investigation workflow

Implemented with `langgraph.graph.StateGraph(InvestigationState)` (pydantic state) compiled with a
checkpointer (`MemorySaver` by default, injectable).

```
START → normalize_incident ─┬→ collect_initial_evidence → formulate_hypotheses ─┬→ execute_diagnostics → reassess_evidence ─┬→ produce_rca_report → END
                            └→ produce_rca_report (step budget exhausted)        └→ produce_rca_report (no hypothesis)       └→ execute_diagnostics (bounded loop)
```

## Evidence-driven reasoning (no scenario knowledge)
- **collect_initial_evidence:** 5xx rate + p95 latency for the alerting service and its recent
  (sanitized) logs. Retryable telemetry errors are retried within `max_retries`; failures become
  *unknowns*, never values.
- **formulate_hypotheses:** requires an *observed anomaly* (5xx ≥ 0.05 or p95 ≥ 1000 ms). Candidates:
  DB-pool saturation for the DB-backed service in scope, plus one *dependency degradation*
  hypothesis per downstream dependency from the static topology (`agents/domain.py`).
  Initial confidence is low (0.25–0.55); support lists only facts that are actually relevant.
- **execute_diagnostics:** one bounded metric query per hypothesis test (pool wait, active
  connections, dependency 5xx).
- **reassess_evidence:** pool hypothesis is `SUPPORTED` only if pool wait > 1000 ms **and** postgres
  connections ≥ 95; one signal ⇒ `INCONCLUSIVE`; neither ⇒ `REFUTED`; missing data ⇒ `INCONCLUSIVE`
  plus an unknown. Dependency hypotheses are decided by that dependency's 5xx rate.
- **produce_rca_report:** the highest-confidence supported hypothesis becomes the root cause. A
  remediation is recommended only for pool saturation on an allowlisted target; its preconditions
  are machine-checkable (`metric:pg_stat_activity_active_connections@postgres>=95`,
  `approval:active`). With no supported hypothesis the report is `INCONCLUSIVE` with unknowns and a
  bounded next diagnostic, and **no recommendation**.

## Bounds
`GRAPH_MAX_STEPS` (default 10), `GRAPH_MAX_RETRIES` (default 2), ≤ 10 log lines, ≤ 5 metric points,
bounded payload size. Every loop terminates; the step budget routes straight to the report.

## Checkpointing and resume
Each run uses a unique thread id. If a node raises, the service stores the thread id in an
`investigation.failed` audit event; the next `run_or_resume_investigation` resumes with
`invoke(None, thread)` from the last successful node (tested: earlier nodes are not re-executed).
**Limitation:** the default `MemorySaver` is process-local. After a process restart the run starts
over (idempotent persistence prevents duplicates). Use a durable saver
(`langgraph-checkpoint-postgres`) to survive restarts — see ADR 0003.

## LLM usage (optional)
With a real `LLM_API_KEY`, `ChatOpenAI` (LangChain, honoring `LLM_API_BASE_URL`, temperature,
timeout, retries, token cap) **rephrases** the root-cause summary of an already-`SUPPORTED`
hypothesis. Output is rejected (deterministic statement used) if empty, > 600 chars, uncited, or the
provider fails. The LLM cannot change statuses, confidence, recommendations or approvals.
Without a key the system is fully functional and deterministic.

## Tracing
`configure_langsmith()` exports the LangSmith environment only when `LANGCHAIN_TRACING_V2=true` and
a non-placeholder key is set; runs carry incident/service/trace tags and metadata, never secrets.
