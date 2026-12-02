"""Investigation graph nodes implementing evidence collection, hypotheses, and RCA.

Hypotheses are derived from observed evidence and the static service topology; nothing in this
module knows which fault (if any) is currently injected into the monitored system.
"""

from datetime import UTC, datetime, timedelta

from app.agents.domain import (
    DEPENDENCIES,
    ERROR_RATE_ELEVATED,
    LATENCY_P95_ELEVATED_MS,
    PG_CONNECTIONS_SATURATED,
    POOL_LOG_KEYWORDS,
    POOL_WAIT_SATURATED_MS,
    db_client_service,
)
from app.agents.llm import RCASynthesizer
from app.agents.schemas import (
    DiagnosticStep,
    Hypothesis,
    HypothesisStatus,
    ObservedFact,
    RCAReport,
    RemediationRecommendation,
    RiskLevel,
)
from app.agents.state import InvestigationState
from app.db.models import InvestigationStatus, ServiceId
from app.integrations.telemetry import MetricName, TelemetryAdapter, TelemetryQueryResponse
from app.policies.preconditions import APPROVAL_ACTIVE, metric_precondition
from app.policies.remediation_policy import ACTION_CATALOG, AllowedActionType
from app.tools.logs import query_service_logs
from app.tools.metrics import query_service_metrics
from app.tools.runbooks import retrieve_runbooks

POOL_HYP_PREFIX = "hyp-db-pool-exhaustion-"
DEP_HYP_PREFIX = "hyp-dependency-degradation-"
LOOKBACK = timedelta(minutes=15)


def _metric_fact_id(service: ServiceId, metric: MetricName, diag: bool = False) -> str:
    return f"fact-{'diag' if diag else 'metric'}-{service.value}-{metric.value}"


def _query_metric_with_retry(
    state: InvestigationState,
    adapter: TelemetryAdapter,
    service: ServiceId,
    metric: MetricName,
    limit: int,
) -> TelemetryQueryResponse:
    """Query a metric, retrying retryable failures within the bounded per-run retry budget."""
    while True:
        end = datetime.now(UTC)
        resp = query_service_metrics(
            service_id=service,
            metric_name=metric,
            start_time_utc=end - LOOKBACK,
            end_time_utc=end,
            limit=limit,
            adapter=adapter,
        )
        if resp.error is None or not resp.error.retryable:
            return resp
        if state.retry_count >= state.max_retries:
            return resp
        state.retry_count += 1


def _record_metric_fact(
    state: InvestigationState,
    resp: TelemetryQueryResponse,
    service: ServiceId,
    metric: MetricName,
    diag: bool,
) -> ObservedFact | None:
    if not resp.series:
        return None
    latest = resp.series[-1]
    fact = ObservedFact(
        fact_id=_metric_fact_id(service, metric, diag),
        source=resp.source,
        service_id=service,
        signal_type="metric",
        signal_name=metric.value,
        summary=f"{metric.value} on {service.value} is {latest.value} {resp.unit}",
        numeric_value=latest.value,
        unit=resp.unit,
        observed_at_utc=latest.timestamp_utc,
    )
    state.observed_facts = [f for f in state.observed_facts if f.fact_id != fact.fact_id]
    state.observed_facts.append(fact)
    return fact


def normalize_incident_node(state: InvestigationState) -> InvestigationState:
    """Initialize investigation state and verify starting bounds."""
    state.investigation_status = InvestigationStatus.RUNNING
    state.step_count += 1
    return state


def collect_initial_evidence_node(
    state: InvestigationState,
    adapter: TelemetryAdapter,
) -> InvestigationState:
    """Collect initial 5xx, latency, and log evidence for the alerting service."""
    state.step_count += 1

    for metric in (MetricName.HTTP_5XX_RATE, MetricName.HTTP_LATENCY_P95):
        resp = _query_metric_with_retry(state, adapter, state.primary_service, metric, limit=5)
        if resp.error is not None:
            state.unknowns.append(
                f"Metric {metric.value} on {state.primary_service.value} failed: "
                f"{resp.error.error_code} ({resp.error.message})"
            )
            continue
        _record_metric_fact(state, resp, state.primary_service, metric, diag=False)

    log_resp = query_service_logs(service_id=state.primary_service, limit=10, adapter=adapter)
    while (
        log_resp.error is not None
        and log_resp.error.retryable
        and state.retry_count < state.max_retries
    ):
        state.retry_count += 1
        log_resp = query_service_logs(service_id=state.primary_service, limit=10, adapter=adapter)

    if log_resp.error is not None:
        state.unknowns.append(
            f"Logs on {state.primary_service.value} unavailable: {log_resp.error.error_code}"
        )
    else:
        for idx, entry in enumerate(log_resp.logs):
            state.observed_facts.append(
                ObservedFact(
                    fact_id=f"fact-log-{state.primary_service.value}-{idx + 1}",
                    source=log_resp.source,
                    service_id=state.primary_service,
                    signal_type="log",
                    signal_name=f"log.{entry.level.lower()}",
                    summary=entry.message,
                    observed_at_utc=entry.timestamp_utc,
                )
            )

    return state


