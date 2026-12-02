"""Prometheus / Alertmanager configuration conforms to the telemetry contracts."""

from pathlib import Path
from typing import Any

import yaml

from app.db.models import ServiceId
from app.integrations.telemetry import MetricName

MONITORING = Path(__file__).resolve().parents[2] / "monitoring"


def _load(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((MONITORING / name).read_text(encoding="utf-8"))
    return loaded


def test_prometheus_scrapes_simulator_and_opspilot_metrics_endpoint() -> None:
    cfg = _load("prometheus.yaml")
    jobs = {j["job_name"]: j for j in cfg["scrape_configs"]}
    assert jobs["opspilot-app"]["metrics_path"] == "/metrics"  # not the JSON health endpoint
    assert jobs["opspilot-app"]["static_configs"][0]["targets"] == ["opspilot-app:8000"]
    assert jobs["ecomm-simulator"]["static_configs"][0]["targets"] == ["ecomm-simulator:8001"]
    assert cfg["rule_files"] == ["/etc/prometheus/alert_rules.yaml"]
    assert "alertmanager:9093" in str(cfg["alerting"])


def test_alert_rules_use_contract_metrics_and_join_with_explicit_matching() -> None:
    cfg = _load("alert_rules.yaml")
    rules = {r["alert"]: r for g in cfg["groups"] for r in g["rules"]}
    text = (MONITORING / "alert_rules.yaml").read_text(encoding="utf-8")
    for metric in (
        MetricName.HTTP_5XX_RATE,
        MetricName.HTTP_LATENCY_P95,
        MetricName.PG_ACTIVE_CONNECTIONS,
        MetricName.PG_POOL_WAIT_TIME_MS,
    ):
        assert metric.value in text
    assert ServiceId.POSTGRES.value in text

    pool = rules["PostgresConnectionPoolSaturation"]
    assert " and on()" in " ".join(str(pool["expr"]).split()), "bare `and` never matches"
    # all symptoms of one fault are attributed to the same service so they correlate
    assert {r["labels"]["service_id"] for r in rules.values()} == {"order-service"}


def test_alertmanager_routes_to_authenticated_webhook() -> None:
    cfg = _load("alertmanager.yaml")
    hook = cfg["receivers"][0]["webhook_configs"][0]
    assert hook["url"] == "http://opspilot-app:8000/api/v1/alerts/webhook"
    assert hook["send_resolved"] is True
    assert hook["max_alerts"] == 20
    auth = hook["http_config"]["authorization"]
    assert auth["type"] == "Bearer"
    assert auth["credentials_file"] == "/run/secrets/webhook_token"
    assert cfg["route"]["group_by"] == ["service_id"]


def test_promtool_rule_tests_exist_for_the_regression() -> None:
    cfg = yaml.safe_load((MONITORING / "tests" / "alert_rules_test.yaml").read_text("utf-8"))
    names = [t["name"] for t in cfg["tests"]]
    assert "fault_fires_all_three_alerts_attributed_to_order_service" in names
    assert "healthy_baseline_fires_nothing" in names
