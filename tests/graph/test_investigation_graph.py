"""Tests for the LangGraph investigation: grounding, no ground-truth leakage, bounds, resume."""

from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.graph.state import CompiledStateGraph

from app.agents.graph import InvestigationGraph
from app.agents.llm import LangChainRCASynthesizer, build_synthesizer
from app.agents.schemas import HypothesisStatus
from app.config import Settings
from app.db.models import InvestigationStatus, ServiceId
from app.integrations.telemetry import MetricName, MockEnvironment, MockTelemetryAdapter
from app.policies.preconditions import parse_precondition
from tests.helpers import (
    HEALTHY,
    ScriptedTelemetryAdapter,
    faulted_metrics,
    initial_state,
)

POOL_HYP = "hyp-db-pool-exhaustion-order-service"


def test_graph_is_a_real_compiled_langgraph_with_named_nodes() -> None:
    """The workflow must be a LangGraph StateGraph, not a hand-rolled loop."""
    graph = InvestigationGraph(adapter=MockTelemetryAdapter())
    assert isinstance(graph._compiled, CompiledStateGraph)
    nodes = set(graph._compiled.get_graph().nodes)
    assert {
        "normalize_incident",
        "collect_initial_evidence",
        "formulate_hypotheses",
        "execute_diagnostics",
        "reassess_evidence",
        "produce_rca_report",
    } <= nodes


def test_diagnoses_pool_exhaustion_from_evidence_with_grounded_citations() -> None:
    """Pool exhaustion is concluded from observed facts; every citation resolves to a fact."""
    final = InvestigationGraph(adapter=MockTelemetryAdapter(fault_injected=True)).invoke(
        initial_state()
    )

    assert final.investigation_status == InvestigationStatus.COMPLETED
    report = final.final_report
    assert report is not None
    assert report.status == "COMPLETED"
    assert "connection-pool saturation" in report.root_cause_summary
    assert report.confidence >= 0.90
    assert len(report.diagnostics_executed) == 4

    fact_ids = {f.fact_id for f in report.observed_facts}
    hyps = {h.hypothesis_id: h for h in report.hypotheses}
    assert hyps[POOL_HYP].status == HypothesisStatus.SUPPORTED
    assert set(hyps[POOL_HYP].supporting_fact_ids) <= fact_ids
    # Support is selective: it must not simply list every observed fact.
    assert len(hyps[POOL_HYP].supporting_fact_ids) < len(fact_ids)
    assert hyps["hyp-dependency-degradation-payment-service"].status == HypothesisStatus.REFUTED
    assert hyps["hyp-dependency-degradation-inventory-service"].status == HypothesisStatus.REFUTED

    rec = report.recommendations[0]
    assert rec.action_type == "reset_db_connection_pool"
    assert rec.requires_human_approval is True
    assert all(parse_precondition(p) is not None for p in rec.preconditions)


def test_healthy_telemetry_yields_inconclusive_not_a_canned_root_cause() -> None:
    """With no anomaly the agent must not invent the pool-exhaustion story."""
    final = InvestigationGraph(adapter=MockTelemetryAdapter(fault_injected=False)).invoke(
        initial_state()
    )

    assert final.investigation_status == InvestigationStatus.INCONCLUSIVE
    assert final.hypotheses == []
    assert final.final_report is not None
    assert final.final_report.recommendations == []
    assert any("No anomalous" in u for u in final.unknowns)


def test_dependency_fault_is_diagnosed_without_a_pool_recommendation() -> None:
    """A degraded downstream dependency is found by evidence and gets no automated action."""
    metrics = dict(HEALTHY)
    metrics[(ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE)] = 0.31
    metrics[(ServiceId.PAYMENT_SERVICE, MetricName.HTTP_5XX_RATE)] = 0.55
    adapter = ScriptedTelemetryAdapter(
        metrics,
        logs={ServiceId.ORDER_SERVICE: [("ERROR", "upstream payment-service returned 503")]},
    )
    final = InvestigationGraph(adapter=adapter).invoke(initial_state())

    hyps = {h.hypothesis_id: h for h in final.hypotheses}
    assert hyps["hyp-dependency-degradation-payment-service"].status == HypothesisStatus.SUPPORTED
    assert hyps[POOL_HYP].status == HypothesisStatus.REFUTED
    assert final.investigation_status == InvestigationStatus.COMPLETED
    assert final.final_report is not None
    assert final.final_report.recommendations == []
    assert "payment-service" in (final.final_report.bounded_next_diagnostic or "")


def test_partial_pool_evidence_is_inconclusive_not_supported() -> None:
    """Hot connections but low pool wait must not be reported as a confirmed root cause."""
    metrics = faulted_metrics()
    metrics[(ServiceId.ORDER_SERVICE, MetricName.PG_POOL_WAIT_TIME_MS)] = 5.0
    final = InvestigationGraph(adapter=ScriptedTelemetryAdapter(metrics)).invoke(initial_state())

    hyps = {h.hypothesis_id: h for h in final.hypotheses}
    assert hyps[POOL_HYP].status == HypothesisStatus.INCONCLUSIVE
    assert final.investigation_status == InvestigationStatus.INCONCLUSIVE