def _symptom_facts(state: InvestigationState) -> list[ObservedFact]:
    """Return primary-service facts that actually show an anomaly."""
    symptoms: list[ObservedFact] = []
    for fact in state.observed_facts:
        if fact.service_id != state.primary_service:
            continue
        if fact.signal_type == "metric" and fact.numeric_value is not None:
            if (
                fact.signal_name == MetricName.HTTP_5XX_RATE.value
                and fact.numeric_value >= ERROR_RATE_ELEVATED
            ) or (
                fact.signal_name == MetricName.HTTP_LATENCY_P95.value
                and fact.numeric_value >= LATENCY_P95_ELEVATED_MS
            ):
                symptoms.append(fact)
    return symptoms


def _pool_log_facts(state: InvestigationState) -> list[ObservedFact]:
    return [
        f
        for f in state.observed_facts
        if f.signal_type == "log"
        and f.signal_name in ("log.error", "log.warning")
        and any(keyword in f.summary.lower() for keyword in POOL_LOG_KEYWORDS)
    ]


def formulate_hypotheses_node(state: InvestigationState) -> InvestigationState:
    """Generate candidate hypotheses grounded in observed facts and the service topology."""
    state.step_count += 1

    metric_facts = [f for f in state.observed_facts if f.signal_type == "metric"]
    if not metric_facts:
        state.needs_deeper_diagnostics = False
        state.bounded_next_diagnostic = (
            f"Verify telemetry pipeline reachability for {state.primary_service.value} "
            "and re-query HTTP 5xx rate over a 5-minute window."
        )
        return state

    symptoms = _symptom_facts(state)
    if not symptoms:
        state.needs_deeper_diagnostics = False
        state.unknowns.append(
            f"No anomalous 5xx rate or latency observed on {state.primary_service.value} "
            "in the lookback window; no hypothesis is warranted yet."
        )
        state.bounded_next_diagnostic = (
            f"Re-query {state.primary_service.value} 5xx rate and p95 latency after the next "
            "alert evaluation interval to confirm whether the condition persists."
        )
        return state

    client = db_client_service(state.primary_service)
    pool_logs = _pool_log_facts(state)
    pool_support = [f.fact_id for f in symptoms + pool_logs]
    state.hypotheses.append(
        Hypothesis(
            hypothesis_id=f"{POOL_HYP_PREFIX}{client.value}",
            statement=(
                f"Elevated HTTP 5xx and latency on {state.primary_service.value} are caused by "
                f"PostgreSQL connection-pool saturation affecting {client.value} (high pool "
                "acquisition wait times)."
            ),
            target_service=ServiceId.POSTGRES,
            confidence=0.55 if pool_logs else 0.35,
            status=HypothesisStatus.PROPOSED,
            supporting_fact_ids=pool_support if pool_logs else [],
        )
    )
    state.diagnostics_queue.extend(
        [
            DiagnosticStep(
                step_id=f"diag-pool-wait-{client.value}",
                tool_name="query_service_metrics",
                target_service=client,
                metric_name=MetricName.PG_POOL_WAIT_TIME_MS.value,
                rationale=f"Check pg_pool_wait_time_ms on {client.value} to test pool saturation.",
            ),
            DiagnosticStep(
                step_id="diag-pg-active-connections",
                tool_name="query_service_metrics",
                target_service=ServiceId.POSTGRES,
                metric_name=MetricName.PG_ACTIVE_CONNECTIONS.value,
                rationale="Check active connections on postgres against capacity.",
            ),
        ]
    )

    for dep in DEPENDENCIES.get(state.primary_service, ()):
        state.hypotheses.append(
            Hypothesis(
                hypothesis_id=f"{DEP_HYP_PREFIX}{dep.value}",
                statement=(
                    f"Failures on {state.primary_service.value} are caused by degraded "
                    f"downstream dependency {dep.value} returning HTTP 5xx errors."
                ),
                target_service=dep,
                confidence=0.25,
                status=HypothesisStatus.PROPOSED,
                supporting_fact_ids=[],
            )
        )
        state.diagnostics_queue.append(
            DiagnosticStep(
                step_id=f"diag-5xx-{dep.value}",
                tool_name="query_service_metrics",
                target_service=dep,
                metric_name=MetricName.HTTP_5XX_RATE.value,
                rationale=f"Check whether {dep.value} exhibits elevated 5xx error rates.",
            )
        )

    state.needs_deeper_diagnostics = True
    return state


