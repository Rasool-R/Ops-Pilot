"""Authentication, RBAC and webhook authentication are fail-closed."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from app.api.security import Role, parse_api_keys
from tests.conftest import APPROVER_TOKEN, OPERATOR_TOKEN, WEBHOOK_TOKEN, bearer

INGEST = {
    "idempotency_key": "auth-test-001",
    "alert_fingerprint": "fp-auth",
    "service_id": "order-service",
    "title": "auth test",
    "severity": "CRITICAL",
    "starts_at_utc": "2026-10-28T10:00:00Z",
}
FAKE_ID = "00000000-0000-0000-0000-000000000000"
PROTECTED_READS = [
    "/api/v1/incidents",
    f"/api/v1/incidents/{FAKE_ID}",
    f"/api/v1/incidents/{FAKE_ID}/lifecycle",
    f"/api/v1/incidents/{FAKE_ID}/report",
    f"/api/v1/incidents/{FAKE_ID}/ui",
]


@pytest.mark.parametrize("path", PROTECTED_READS)
def test_reads_require_credentials(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401
    assert client.get(path, headers=bearer("wrong-token")).status_code == 401
    assert client.get(path, headers={"Authorization": "Basic abc"}).status_code == 401


def test_viewer_can_read_but_not_mutate(client: TestClient, viewer_headers: dict[str, str]) -> None:
    assert client.get("/api/v1/incidents", headers=viewer_headers).status_code == 200
    assert (
        client.post("/api/v1/incidents/ingest", json=INGEST, headers=viewer_headers).status_code
        == 403
    )
    assert (
        client.post(f"/api/v1/incidents/{FAKE_ID}/investigate", headers=viewer_headers).status_code
        == 403
    )
    body = {"decision": "APPROVED", "reason": "viewer should not approve"}
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{FAKE_ID}/decide", json=body, headers=viewer_headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{FAKE_ID}/execute", json={}, headers=viewer_headers
        ).status_code
        == 403
    )


def test_operators_cannot_approve_and_approvers_cannot_execute(
    client: TestClient, operator_headers: dict[str, str], approver_headers: dict[str, str]
) -> None:
    body = {"decision": "APPROVED", "reason": "operator tries to approve"}
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{FAKE_ID}/decide", json=body, headers=operator_headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{FAKE_ID}/execute", json={}, headers=approver_headers
        ).status_code
        == 403
    )
    assert (
        client.post("/api/v1/incidents/ingest", json=INGEST, headers=approver_headers).status_code
        == 403
    )


def test_approver_identity_comes_from_the_credential_not_the_body(
    client: TestClient, operator_headers: dict[str, str], approver_headers: dict[str, str]
) -> None:
    ingest = client.post("/api/v1/incidents/ingest", json=INGEST, headers=operator_headers)
    assert ingest.status_code == 201
    incident_id = ingest.json()["id"]
    proposals = client.get(
        f"/api/v1/incidents/{incident_id}/lifecycle", headers=operator_headers
    ).json()["proposals"]
    proposal_id = proposals[0]["proposal_id"]

    spoof = {"approver_id": "someone.else", "decision": "APPROVED", "reason": "spoof attempt"}
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{proposal_id}/decide",
            json=spoof,
            headers=approver_headers,
        ).status_code
        == 422
    )
    ok = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/decide",
        json={"decision": "APPROVED", "reason": "Verified in Prometheus."},
        headers=approver_headers,
    )
    assert ok.status_code == 200
    assert ok.json()["approver_id"] == "sre.alice"
    # parameters can no longer be supplied at execution time
    assert (
        client.post(
            f"/api/v1/approvals/proposals/{proposal_id}/execute",
            json={"parameters": {"force": True}},
            headers=operator_headers,
        ).status_code
        == 422
    )


def test_missing_api_credentials_configuration_fails_closed(
    make_client: Callable[..., TestClient],
) -> None:
    client = make_client(API_KEYS="")
    resp = client.get("/api/v1/incidents", headers=bearer(OPERATOR_TOKEN))
    assert resp.status_code == 503


def test_health_and_metrics_do_not_require_credentials(client: TestClient) -> None:
    assert client.get("/api/v1/health").status_code == 200
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "opspilot_investigations_total" in metrics.text


def test_parse_api_keys_validates_entries() -> None:
    from app.policies.authorization import validate_human_approver_identity

    assert validate_human_approver_identity("sre.alice")[0] is True
    assert validate_human_approver_identity("alice.system")[0] is True  # only the leading token

    entries = parse_api_keys("a.b:operator:t1, c.d:approver:t2")
    assert [(p.name, p.role) for p, _ in entries] == [
        ("a.b", Role.OPERATOR),
        ("c.d", Role.APPROVER),
    ]
    for bad in (
        "nocolons",
        "x:superuser:tok",
        "x:operator:",
        "agent:approver:tok",
        "agent-1:approver:tok",
        "system.admin:approver:tok",
        "llm_worker:approver:tok",
    ):
        with pytest.raises(ValueError):
            parse_api_keys(bad)


# ------------------------------------------------------------------ webhook auth
def _payload() -> dict[str, object]:
    from datetime import UTC, datetime, timedelta

    return {
        "version": "4",
        "status": "firing",
        "receiver": "opspilot-webhook",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "X", "service_id": "order-service", "severity": "CRITICAL"},
                "annotations": {"summary": "Elevated 5xx on order-service"},
                "startsAt": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                "fingerprint": "fp-webhook-auth",
            }
        ],
    }


def test_webhook_authentication_is_fail_closed(
    client: TestClient, make_client: Callable[..., TestClient]
) -> None:
    url = "/api/v1/alerts/webhook"
    assert client.post(url, json=_payload()).status_code == 401
    assert client.post(url, json=_payload(), headers=bearer("nope")).status_code == 401
    # API operator credentials must not double as webhook credentials
    assert client.post(url, json=_payload(), headers=bearer(OPERATOR_TOKEN)).status_code == 401
    assert client.post(url, json=_payload(), headers=bearer(APPROVER_TOKEN)).status_code == 401
    assert client.post(url, json=_payload(), headers=bearer(WEBHOOK_TOKEN)).status_code == 202
    legacy = {"X-OpsPilot-Webhook-Secret": WEBHOOK_TOKEN}
    assert client.post(url, json=_payload(), headers=legacy).status_code == 202

    unconfigured = make_client(WEBHOOK_SHARED_SECRET="unconfigured")
    assert (
        unconfigured.post(url, json=_payload(), headers=bearer("unconfigured")).status_code == 503
    )
    placeholder = make_client(WEBHOOK_SHARED_SECRET="<CHANGE_ME_WEBHOOK_SECRET>")
    assert (
        placeholder.post(
            url, json=_payload(), headers=bearer("<CHANGE_ME_WEBHOOK_SECRET>")
        ).status_code
        == 503
    )


def test_production_refuses_insecure_configuration() -> None:
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(APP_ENV="production", WEBHOOK_SHARED_SECRET="unconfigured")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(APP_ENV="production", API_KEYS="", WEBHOOK_SHARED_SECRET="s3cret-value")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(  # mock telemetry/executor are never allowed in production
            APP_ENV="production",
            API_KEYS="a.b:operator:tok",  # type: ignore[arg-type]
            WEBHOOK_SHARED_SECRET="s3cret-value",  # type: ignore[arg-type]
            USE_MOCK_TELEMETRY=True,
        )
