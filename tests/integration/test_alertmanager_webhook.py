"""Alertmanager webhook: async investigation, correlation, resolved handling."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Alert, AuditEvent, Incident

URL = "/api/v1/alerts/webhook"


def _item(
    status: str = "firing",
    service_id: str = "order-service",
    fingerprint: str = "fp-am-1",
    alertname: str = "OrderServiceHigh5xxRate",
    starts_at: datetime | None = None,
    ends_at: str | None = None,
) -> dict[str, object]:
    item: dict[str, object] = {
        "status": status,
        "labels": {"alertname": alertname, "service_id": service_id, "severity": "CRITICAL"},
        "annotations": {"summary": f"{alertname} on {service_id}"},
        "startsAt": (starts_at or datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
        "fingerprint": fingerprint,
    }
    if ends_at is not None:
        item["endsAt"] = ends_at
    return item


def _payload(*items: dict[str, object], status: str = "firing") -> dict[str, object]:
    return {"version": "4", "status": status, "receiver": "opspilot-webhook", "alerts": list(items)}


def test_firing_returns_202_and_investigates_in_background(
    client: TestClient, webhook_headers: dict[str, str], db_session: Session
) -> None:
    resp = client.post(URL, json=_payload(_item()), headers=webhook_headers)
    assert resp.status_code == 202
    data = resp.json()
    assert (data["firing_processed"], data["incidents_created"]) == (1, 1)
    assert data["investigations_scheduled"] == 1

    db_session.expire_all()
    incident = db_session.get(Incident, data["incident_ids"][0])
    assert incident is not None
    assert incident.investigation_status == "COMPLETED"
    assert incident.approval_status == "PENDING_APPROVAL"


def test_symptoms_of_one_fault_correlate_into_a_single_incident(
    client: TestClient, webhook_headers: dict[str, str], db_session: Session
) -> None:
    """Three alerts (different fingerprints) for one service must not create three incidents."""
    payload = _payload(
        _item(fingerprint="fp-a", alertname="OrderServiceHigh5xxRate"),
        _item(fingerprint="fp-b", alertname="OrderServiceHighLatencyP95"),
        _item(fingerprint="fp-c", alertname="PostgresConnectionPoolSaturation"),
    )
    data = client.post(URL, json=payload, headers=webhook_headers).json()
    assert data["incidents_created"] == 1
    assert len(data["incident_ids"]) == 1
    assert data["investigations_scheduled"] == 1
    assert len(list(db_session.scalars(select(Alert)).all())) == 3

    # a different service gets its own incident
    other = client.post(
        URL,
        json=_payload(_item(service_id="payment-service", fingerprint="fp-p")),
        headers=webhook_headers,
    ).json()
    assert other["incidents_created"] == 1
    assert len(list(db_session.scalars(select(Incident)).all())) == 2


def test_repeated_delivery_is_idempotent_and_repeat_firing_attaches(
    client: TestClient, webhook_headers: dict[str, str], db_session: Session
) -> None:
    t0 = datetime.now(UTC) - timedelta(minutes=5)
    first = client.post(URL, json=_payload(_item(starts_at=t0)), headers=webhook_headers).json()
    same = client.post(URL, json=_payload(_item(starts_at=t0)), headers=webhook_headers).json()
    assert same["incident_ids"] == first["incident_ids"]
    assert same["investigations_scheduled"] == 0  # already COMPLETED
    assert len(list(db_session.scalars(select(Alert)).all())) == 1

    later = client.post(
        URL,
        json=_payload(_item(starts_at=datetime.now(UTC) - timedelta(minutes=1))),
        headers=webhook_headers,
    ).json()
    assert later["incidents_created"] == 0
    assert later["incident_ids"] == first["incident_ids"]
    assert len(list(db_session.scalars(select(Alert)).all())) == 2


def test_zero_time_ends_at_on_firing_alerts_is_not_treated_as_resolved(
    client: TestClient, webhook_headers: dict[str, str], db_session: Session
) -> None:
    """Alertmanager sends endsAt=0001-01-01 for firing alerts; it must be stored as NULL."""
    client.post(URL, json=_payload(_item(ends_at="0001-01-01T00:00:00Z")), headers=webhook_headers)
    alert = db_session.scalar(select(Alert))
    assert alert is not None
    assert alert.ends_at_utc is None


def test_resolved_notification_sets_ends_at_even_after_incident_is_resolved(
    make_client: Callable[..., TestClient],
    webhook_headers: dict[str, str],
    operator_headers: dict[str, str],
    approver_headers: dict[str, str],
    db_session: Session,
) -> None:
    """Regression: the normal order is incident RESOLVED first, then the alert clears."""
    client = make_client(REMEDIATION_DRY_RUN_ONLY="false")
    t0 = datetime.now(UTC) - timedelta(minutes=5)
    data = client.post(URL, json=_payload(_item(starts_at=t0)), headers=webhook_headers).json()
    incident_id = data["incident_ids"][0]
    proposal_id = client.get(
        f"/api/v1/incidents/{incident_id}/lifecycle", headers=operator_headers
    ).json()["proposals"][0]["proposal_id"]
    client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/decide",
        json={"decision": "APPROVED", "reason": "Verified."},
        headers=approver_headers,
    )
    executed = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/execute",
        json={"dry_run": False},
        headers=operator_headers,
    )
    assert executed.json()["recovered"] is True
    db_session.expire_all()
    assert db_session.get(Incident, incident_id).incident_status == "RESOLVED"  # type: ignore[union-attr]

    resolved = client.post(
        URL,
        json=_payload(
            _item(status="resolved", starts_at=t0, ends_at=datetime.now(UTC).isoformat()),
            status="resolved",
        ),
        headers=webhook_headers,
    ).json()
    assert resolved["resolved_processed"] == 1
    db_session.expire_all()
    alert = db_session.scalar(select(Alert))
    assert alert is not None
    assert alert.ends_at_utc is not None
    events = [e.event_type for e in db_session.scalars(select(AuditEvent)).all()]
    assert "alert.resolved_notification" in events


def test_stale_alerts_are_skipped_and_unknown_services_rejected(
    client: TestClient, webhook_headers: dict[str, str]
) -> None:
    stale = client.post(
        URL,
        json=_payload(_item(starts_at=datetime.now(UTC) - timedelta(hours=48))),
        headers=webhook_headers,
    )
    assert stale.status_code == 202
    assert stale.json()["stale_skipped"] == 1
    assert stale.json()["incidents_created"] == 0

    bad = client.post(
        URL, json=_payload(_item(service_id="unknown-rogue-service")), headers=webhook_headers
    )
    assert bad.status_code == 422


def test_webhook_rejects_more_alerts_than_the_documented_bound(
    client: TestClient, webhook_headers: dict[str, str]
) -> None:
    items = [_item(fingerprint=f"fp-{i}") for i in range(60)]
    resp = client.post(URL, json=_payload(*items), headers=webhook_headers)
    assert resp.status_code == 422  # Alertmanager max_alerts=20 is also enforced server-side