def plan_and_execute_diagnostics_node(
    state: InvestigationState,
    adapter: TelemetryAdapter,
) -> InvestigationState:
    """Execute planned bounded diagnostic steps to validate or refute hypotheses."""
    state.step_count += 1

    while state.diagnostics_queue:
        step = state.diagnostics_queue.pop(0)
        step.executed = True
        metric = MetricName(step.metric_name or MetricName.HTTP_5XX_RATE.value)

        resp = _query_metric_with_retry(state, adapter, step.target_service, metric, limit=3)
        if resp.error is not None:
            step.succeeded = False
            step.error_code = resp.error.error_code
            state.unknowns.append(f"Diagnostic {step.step_id} failed with {resp.error.error_code}")
        else:
            step.succeeded = True
            _record_metric_fact(state, resp, step.target_service, metric, diag=True)

        state.diagnostics_executed.append(step)

    state.needs_deeper_diagnostics = False
    return state


def reassess_evidence_node(state: InvestigationState) -> InvestigationState:
    """Re-evaluate hypotheses against newly gathered diagnostic facts."""
    state.step_count += 1
    facts = {f.fact_id: f for f in state.observed_facts}
    symptom_ids = [f.fact_id for f in _symptom_facts(state)]

    for hyp in state.hypotheses:
        if hyp.hypothesis_id.startswith(POOL_HYP_PREFIX):
            client = ServiceId(hyp.hypothesis_id.removeprefix(POOL_HYP_PREFIX))
            wait = facts.get(_metric_fact_id(client, MetricName.PG_POOL_WAIT_TIME_MS, diag=True))
            conns = facts.get(
                _metric_fact_id(ServiceId.POSTGRES, MetricName.PG_ACTIVE_CONNECTIONS, diag=True)
            )
            if wait is None or conns is None:
                hyp.status = HypothesisStatus.INCONCLUSIVE
                hyp.confidence = min(hyp.confidence, 0.40)
                state.unknowns.append(
                    f"{hyp.hypothesis_id}: required pool/connection diagnostics unavailable."
                )
                continue
            wait_hot = (wait.numeric_value or 0.0) > POOL_WAIT_SATURATED_MS
            conns_hot = (conns.numeric_value or 0.0) >= PG_CONNECTIONS_SATURATED
            if wait_hot and conns_hot:
                hyp.status = HypothesisStatus.SUPPORTED
                hyp.confidence = 0.94
                hyp.supporting_fact_ids = sorted(
                    {*hyp.supporting_fact_ids, *symptom_ids, wait.fact_id, conns.fact_id}
                )
            elif wait_hot or conns_hot:
                hyp.status = HypothesisStatus.INCONCLUSIVE
                hyp.confidence = 0.45
                hot = wait if wait_hot else conns
                hyp.supporting_fact_ids = sorted({*hyp.supporting_fact_ids, hot.fact_id})
                cold = conns if wait_hot else wait
                hyp.contradicting_fact_ids = sorted({*hyp.contradicting_fact_ids, cold.fact_id})
            else:
                hyp.status = HypothesisStatus.REFUTED
                hyp.confidence = 0.10
                hyp.contradicting_fact_ids = sorted(
                    {*hyp.contradicting_fact_ids, wait.fact_id, conns.fact_id}
                )

        elif hyp.hypothesis_id.startswith(DEP_HYP_PREFIX):
            dep = ServiceId(hyp.hypothesis_id.removeprefix(DEP_HYP_PREFIX))
            dep_fact = facts.get(_metric_fact_id(dep, MetricName.HTTP_5XX_RATE, diag=True))
            if dep_fact is None:
                hyp.status = HypothesisStatus.INCONCLUSIVE
                state.unknowns.append(f"{hyp.hypothesis_id}: dependency 5xx rate unavailable.")
            elif (dep_fact.numeric_value or 0.0) >= ERROR_RATE_ELEVATED:
                hyp.status = HypothesisStatus.SUPPORTED
                hyp.confidence = 0.80
                hyp.supporting_fact_ids = sorted({*symptom_ids, dep_fact.fact_id})
            else:
                hyp.status = HypothesisStatus.REFUTED
                hyp.confidence = 0.05
                hyp.contradicting_fact_ids = sorted({dep_fact.fact_id})

    return state


