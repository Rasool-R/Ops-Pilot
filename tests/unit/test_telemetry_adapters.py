"""Prometheus / log-backend / simulator adapters: real parsing, no-data semantics, bounds."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db.models import ServiceId
from app.integrations.telemetry import (
    CompositeTelemetryAdapter,
    HttpLogBackendAdapter,
    LogQueryRequest,
    MetricName,
    MockTelemetryAdapter,
    PrometheusTelemetryAdapter,
    SimulatorHttpTelemetryAdapter,
    TelemetryQueryRequest,
    build_telemetry_adapter,
)

Handler = Callable[[httpx.Request], httpx.Response]
_REAL_CLIENT = httpx.Client


def _patch_httpx(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(*_a: Any, **kw: Any) -> httpx.Client:
        kw["transport"] = httpx.MockTransport(wrapped)
        return _REAL_CLIENT(**kw)

    monkeypatch.setattr("app.integrations.telemetry.httpx.Client", factory)
    return seen


def _req(
    service: ServiceId = ServiceId.ORDER_SERVICE,
    metric: MetricName = MetricName.HTTP_5XX_RATE,
) -> TelemetryQueryRequest:
    end = datetime.now(UTC)
    return TelemetryQueryRequest(
        service_id=service,
        metric_name=metric,
        start_time_utc=end - timedelta(minutes=5),
        end_time_utc=end,
        step_seconds=15,
        limit=5,
    )


def test_prometheus_adapter_returns_raw_samples_with_real_scrape_timestamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The adapter must use a range-vector instant query so timestamps are scrape times."""
    scrape = datetime.now(UTC).timestamp() - 7

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {
                            "metric": {"service": "order-service"},
                            "values": [
                                [scrape - 10, "0.24"],
                                [scrape, "0.25"],
                                [scrape + 1, "NaN"],
                            ],
                        }
                    ],
                },
            },
        )

    seen = _patch_httpx(monkeypatch, handler)
    resp = PrometheusTelemetryAdapter(base_url="http://prom:9090").query_metrics(_req())

    assert resp.error is None
    assert [p.value for p in resp.series] == [0.24, 0.25]  # NaN dropped
    assert resp.series[-1].timestamp_utc == datetime.fromtimestamp(scrape, UTC)
    url = seen[0].url
    assert url.path == "/api/v1/query"
    query = url.params["query"]
    assert query.startswith('http_requests_5xx_rate{service="order-service"}[')
    assert query.endswith("s]")


@pytest.mark.parametrize(
    ("response", "code", "retryable"),
    [
        (httpx.Response(200, json={"status": "success", "data": {"result": []}}), "NO_DATA", False),
        (httpx.Response(200, json={"status": "error"}), "PROMETHEUS_QUERY_ERROR", False),
        (httpx.Response(503), "PROMETHEUS_UNAVAILABLE", True),
        (
            httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"result": [{"values": [[1, "NaN"], [2, "+Inf"]]}]},
                },
            ),
            "NO_DATA",
            False,
        ),
    ],
)
def test_prometheus_adapter_never_turns_missing_data_into_a_value(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response, code: str, retryable: bool
) -> None:
    """Missing/empty/invalid series are structured errors, never 0.0 ("healthy")."""
    _patch_httpx(monkeypatch, lambda _r: response)
    resp = PrometheusTelemetryAdapter(base_url="http://prom:9090").query_metrics(_req())
    assert resp.series == []
    assert resp.error is not None
    assert resp.error.error_code == code
    assert resp.error.retryable is retryable


def test_prometheus_adapter_rejects_oversized_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Responses beyond TELEMETRY_MAX_PAYLOAD_BYTES are refused."""
    big = {"status": "success", "data": {"result": [{"values": [[1, "1"]] * 5000}]}}
    _patch_httpx(monkeypatch, lambda _r: httpx.Response(200, json=big))
    adapter = PrometheusTelemetryAdapter(
        base_url="http://prom:9090", settings=Settings(TELEMETRY_MAX_PAYLOAD_BYTES=1024)
    )
    resp = adapter.query_metrics(_req())
    assert resp.error is not None
    assert resp.error.error_code == "PAYLOAD_TOO_LARGE"


def test_simulator_metrics_adapter_reports_missing_series_as_no_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A metric absent from /metrics must be NO_DATA (the old code reported 0.0)."""
    body = 'http_requests_5xx_rate{service="order-service"} 0.24\n'
    _patch_httpx(monkeypatch, lambda _r: httpx.Response(200, text=body))
    adapter = SimulatorHttpTelemetryAdapter(base_url="http://sim:8001")

    found = adapter.query_metrics(_req())
    assert found.error is None
    assert found.series[0].value == 0.24

    missing = adapter.query_metrics(_req(ServiceId.POSTGRES, MetricName.PG_ACTIVE_CONNECTIONS))
    assert missing.series == []
    assert missing.error is not None
    assert missing.error.error_code == "NO_DATA"


def test_log_backend_adapter_parses_logs_and_reports_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structured logs are parsed and bounded; transport errors become retryable errors."""
    now = datetime.now(UTC).isoformat()
    payload = {
        "logs": [
            {"timestamp": now, "level": "ERROR", "service": "order-service", "message": f"m{i}"}
            for i in range(30)
        ]
    }
    _patch_httpx(monkeypatch, lambda _r: httpx.Response(200, json=payload))
    adapter = HttpLogBackendAdapter(base_url="http://sim:8001")
    ok = adapter.query_logs(LogQueryRequest(service_id=ServiceId.ORDER_SERVICE, limit=10))
    assert ok.error is None
    assert len(ok.logs) == 10
    assert ok.truncated is True

    _patch_httpx(monkeypatch, lambda _r: httpx.Response(500))
    bad = adapter.query_logs(LogQueryRequest(service_id=ServiceId.ORDER_SERVICE, limit=10))
    assert bad.error is not None
    assert bad.error.retryable is True


def test_factory_selects_backend_from_settings() -> None:
    """USE_MOCK_TELEMETRY now actually decides which adapter is built."""
    assert isinstance(
        build_telemetry_adapter(Settings(USE_MOCK_TELEMETRY=True)), MockTelemetryAdapter
    )
    real = build_telemetry_adapter(Settings(USE_MOCK_TELEMETRY=False))
    assert isinstance(real, CompositeTelemetryAdapter)
