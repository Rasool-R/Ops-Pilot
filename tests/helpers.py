"""Reusable test doubles and builders."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.agents.state import InvestigationState
from app.db.models import Incident, ServiceId, Severity
from app.db.repository import NormalizedAlertInput
from app.integrations.telemetry import get_mock_environment
from app.services.incident_service import IncidentService
from evaluation.scripted_adapter import (
    HEALTHY,
    FixedTimestampAdapter,
    ScriptedTelemetryAdapter,
    faulted_metrics,
)


def initial_state(
    service: ServiceId = ServiceId.ORDER_SERVICE,
    max_steps: int = 10,
    incident_id: str = "inc-test-001",
) -> InvestigationState:
    """Baseline investigation state for an alert on `service`."""
    return InvestigationState(
        incident_id=incident_id,
        alert_fingerprint="fp-test",
        primary_service=service,
        alert_title=f"Elevated HTTP 5xx error rate on {service.value}",
        severity=Severity.CRITICAL,
        max_steps=max_steps,
    )


def alert_input(
    key: str = "alert-delivery-001",
    fingerprint: str = "fp-order-service-5xx",
    service: ServiceId = ServiceId.ORDER_SERVICE,
    title: str = "Elevated HTTP 5xx rate and DB pool saturation on order-service",
    starts_at: datetime | None = None,
) -> NormalizedAlertInput:
    """Build a normalized alert."""
    return NormalizedAlertInput(
        idempotency_key=key,
        alert_fingerprint=fingerprint,
        service_id=service,
        title=title,
        severity=Severity.CRITICAL,
        starts_at_utc=starts_at or datetime(2026, 10, 26, 10, 0, 0, tzinfo=UTC),
    )


def seed_incident(session: Session, key: str = "seed-001") -> tuple[Incident, str]:
    """Ingest + investigate against the shared mock environment; return (incident, proposal_id)."""
    service = IncidentService(session=session)
    incident, _ = service.ingest_and_investigate(alert_input(key=key, fingerprint=f"fp-{key}"))
    assert len(incident.remediation_proposals) == 1
    assert get_mock_environment().fault_injected is True
    return incident, incident.remediation_proposals[0].id


__all__ = ["HEALTHY", "FixedTimestampAdapter", "ScriptedTelemetryAdapter", "faulted_metrics"]