def test_telemetry_failure_is_reported_as_uncertainty_with_bounded_retries() -> None:
    """Outages produce INCONCLUSIVE, unknowns, and never exceed the retry budget."""
    adapter = MockTelemetryAdapter(fault_injected=True, simulate_failure=True)
    state = initial_state()
    final = InvestigationGraph(adapter=adapter).invoke(state)

    assert final.investigation_status == InvestigationStatus.INCONCLUSIVE
    assert final.final_report is not None
    assert final.final_report.recommendations == []
    assert len(final.final_report.unknowns_and_uncertainties) >= 2
    assert "order-service" in (final.final_report.bounded_next_diagnostic or "")
    assert final.retry_count <= final.max_retries


def test_graph_respects_max_steps_bound() -> None:
    """A tiny step budget terminates safely with an INCONCLUSIVE report."""
    final = InvestigationGraph(adapter=MockTelemetryAdapter()).invoke(initial_state(max_steps=1))
    assert final.step_count <= 2
    assert final.final_report is not None
    assert final.final_report.status == "INCONCLUSIVE"


class _FlakyPoolAdapter(ScriptedTelemetryAdapter):
    """Raises on the pool-wait diagnostic while armed (simulates a mid-run crash)."""

    def __init__(self) -> None:
        super().__init__(faulted_metrics())
        self.armed = True

    def query_metrics(self, req: Any) -> Any:
        if self.armed and req.metric_name == MetricName.PG_POOL_WAIT_TIME_MS:
            raise RuntimeError("simulated crash during diagnostics")
        return super().query_metrics(req)


def test_interrupted_run_resumes_from_last_checkpoint_without_redoing_earlier_nodes() -> None:
    """LangGraph checkpointing resumes after the failed node instead of restarting."""
    adapter = _FlakyPoolAdapter()
    graph = InvestigationGraph(adapter=adapter)
    state = initial_state(incident_id="inc-resume-001")
    thread_id = graph.new_thread_id(state.incident_id)

    with pytest.raises(RuntimeError):
        graph.invoke(state, thread_id)
    assert graph.has_resumable_checkpoint(thread_id) is True
    initial_5xx_calls = adapter.metric_calls.count(
        (ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE)
    )
    assert initial_5xx_calls == 1

    adapter.armed = False
    final = graph.resume(thread_id)

    assert final.investigation_status == InvestigationStatus.COMPLETED
    assert adapter.metric_calls.count((ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE)) == 1, (
        "evidence collection must not be repeated on resume"
    )
    assert graph.has_resumable_checkpoint(thread_id) is False


def _model_replying(text: str) -> Any:
    return SimpleNamespace(invoke=lambda _messages, **_kw: SimpleNamespace(content=text))


def _supported_fact_id() -> str:
    final = InvestigationGraph(adapter=MockTelemetryAdapter()).invoke(initial_state())
    hyp = next(h for h in final.hypotheses if h.hypothesis_id == POOL_HYP)
    return hyp.supporting_fact_ids[0]


def test_llm_summary_is_used_only_when_it_cites_supporting_facts() -> None:
    """The LLM may rephrase, but uncited, oversized or failing output is discarded."""
    cited = _supported_fact_id()
    good = f"Pool saturation drove the 5xx errors [{cited}]."
    graph_ok = InvestigationGraph(
        adapter=MockTelemetryAdapter(),
        synthesizer=LangChainRCASynthesizer(_model_replying(good)),
    )
    assert graph_ok.invoke(initial_state()).final_report.root_cause_summary == good  # type: ignore[union-attr]

    deterministic = "connection-pool saturation"
    for bad in ("It was DNS, definitely.", "x" * 900 + cited, ""):
        graph_bad = InvestigationGraph(
            adapter=MockTelemetryAdapter(),
            synthesizer=LangChainRCASynthesizer(_model_replying(bad)),
        )
        summary = graph_bad.invoke(initial_state()).final_report.root_cause_summary  # type: ignore[union-attr]
        assert deterministic in summary

    def boom(_messages: Any, **_kw: Any) -> Any:
        raise TimeoutError("provider down")

    graph_err = InvestigationGraph(
        adapter=MockTelemetryAdapter(),
        synthesizer=LangChainRCASynthesizer(SimpleNamespace(invoke=boom)),
    )
    assert deterministic in graph_err.invoke(initial_state()).final_report.root_cause_summary  # type: ignore[union-attr]


def test_no_live_llm_without_a_real_key() -> None:
    """Placeholders never create a live model."""
    assert build_synthesizer(Settings()) is None
    assert build_synthesizer(Settings(LLM_API_KEY="<REDACTED_KEY>")) is None  # type: ignore[arg-type]
    assert build_synthesizer(Settings(LLM_API_KEY="sk-real-looking")) is not None  # type: ignore[arg-type]


def test_shared_mock_environment_drives_the_graph() -> None:
    """Clearing the shared fault changes what the graph observes (no hidden constants)."""
    env = MockEnvironment(fault_injected=True)
    adapter = MockTelemetryAdapter(environment=env)
    assert (
        InvestigationGraph(adapter=adapter).invoke(initial_state()).investigation_status
        == InvestigationStatus.COMPLETED
    )
    env.clear_fault()
    assert (
        InvestigationGraph(adapter=adapter)
        .invoke(initial_state(incident_id="inc-2"))
        .investigation_status
        == InvestigationStatus.INCONCLUSIVE
    )
