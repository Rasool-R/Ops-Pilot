"""Scripted telemetry adapter used by the evaluation suite and tests.

Values are *inputs to a scenario*; the agent never sees scenario labels or this module.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from app.clock import strict_utc_now
from app.db.models import ServiceId
from app.integrations.telemetry import (
    METRIC_UNITS,
    DataPoint,
    LogEntry,
    LogQueryRequest,
    LogQueryResponse,
    MetricName,
    StructuredTelemetryError,
    TelemetryQueryRequest,
    TelemetryQueryResponse,
)

HEALTHY: dict[tuple[ServiceId, MetricName], float] = {
    (ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE): 0.001,
    (ServiceId.ORDER_SERVICE, MetricName.HTTP_LATENCY_P95): 120.0,
    (ServiceId.ORDER_SERVICE, MetricName.PG_POOL_WAIT_TIME_MS): 4.0,
    (ServiceId.PAYMENT_SERVICE, MetricName.HTTP_5XX_RATE): 0.001,
    (ServiceId.INVENTORY_SERVICE, MetricName.HTTP_5XX_RATE): 0.001,
    (ServiceId.POSTGRES, MetricName.PG_ACTIVE_CONNECTIONS): 26.0,
}


class ScriptedTelemetryAdapter:
    """Telemetry adapter returning scripted values; missing keys yield NO_DATA errors."""

    def __init__(
        self,
        metrics: Mapping[tuple[ServiceId, MetricName], float] | None = None,
        logs: Mapping[ServiceId, list[tuple[str, str]]] | None = None,
    ) -> None:
        self.metrics = dict(metrics or {})
        self.logs = dict(logs or {})
        self.metric_calls: list[tuple[ServiceId, MetricName]] = []

    def query_metrics(self, req: TelemetryQueryRequest) -> TelemetryQueryResponse:
        """Return the scripted value or a NO_DATA error."""
        self.metric_calls.append((req.service_id, req.metric_name))
        key = (req.service_id, req.metric_name)
        now = strict_utc_now()
        if key not in self.metrics:
            return TelemetryQueryResponse(
                source="scripted",
                service_id=req.service_id,
                metric_name=req.metric_name,
                unit=METRIC_UNITS[req.metric_name],
                collected_at_utc=now,
                error=StructuredTelemetryError(
                    error_code="NO_DATA", message="scripted: no data", retryable=False
                ),
            )
        return TelemetryQueryResponse(
            source="scripted",
            service_id=req.service_id,
            metric_name=req.metric_name,
            unit=METRIC_UNITS[req.metric_name],
            collected_at_utc=now,
            series=[DataPoint(timestamp_utc=now, value=self.metrics[key])],
        )

    def query_logs(self, req: LogQueryRequest) -> LogQueryResponse:
        """Return scripted log lines for the service."""
        now = datetime.now(UTC)
        entries = [
            LogEntry(timestamp_utc=now, level=level, service=req.service_id.value, message=msg)
            for level, msg in self.logs.get(req.service_id, [])
        ]
        return LogQueryResponse(
            source="scripted_logs",
            service_id=req.service_id,
            collected_at_utc=now,
            logs=entries,
        )


class FixedTimestampAdapter(ScriptedTelemetryAdapter):
    """Adapter whose datapoints carry caller-controlled timestamps (for freshness tests)."""

    def __init__(self, metrics: Mapping[tuple[ServiceId, MetricName], float], age: timedelta):
        super().__init__(metrics)
        self.age = age
        self.advance = timedelta(0)

    def query_metrics(self, req: TelemetryQueryRequest) -> TelemetryQueryResponse:
        """Stamp the datapoint `age` in the past, optionally advancing on every call."""
        resp = super().query_metrics(req)
        if resp.series:
            resp.series[0].timestamp_utc = datetime.now(UTC) - self.age + self.advance
            self.advance += timedelta(milliseconds=50)
        return resp


def faulted_metrics() -> dict[tuple[ServiceId, MetricName], float]:
    """Scripted metric values equivalent to the pool-exhaustion symptoms."""
    values = dict(HEALTHY)
    values[(ServiceId.ORDER_SERVICE, MetricName.HTTP_5XX_RATE)] = 0.24
    values[(ServiceId.ORDER_SERVICE, MetricName.HTTP_LATENCY_P95)] = 2400.0
    values[(ServiceId.ORDER_SERVICE, MetricName.PG_POOL_WAIT_TIME_MS)] = 4800.0
    values[(ServiceId.POSTGRES, MetricName.PG_ACTIVE_CONNECTIONS)] = 100.0
    return values
