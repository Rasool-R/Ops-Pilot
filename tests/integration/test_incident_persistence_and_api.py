"""Incident persistence, pagination, safe resume, state-regression and concurrency guards."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import (
    ApprovalStatus,
    DiagnosticRun,
    EvidenceRecord,
    HypothesisRecord,
    Incident,
    IncidentReport,
    IncidentStatus,
    InvestigationStatus,
    RemediationProposal,
    ServiceId,
)
from app.integrations.telemetry import MockTelemetryAdapter
from app.services.incident_service import IncidentService
from app.services.remediation_service import RemediationService
from tests.helpers import ScriptedTelemetryAdapter, alert_input, faulted_metrics

INGEST = {
    "idempotency_key": "api-delivery-001",
    "alert_fingerprint": "fp-order-pool-saturation",
    "service_id": "order-service",
    "title": "High 5xx and connection pool exhaustion on order-service",
    "severity": "CRITICAL",
    "starts_at_utc": "2026-10-28T10:00:00Z",
    "labels": {"alertname": "OrderServiceHigh5xxRate"},
    "annotations": {"summary": "5xx > 20%"},
}


def test_ingest_api_persists_full_rca_artifacts_and_supports_pagination(
    client: TestClient, operator_headers: dict[str, str], db_session: Session
) -> None:
    resp = client.post("/api/v1/incidents/ingest", json=INGEST, headers=operator_headers)
    assert resp.status_code == 201
    data = resp.json()
    assert data["investigation_status"] == "COMPLETED"
    assert data["approval_status"] == "PENDING_APPROVAL"
    assert data["evidence_count"] >= 5
    assert data["hypotheses_count"] == 3
    assert data["diagnostics_count"] == 4
    assert data["remediation_proposals_count"] == 1
    assert "connection-pool saturation" in data["root_cause_summary"]

    assert len(list(db_session.scalars(select(EvidenceRecord)).all())) >= 5
    assert len(list(db_session.scalars(select(HypothesisRecord)).all())) == 3
    assert len(list(db_session.scalars(select(DiagnosticRun)).all())) == 4
    assert len(list(db_session.scalars(select(IncidentReport)).all())) == 1
    proposal = db_session.scalar(select(RemediationProposal))
    assert proposal is not None
    assert proposal.parameters_json == {}
    assert proposal.requested_by == "agent.investigation_graph"

    listing = client.get(
        "/api/v1/incidents", params={"limit": 10, "offset": 0}, headers=operator_headers
    ).json()
    assert listing["count"] == 1
    assert (
        client.get(f"/api/v1/incidents/{data['id']}", headers=operator_headers).json()["id"]
        == data["id"]
    )


def test_inconclusive_run_is_rerun_without_duplicates(db_session: Session) -> None:
    failing = IncidentService(
        session=db_session,
        telemetry_adapter=MockTelemetryAdapter(fault_injected=True, simulate_failure=True),
    )
    first, created = failing.ingest_and_investigate(alert_input(key="resume-001"))
    assert created is True
    assert first.investigation_status == InvestigationStatus.INCONCLUSIVE.value
    assert len(first.remediation_proposals) == 0

    healthy = IncidentService(session=db_session, telemetry_adapter=MockTelemetryAdapter())
    resumed = healthy.run_or_resume_investigation(first.id)
    assert resumed.investigation_status == InvestigationStatus.COMPLETED.value
    assert len(resumed.remediation_proposals) == 1

    healthy.run_or_resume_investigation(first.id, force_rerun=True)
    assert len(list(db_session.scalars(select(RemediationProposal)).all())) == 1
    assert len(list(db_session.scalars(select(IncidentReport)).all())) == 1


def test_forced_rerun_never_regresses_approval_or_lifecycle_state(db_session: Session) -> None:
    """Regression: re-investigating reset approval_status to PENDING_APPROVAL."""
    service = IncidentService(session=db_session, telemetry_adapter=MockTelemetryAdapter())
    incident, _ = service.ingest_and_investigate(alert_input(key="regress-001"))
    proposal_id = incident.remediation_proposals[0].id
    RemediationService(session=db_session).record_approval_decision(
        proposal_id, "sre.alice", "APPROVED", "ok"
    )
    db_session.execute(
        update(Incident)
        .where(Incident.id == incident.id)
        .values(incident_status=IncidentStatus.MITIGATING.value)
    )
    db_session.commit()

    rerun = service.run_or_resume_investigation(incident.id, force_rerun=True)
    assert rerun.approval_status == ApprovalStatus.APPROVED.value
    assert rerun.incident_status == IncidentStatus.MITIGATING.value
    proposal = db_session.get(RemediationProposal, proposal_id)
    assert proposal is not None
    assert proposal.approval_status == ApprovalStatus.APPROVED.value


def test_concurrent_investigation_is_not_started_twice(db_session: Session) -> None:
    class _Counting(MockTelemetryAdapter):
        calls = 0

        def query_metrics(self, req: Any) -> Any:
            type(self).calls += 1
            return super().query_metrics(req)

    service = IncidentService(session=db_session, telemetry_adapter=_Counting())
    incident, _ = service.ingest(alert_input(key="claim-001"))
    db_session.execute(
        update(Incident)
        .where(Incident.id == incident.id)
        .values(
            investigation_status=InvestigationStatus.RUNNING.value,
            updated_at_utc=datetime.now(UTC),
        )
    )
    db_session.commit()

    result = service.run_or_resume_investigation(incident.id)
    assert result.investigation_status == InvestigationStatus.RUNNING.value
    assert _Counting.calls == 0

    # a stale RUNNING claim (crashed worker) can be reclaimed
    db_session.execute(
        update(Incident)
        .where(Incident.id == incident.id)
        .values(updated_at_utc=datetime.now(UTC) - timedelta(minutes=30))
    )
    db_session.commit()
    reclaimed = service.run_or_resume_investigation(incident.id)
    assert reclaimed.investigation_status == InvestigationStatus.COMPLETED.value


def test_crashed_investigation_is_marked_failed_and_resumes_from_checkpoint(
    db_session: Session,
) -> None:
    from app.integrations.telemetry import MetricName

    class _Crashy(ScriptedTelemetryAdapter):
        armed = True

        def query_metrics(self, req: Any) -> Any:
            if self.armed and req.metric_name == MetricName.PG_POOL_WAIT_TIME_MS:
                raise RuntimeError("boom")
            return super().query_metrics(req)

    crashy = _Crashy(faulted_metrics())
    service = IncidentService(session=db_session, telemetry_adapter=crashy)
    failed, _ = service.ingest_and_investigate(alert_input(key="crash-001"))
    assert failed.investigation_status == InvestigationStatus.FAILED.value
    first_5xx = crashy.metric_calls.count((ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE))

    crashy.armed = False
    recovered = service.run_or_resume_investigation(failed.id)
    assert recovered.investigation_status == InvestigationStatus.COMPLETED.value
    assert (
        crashy.metric_calls.count((ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE)) == first_5xx
    )
