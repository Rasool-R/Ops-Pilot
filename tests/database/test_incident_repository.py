"""Persistence, idempotency, correlation, race safety and schema constraints (SQLite)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    Alert,
    ApprovalStatus,
    AuditEvent,
    Incident,
    IncidentStatus,
    InvestigationStatus,
    RecoveryVerificationStatus,
    RemediationExecutionStatus,
    ServiceId,
)
from app.db.repository import IncidentRepository
from tests.helpers import alert_input

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_ingest_alert_creates_incident_with_distinct_state_machines(db_session: Session) -> None:
    incident, alert, created_new = IncidentRepository(db_session).ingest_alert(alert_input())

    assert created_new is True
    assert incident.incident_status == IncidentStatus.OPEN.value
    assert incident.investigation_status == InvestigationStatus.PENDING.value
    assert incident.approval_status == ApprovalStatus.NOT_REQUIRED.value
    assert incident.remediation_execution_status == RemediationExecutionStatus.NOT_STARTED.value
    assert incident.recovery_verification_status == RecoveryVerificationStatus.PENDING.value
    assert alert.incident_id == incident.id
    events = {
        e.event_type
        for e in db_session.scalars(select(AuditEvent).where(AuditEvent.incident_id == incident.id))
    }
    assert {"incident.created", "alert.ingested"} <= events


def test_duplicate_idempotency_key_does_not_duplicate_records(db_session: Session) -> None:
    repo = IncidentRepository(db_session)
    payload = alert_input(key="dup-key-123")
    inc1, alert1, created1 = repo.ingest_alert(payload)
    inc2, alert2, created2 = repo.ingest_alert(payload)
    assert (created1, created2) == (True, False)
    assert (inc1.id, alert1.id) == (inc2.id, alert2.id)
    assert len(list(db_session.scalars(select(Incident)).all())) == 1
    assert len(list(db_session.scalars(select(Alert)).all())) == 1


def test_different_alerts_for_one_service_correlate_but_services_stay_separate(
    db_session: Session,
) -> None:
    repo = IncidentRepository(db_session)
    inc1, a1, c1 = repo.ingest_alert(alert_input(key="dkey-1", fingerprint="fp-one"))
    inc2, a2, c2 = repo.ingest_alert(alert_input(key="dkey-2", fingerprint="fp-two"))
    assert (c1, c2) == (True, False)
    assert inc1.id == inc2.id
    assert a1.id != a2.id
    other, _, c3 = repo.ingest_alert(
        alert_input(key="dkey-3", fingerprint="fp-three", service=ServiceId.PAYMENT_SERVICE)
    )
    assert c3 is True
    assert other.id != inc1.id


def test_resolved_incident_allows_a_new_active_incident(db_session: Session) -> None:
    repo = IncidentRepository(db_session)
    inc1, _, _ = repo.ingest_alert(alert_input(key="rkey-1"))
    inc1.incident_status = IncidentStatus.RESOLVED.value
    db_session.commit()
    inc2, _, created = repo.ingest_alert(alert_input(key="rkey-2"))
    assert created is True
    assert inc2.id != inc1.id


def test_losing_the_incident_creation_race_attaches_to_the_winner(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulates a concurrent request that created the active incident between check and insert."""
    repo = IncidentRepository(db_session)
    winner, _, _ = repo.ingest_alert(alert_input(key="race-1", fingerprint="fp-race"))

    real_find = repo._find_active_incident
    calls = {"n": 0}

    def blind_first_lookup(service_id: str) -> Incident | None:
        calls["n"] += 1
        return None if calls["n"] == 1 else real_find(service_id)

    monkeypatch.setattr(repo, "_find_active_incident", blind_first_lookup)
    incident, alert, created = repo.ingest_alert(alert_input(key="race-2", fingerprint="fp-race2"))

    assert created is False
    assert incident.id == winner.id
    assert alert.incident_id == winner.id
    assert len(list(db_session.scalars(select(Incident)).all())) == 1
    assert len(list(db_session.scalars(select(Alert)).all())) == 2


def test_database_rejects_duplicate_active_incident_and_invalid_status(db_session: Session) -> None:
    """The constraints themselves (not just app logic) guard the invariants."""
    repo = IncidentRepository(db_session)
    incident, _, _ = repo.ingest_alert(alert_input(key="ckey-1"))

    db_session.add(
        Incident(
            service_id="order-service",
            alert_fingerprint="other",
            title="duplicate active",
            severity="HIGH",
            incident_status="OPEN",
            investigation_status="PENDING",
            approval_status="NOT_REQUIRED",
            remediation_execution_status="NOT_STARTED",
            recovery_verification_status="PENDING",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    with pytest.raises(IntegrityError):
        db_session.execute(
            text("UPDATE incidents SET incident_status = 'BOGUS' WHERE id = :i"), {"i": incident.id}
        )
        db_session.commit()
    db_session.rollback()


def test_resolved_notification_sets_ends_at_without_resolving_incident(db_session: Session) -> None:
    repo = IncidentRepository(db_session)
    payload = alert_input(key="reskey-1", fingerprint="fp-res")
    incident, alert, _ = repo.ingest_alert(payload)
    assert alert.ends_at_utc is None

    resolved_in = payload.model_copy(update={"ends_at_utc": datetime.now(UTC)})
    found, matched = repo.record_resolved_alert(resolved_in)
    assert matched is True
    assert found is not None
    db_session.refresh(alert)
    assert alert.ends_at_utc is not None
    assert incident.incident_status == IncidentStatus.OPEN.value  # humans/verification decide

    assert (
        repo.record_resolved_alert(alert_input(key="xkey-1", fingerprint="unknown-fp"))[1] is False
    )


def test_alembic_migrations_are_present_and_linear() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1, "migrations must have a single head"
    assert script.get_current_head() == "0004_integrity_hardening"
