"""Disposable e-commerce simulator: scenario lifecycle and admin protection."""

import pytest
from fastapi.testclient import TestClient

from app.simulator.service import create_simulator_app
from tests.conftest import SIMULATOR_TOKEN, bearer

ADMIN = bearer(SIMULATOR_TOKEN)


@pytest.fixture()
def sim() -> TestClient:
    client = TestClient(create_simulator_app())
    client.post("/admin/scenario/reset", headers=ADMIN)
    return client


def test_simulator_healthy_baseline_and_metrics(sim: TestClient) -> None:
    body = sim.get("/metrics").text
    assert 'http_requests_5xx_rate{service="order-service"} 0.001' in body
    assert 'pg_pool_wait_time_ms{service="order-service"} 4.0' in body


def test_fault_exposes_symptoms_without_leaking_ground_truth(sim: TestClient) -> None:
    assert sim.post("/admin/scenario/trigger", headers=ADMIN).json()["fault_injected"] is True
    metrics = sim.get("/metrics").text
    assert 'http_requests_5xx_rate{service="order-service"} 0.24' in metrics
    assert 'pg_stat_activity_active_connections{service="postgres"} 100.0' in metrics
    assert "root_cause" not in metrics.lower()
    assert "ground_truth" not in metrics.lower()
    logs = sim.get("/telemetry/logs", params={"service_id": "order-service"}).json()
    assert logs["count"] >= 1
    assert "QueuePool limit" in str(logs["logs"])


def test_remediation_restores_healthy_telemetry(sim: TestClient) -> None:
    sim.post("/admin/scenario/trigger", headers=ADMIN)
    resp = sim.post(
        "/admin/remediation/execute",
        json={
            "action_type": "reset_db_connection_pool",
            "target": "order-service",
            "parameters": {},
        },
        headers=ADMIN,
    )
    assert resp.status_code == 200
    assert resp.json()["executed"] is True
    assert 'http_requests_5xx_rate{service="order-service"} 0.001' in sim.get("/metrics").text


@pytest.mark.parametrize(
    "path",
    ["/admin/scenario/trigger", "/admin/scenario/reset", "/admin/remediation/execute"],
)
def test_admin_endpoints_require_the_admin_token(
    sim: TestClient, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"action_type": "reset_db_connection_pool", "target": "order-service", "parameters": {}}
    assert sim.post(path, json=body).status_code == 401
    assert sim.post(path, json=body, headers=bearer("wrong")).status_code == 401
    assert sim.get("/metrics").status_code == 200  # telemetry stays readable

    from app.config import get_settings

    monkeypatch.setenv("SIMULATOR_ADMIN_TOKEN", "unconfigured")
    get_settings.cache_clear()
    assert sim.post(path, json=body, headers=ADMIN).status_code == 503  # fail-closed
