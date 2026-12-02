"""Incident lifecycle, approvals API, HTML report and exposure review."""

from collections.abc import Callable

from fastapi.testclient import TestClient

from app.config import Settings
from app.services.report_service import build_infrastructure_links

INGEST = {
    "idempotency_key": "ui-test-delivery-001",
    "alert_fingerprint": "fp-ui-order-pool",
    "service_id": "order-service",
    "title": "Order-service 5xx spike for UI lifecycle test",
    "severity": "CRITICAL",
    "starts_at_utc": "2026-10-30T10:00:00Z",
}


def _ingest(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    incident_id = client.post("/api/v1/incidents/ingest", json=INGEST, headers=headers).json()["id"]
    lifecycle = client.get(f"/api/v1/incidents/{incident_id}/lifecycle", headers=headers).json()
    return incident_id, lifecycle["proposals"][0]["proposal_id"]


def test_dry_run_leaves_the_incident_open_and_reports_no_recovery(
    client: TestClient, operator_headers: dict[str, str], approver_headers: dict[str, str]
) -> None:
    """Regression: executing with dry_run used to mark the incident RESOLVED."""
    incident_id, proposal_id = _ingest(client, operator_headers)
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{proposal_id}/execute",
            json={"dry_run": True},
            headers=operator_headers,
        ).status_code
        == 403
    )
    decide = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/decide",
        json={"decision": "APPROVED", "reason": "Approved for a dry run."},
        headers=approver_headers,
    )
    assert decide.status_code == 200
    assert decide.json()["approver_id"] == "sre.alice"

    executed = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/execute",
        json={"dry_run": True},
        headers=operator_headers,
    )
    assert executed.status_code == 200
    body = executed.json()
    assert body["dry_run"] is True
    assert body["execution_status"] == "DRY_RUN_COMPLETED"
    assert body["verification_status"] == "NOT_ATTEMPTED"
    assert body["recovered"] is False

    final = client.get(
        f"/api/v1/incidents/{incident_id}/lifecycle", headers=operator_headers
    ).json()
    assert final["incident_status"] == "INVESTIGATING"
    assert final["recovery_verification_status"] == "NOT_ATTEMPTED"

    # the global switch cannot be bypassed from the API either
    live = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/execute",
        json={"dry_run": False},
        headers=operator_headers,
    )
    assert live.status_code == 403
    assert live.json()["detail"]["violation_code"] == "LIVE_EXECUTION_DISABLED"


def test_full_lifecycle_report_and_ui_with_live_remediation(
    make_client: Callable[..., TestClient],
    operator_headers: dict[str, str],
    approver_headers: dict[str, str],
    viewer_headers: dict[str, str],
) -> None:
    client = make_client(REMEDIATION_DRY_RUN_ONLY="false")
    incident_id, proposal_id = _ingest(client, operator_headers)

    assert (
        client.post(
            f"/api/v1/approvals/proposals/{proposal_id}/decide",
            json={"decision": "APPROVED", "reason": "Confirmed pool exhaustion."},
            headers=approver_headers,
        ).status_code
        == 200
    )
    again = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/decide",
        json={"decision": "REJECTED", "reason": "changed my mind"},
        headers=approver_headers,
    )
    assert again.status_code == 409
    assert again.json()["detail"]["conflict_code"] == "DECISION_ALREADY_RECORDED"

    executed = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/execute",
        json={"dry_run": False},
        headers=operator_headers,
    )
    assert executed.status_code == 200
    assert executed.json()["recovered"] is True

    final = client.get(f"/api/v1/incidents/{incident_id}/lifecycle", headers=viewer_headers).json()
    assert final["incident_status"] == "RESOLVED"
    assert final["approval_status"] == "APPROVED"
    assert final["remediation_execution_status"] == "SUCCEEDED"
    assert final["recovery_verification_status"] == "VERIFIED_RECOVERED"
    assert len(final["approvals"]) == 1
    assert final["approvals"][0]["approver_id"] == "sre.alice"
    assert len(final["executions"]) == 1
    assert final["executions"][0]["recovered"] is True
    audit_types = [e["event_type"] for e in final["audit_timeline"]]
    for expected in (
        "incident.created",
        "investigation.completed",
        "remediation.approval.approved",
        "remediation.execution.started",
        "remediation.action.executed",
        "remediation.verification.completed",
    ):
        assert expected in audit_types
    assert "prometheus_service_5xx_url" in final["dashboard_links"]

    report = client.get(f"/api/v1/incidents/{incident_id}/report", headers=viewer_headers).json()
    assert report["status"] == "COMPLETED"
    assert "RB-PG-POOL-001" in str(report["runbook_citations"])

    ui = client.get(f"/api/v1/incidents/{incident_id}/ui", headers=viewer_headers)
    assert ui.status_code == 200
    assert "Incident Overview:" in ui.text
    assert "VERIFIED_RECOVERED" in ui.text
    assert "Prometheus HTTP 5xx Graph" in ui.text


def test_unknown_ids_return_404(client: TestClient, operator_headers: dict[str, str]) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/v1/incidents/{missing}", headers=operator_headers).status_code == 404
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{missing}/execute", json={}, headers=operator_headers
        ).status_code
        == 404
    )


def test_dashboard_links_strip_embedded_credentials_for_exposure_safety() -> None:
    settings = Settings(
        APP_ENV="testing",
        PROMETHEUS_BASE_URL="http://prom_admin:super_secret_prom_pw@prometheus.internal:9090",
        ALERTMANAGER_BASE_URL="http://am_user:am_secret_pw@alertmanager.internal:9093",
    )
    links = build_infrastructure_links("order-service", settings=settings)
    assert "super_secret_prom_pw" not in links.prometheus_service_5xx_url
    assert "prom_admin" not in links.prometheus_service_5xx_url
    assert "am_secret_pw" not in links.alertmanager_alerts_url
