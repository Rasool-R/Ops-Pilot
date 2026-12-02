# ADR 0003 — Real LangGraph, evidence-driven reasoning, LLM as a wording aid

Status: **Accepted**

## Context
The review found that the "graph" was a plain loop, `langgraph`/`langchain` were not dependencies,
the LLM was never called (and misconfigured), and nodes hard-coded the injected fault, so the
evaluation score of 1.0 only proved the agent knew the answer.

## Decision
1. Use `langgraph.StateGraph` with conditional edges, a checkpointer and per-run thread ids.
2. Derive hypotheses from observed anomalies and the static topology; decide them with targeted
   diagnostics; report `INCONCLUSIVE` without a recommendation when evidence is insufficient.
3. Optional LangChain `ChatOpenAI` only rephrases the summary of a `SUPPORTED` hypothesis; output is
   discarded unless it cites supporting facts; deterministic text is the fallback.
4. Retries are real and bounded (`GRAPH_MAX_RETRIES`).

## Alternatives rejected
Free-form LLM hypothesis generation (non-deterministic, harder to bound/evaluate); keeping the loop
(contradicts the architecture and loses checkpointing).

## Consequences
Resume after node failure works (tested). **Limitation:** `MemorySaver` is process-local; adopt
`langgraph-checkpoint-postgres` to survive restarts (backlog P4-T2). Reasoning quality is limited
to the encoded topology/rules.
