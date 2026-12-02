"""Stateful LangGraph investigation workflow with bounded loops and checkpointing."""

import uuid
from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.llm import RCASynthesizer
from app.agents.nodes import (
    collect_initial_evidence_node,
    formulate_hypotheses_node,
    normalize_incident_node,
    plan_and_execute_diagnostics_node,
    produce_rca_report_node,
    reassess_evidence_node,
)
from app.agents.routing import route_after_hypotheses, route_after_reassessment
from app.agents.state import InvestigationState
from app.integrations.telemetry import TelemetryAdapter

NODE_NORMALIZE = "normalize_incident"
NODE_COLLECT = "collect_initial_evidence"
NODE_HYPOTHESES = "formulate_hypotheses"
NODE_DIAGNOSTICS = "execute_diagnostics"
NODE_REASSESS = "reassess_evidence"
NODE_REPORT = "produce_rca_report"

_STATE_FIELDS = tuple(InvestigationState.model_fields)

_SHARED_CHECKPOINTER: BaseCheckpointSaver[Any] = MemorySaver()


def get_shared_checkpointer() -> BaseCheckpointSaver[Any]:
    """Return the process-wide checkpointer used when none is injected."""
    return _SHARED_CHECKPOINTER


def _as_update(state: InvestigationState) -> dict[str, Any]:
    """Convert a mutated state object into a LangGraph channel update."""
    return {name: getattr(state, name) for name in _STATE_FIELDS}


def _route_after_normalize(state: InvestigationState) -> str:
    return NODE_REPORT if state.step_count >= state.max_steps else NODE_COLLECT


class InvestigationGraph:
    """Compiled LangGraph workflow executing bounded RCA investigations."""

    def __init__(
        self,
        adapter: TelemetryAdapter,
        synthesizer: RCASynthesizer | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
    ) -> None:
        self._adapter = adapter
        self._synthesizer = synthesizer
        self._checkpointer = checkpointer or get_shared_checkpointer()
        self._compiled = self._build()

    def _build(self) -> Any:
        adapter = self._adapter
        synthesizer = self._synthesizer

        def normalize(state: InvestigationState) -> dict[str, Any]:
            return _as_update(normalize_incident_node(state))

        def collect(state: InvestigationState) -> dict[str, Any]:
            return _as_update(collect_initial_evidence_node(state, adapter))

        def hypotheses(state: InvestigationState) -> dict[str, Any]:
            return _as_update(formulate_hypotheses_node(state))

        def diagnostics(state: InvestigationState) -> dict[str, Any]:
            return _as_update(plan_and_execute_diagnostics_node(state, adapter))

        def reassess(state: InvestigationState) -> dict[str, Any]:
            return _as_update(reassess_evidence_node(state))

        def report(state: InvestigationState) -> dict[str, Any]:
            return _as_update(partial(produce_rca_report_node, synthesizer=synthesizer)(state))

        graph: StateGraph[InvestigationState] = StateGraph(InvestigationState)
        graph.add_node(NODE_NORMALIZE, normalize)
        graph.add_node(NODE_COLLECT, collect)
        graph.add_node(NODE_HYPOTHESES, hypotheses)
        graph.add_node(NODE_DIAGNOSTICS, diagnostics)
        graph.add_node(NODE_REASSESS, reassess)
        graph.add_node(NODE_REPORT, report)

        graph.add_edge(START, NODE_NORMALIZE)
        graph.add_conditional_edges(
            NODE_NORMALIZE, _route_after_normalize, [NODE_COLLECT, NODE_REPORT]
        )
        graph.add_edge(NODE_COLLECT, NODE_HYPOTHESES)
        graph.add_conditional_edges(
            NODE_HYPOTHESES, route_after_hypotheses, [NODE_DIAGNOSTICS, NODE_REPORT]
        )
        graph.add_edge(NODE_DIAGNOSTICS, NODE_REASSESS)
        graph.add_conditional_edges(
            NODE_REASSESS, route_after_reassessment, [NODE_DIAGNOSTICS, NODE_REPORT]
        )
        graph.add_edge(NODE_REPORT, END)
        return graph.compile(checkpointer=self._checkpointer)

    @staticmethod
    def new_thread_id(incident_id: str) -> str:
        """Return a unique checkpoint thread id for one investigation run."""
        return f"inv-{incident_id}-{uuid.uuid4().hex[:12]}"

    def invoke(
        self,
        initial_state: InvestigationState,
        thread_id: str | None = None,
        run_config: dict[str, Any] | None = None,
    ) -> InvestigationState:
        """Run the investigation from the start to the final RCA report."""
        config = self._config(
            thread_id or self.new_thread_id(initial_state.incident_id), run_config
        )
        result = self._compiled.invoke(initial_state, config)
        return InvestigationState.model_validate(result)

    def resume(
        self, thread_id: str, run_config: dict[str, Any] | None = None
    ) -> InvestigationState:
        """Continue an interrupted run from its last successful checkpoint."""
        config = self._config(thread_id, run_config)
        result = self._compiled.invoke(None, config)
        return InvestigationState.model_validate(result)

    def has_resumable_checkpoint(self, thread_id: str) -> bool:
        """Return True when the thread has unfinished nodes to run."""
        snapshot = self._compiled.get_state(self._config(thread_id, None))
        return bool(snapshot.next)

    @staticmethod
    def _config(thread_id: str, run_config: dict[str, Any] | None) -> dict[str, Any]:
        config: dict[str, Any] = dict(run_config or {})
        configurable = dict(config.get("configurable", {}))
        configurable["thread_id"] = thread_id
        config["configurable"] = configurable
        return config