def _recommendation_for(
    hyp: Hypothesis,
    state: InvestigationState,
    runbook_id: str | None,
    runbook_path: str | None,
) -> RemediationRecommendation | None:
    """Return an allowlisted recommendation for a supported hypothesis, if one exists."""
    if not hyp.hypothesis_id.startswith(POOL_HYP_PREFIX):
        return None
    client = ServiceId(hyp.hypothesis_id.removeprefix(POOL_HYP_PREFIX))
    entry = ACTION_CATALOG[AllowedActionType.RESET_DB_CONNECTION_POOL]
    if client not in entry.allowed_targets:
        state.unknowns.append(
            f"No allowlisted remediation exists for connection-pool saturation on {client.value}."
        )
        return None
    return RemediationRecommendation(
        action_type="reset_db_connection_pool",
        target_service=client,
        risk_level=RiskLevel.MEDIUM,
        rationale=(
            f"Drain and reinitialize the saturated PostgreSQL connection pool on {client.value} "
            "per the approved runbook procedure."
        ),
        requires_human_approval=True,
        parameters={},
        preconditions=[
            metric_precondition(
                MetricName.PG_ACTIVE_CONNECTIONS,
                ServiceId.POSTGRES,
                ">=",
                PG_CONNECTIONS_SATURATED,
            ),
            APPROVAL_ACTIVE,
        ],
        cited_runbook_id=runbook_id,
        cited_runbook_path=runbook_path,
    )


def produce_rca_report_node(
    state: InvestigationState,
    synthesizer: RCASynthesizer | None = None,
) -> InvestigationState:
    """Synthesize final RCA report citing approved runbooks and disclosing retrieval gaps."""
    state.step_count += 1
    supported = [h for h in state.hypotheses if h.status == HypothesisStatus.SUPPORTED]

    top = max(supported, key=lambda h: h.confidence) if supported else None
    runbook_query = (
        "connection pool exhaustion 5xx latency"
        if top is None or top.hypothesis_id.startswith(POOL_HYP_PREFIX)
        else f"{top.target_service.value} dependency 5xx degradation"
    )
    rb_result = retrieve_runbooks(service_id=state.primary_service, query=runbook_query)
    automatable = [m for m in rb_result.matches if not m.human_only]
    citations = [f"{m.runbook_id} ({m.source_path})" for m in rb_result.matches]
    gaps: list[str] = []
    if rb_result.retrieval_gap_disclosed and rb_result.gap_reason:
        gaps.append(rb_result.gap_reason)

    if top is not None:
        state.investigation_status = InvestigationStatus.COMPLETED
        primary_rb = automatable[0] if automatable else None
        rec = _recommendation_for(
            top,
            state,
            primary_rb.runbook_id if primary_rb else None,
            primary_rb.source_path if primary_rb else None,
        )
        if rec is not None:
            state.recommendations.append(rec)
        else:
            state.bounded_next_diagnostic = (
                f"Inspect {top.target_service.value} logs and health; no allowlisted automated "
                "remediation applies to this root cause."
            )

        others = [h for h in supported if h.hypothesis_id != top.hypothesis_id]
        if others:
            state.unknowns.append(
                "Multiple hypotheses are supported by evidence "
                f"({', '.join(h.hypothesis_id for h in others)}); the highest-confidence one "
                "is reported."
            )

        summary = (
            synthesizer.synthesize_root_cause_summary(top, state.observed_facts)
            if synthesizer is not None
            else top.statement
        )
        state.final_report = RCAReport(
            incident_id=state.incident_id,
            status="COMPLETED",
            root_cause_summary=summary,
            confidence=top.confidence,
            observed_facts=state.observed_facts,
            hypotheses=state.hypotheses,
            diagnostics_executed=state.diagnostics_executed,
            recommendations=state.recommendations,
            unknowns_and_uncertainties=state.unknowns,
            bounded_next_diagnostic=state.bounded_next_diagnostic,
            runbook_citations=citations,
            retrieval_gaps=gaps,
        )
    else:
        state.investigation_status = InvestigationStatus.INCONCLUSIVE
        if not state.bounded_next_diagnostic:
            state.bounded_next_diagnostic = (
                f"Inspect {state.primary_service.value} health and dependencies once telemetry "
                "backends confirm a sustained anomaly."
            )
        if not state.unknowns:
            state.unknowns.append(
                "Collected evidence did not support any hypothesis; root cause remains unconfirmed."
            )

        state.final_report = RCAReport(
            incident_id=state.incident_id,
            status="INCONCLUSIVE",
            root_cause_summary=(
                "Insufficient or healthy telemetry evidence to confirm a definitive root cause."
            ),
            confidence=0.25,
            observed_facts=state.observed_facts,
            hypotheses=state.hypotheses,
            diagnostics_executed=state.diagnostics_executed,
            recommendations=[],
            unknowns_and_uncertainties=state.unknowns,
            bounded_next_diagnostic=state.bounded_next_diagnostic,
            runbook_citations=citations,
            retrieval_gaps=gaps,
        )

    return state
