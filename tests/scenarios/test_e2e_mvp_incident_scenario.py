"""End-to-end scenario against the in-process simulator (no mocks inside OpsPilot itself).

fault injection -> alert webhook (authenticated) -> background LangGraph RCA -> human approval
-> policy/precondition gated live execution -> fresh-telemetry verification -> resolved.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.db.models import RemediationExecutionStatus
from app.integrations.telemetry import (
    METRIC_UNITS,
    DataPoint,
    LogEntry,
    LogQueryRequest,
    LogQueryResponse,
    StructuredTelemetryError,
    TelemetryQueryRequest,
    TelemetryQueryResponse,
)
from app.policies.remediation_policy import ActionRequest
from app.simulator.service import create_simulator_app
from app.tools.remediation import ExecutionOutcome
from tests.conftest import SIMULATOR_TOKEN, bearer


class SimulatorBridge:
    """Adapts the in-process simulator to the telemetry and executor contracts."""

    def __init__(self, sim: TestClient) -> None:
        self._sim = sim

    def query_metrics(self, req: TelemetryQueryRequest) -> TelemetryQueryResponse:
        now = datetime.now(UTC)
        prefix = f'{req.metric_name.value}{{service="{req.service_id.value}"}}'
        for line in self._sim.get("/metrics").text.splitlines():
            if line.startswith(prefix):
                return TelemetryQueryResponse(
                    source="simulator_prometheus",
                    service_id=req.service_id,
                    metric_name=req.metric_name,
                    unit=METRIC_UNITS[req.metric_name],
                    collected_at_utc=now,
                    series=[DataPoint(timestamp_utc=now, value=float(line.split()[1]))],
                )
        return TelemetryQueryResponse(
            source="simulator_prometheus",
            service_id=req.service_id,
            metric_name=req.metric_name,
            unit=METRIC_UNITS[req.metric_name],
            collected_at_utc=now,
            error=StructuredTelemetryError(error_code="NO_DATA", message="absent", retryable=False),
        )

    def query_logs(self, req: LogQueryRequest) -> LogQueryResponse:
        payload = self._sim.get(
            "/telemetry/logs", params={"service_id": req.service_id.value, "limit": req.limit}
        ).json()
        return LogQueryResponse(
            source="simulator_logs",
            service_id=req.service_id,
            collected_at_utc=datetime.now(UTC),
            logs=[
                LogEntry(
                    timestamp_utc=datetime.fromisoformat(i["timestamp"]),
                    level=str(i["level"]),
                    service=str(i["service"]),
                    message=str(i["message"]),
                )
                for i in payload["logs"]
            ],
        )

    def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
        now = datetime.now(UTC)
        if dry_run:
            return ExecutionOutcome(
                succeeded=True,
                execution_status=RemediationExecutionStatus.DRY_RUN_COMPLETED,
                dry_run=True,
                message="dry run",
                executed_at_utc=now,
            )
        resp = self._sim.post(
            "/admin/remediation/execute",
            json={
                "action_type": request.action_type,
                "target": request.target,
                "parameters": request.parameters,
            },
            headers=bearer(SIMULATOR_TOKEN),
        )
        executed = bool(resp.json()["executed"])
        return ExecutionOutcome(
            succeeded=executed,
            mutated=executed,
            execution_status=(
                RemediationExecutionStatus.SUCCEEDED
                if executed
                else RemediationExecutionStatus.FAILED
            ),
            dry_run=False,
            message=str(resp.json()["message"]),
            executed_at_utc=now,
        )


def test_full_mvp_incident_lifecycle_with_live_simulator(
    make_client: Callable[..., TestClient],
    monkeypatch: pytest.MonkeyPatch,
    webhook_headers: dict[str, str],
    operator_headers: dict[str, str],
    approver_headers: dict[str, str],
) -> None:
    sim = TestClient(create_simulator_app())
    bridge = SimulatorBridge(sim)
    admin = bearer(SIMULATOR_TOKEN)
    sim.post("/admin/scenario/reset", headers=admin)

    monkeypatch.setattr("app.services.incident_service.build_telemetry_adapter", lambda _s: bridge)
    monkeypatch.setattr(
        "app.services.remediation_service.build_telemetry_adapter", lambda _s: bridge
    )
    monkeypatch.setattr(
        "app.services.remediation_service.build_remediation_executor", lambda _s: bridge
    )
    client = make_client(REMEDIATION_DRY_RUN_ONLY="false")

    # 1. inject the fault; 2. Alertmanager-style delivery (several symptoms, one webhook)
    assert sim.post("/admin/scenario/trigger", headers=admin).json()["fault_injected"] is True
    items = [
        {
            "status": "firing",
            "labels": {"alertname": name, "service_id": "order-service", "severity": "CRITICAL"},
            "annotations": {"summary": f"{name} on order-service"},
            "startsAt": (datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
            "fingerprint": f"fp-e2e-{name}",
        }
        for name in ("OrderServiceHigh5xxRate", "PostgresConnectionPoolSaturation")
    ]
    wh = client.post(
        "/api/v1/alerts/webhook",
        json={"version": "4", "status": "firing", "alerts": items},
        headers=webhook_headers,
    )
    assert wh.status_code == 202
    assert wh.json()["incidents_created"] == 1
    incident_id = wh.json()["incident_ids"][0]

    # 3. RCA grounded in simulator telemetry
    lifecycle = client.get(
        f"/api/v1/incidents/{incident_id}/lifecycle", headers=operator_headers
    ).json()
    assert lifecycle["investigation_status"] == "COMPLETED"
    assert lifecycle["approval_status"] == "PENDING_APPROVAL"
    proposal_id = lifecycle["proposals"][0]["proposal_id"]
    report = client.get(f"/api/v1/incidents/{incident_id}/report", headers=operator_headers).json()
    assert "connection-pool saturation" in report["root_cause_summary"]
    assert {f["source"] for f in report["observed_facts"]} >= {
        "simulator_prometheus",
        "simulator_logs",
    }

    # 4. unapproved execution is blocked; 5. human approval; 6. live execution + verification
    blocked = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/execute",
        json={"dry_run": False},
        headers=operator_headers,
    )
    assert blocked.status_code == 403
    assert sim.get("/health").json()["fault_injected"] is True

    client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/decide",
        json={"decision": "APPROVED", "reason": "Confirmed DB connection pool exhaustion."},
        headers=approver_headers,
    )
    executed = client.post(
        f"/api/v1/approvals/proposals/{proposal_id}/execute",
        json={"dry_run": False},
        headers=operator_headers,
    )
    assert executed.status_code == 200
    assert executed.json()["recovered"] is True

    # 7. system healthy again and lifecycle consistent
    assert sim.get("/health").json()["fault_injected"] is False
    final = client.get(
        f"/api/v1/incidents/{incident_id}/lifecycle", headers=operator_headers
    ).json()
    assert final["incident_status"] == "RESOLVED"
    assert final["recovery_verification_status"] == "VERIFIED_RECOVERED"
