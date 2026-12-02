"""Machine-checkable preconditions and fresh-telemetry recovery verification."""

from datetime import UTC, datetime, timedelta

from app.db.models import RecoveryVerificationStatus, ServiceId
from app.integrations.telemetry import MetricName, MockEnvironment, MockTelemetryAdapter
from app.policies.preconditions import (
    MetricPrecondition,
    evaluate_preconditions,
    metric_precondition,
    parse_precondition,
)
from app.tools.remediation import verify_recovery_with_fresh_telemetry
from tests.helpers import HEALTHY, FixedTimestampAdapter, ScriptedTelemetryAdapter, faulted_metrics

CONNS = metric_precondition(MetricName.PG_ACTIVE_CONNECTIONS, ServiceId.POSTGRES, ">=", 95)


def test_precondition_grammar_roundtrips_and_rejects_free_text() -> None:
    """Only the documented grammar is accepted; anything else is unevaluable."""
    parsed = parse_precondition(CONNS)
    assert isinstance(parsed, MetricPrecondition)
    assert parsed.render() == CONNS
    assert parse_precondition("approval:active") == "approval:active"
    assert parse_precondition("Verify pool is saturated") is None
    assert parse_precondition("metric:unknown_metric@postgres>=1") is None
    assert parse_precondition("metric:pg_pool_wait_time_ms@nowhere>=1") is None


def test_preconditions_are_evaluated_against_live_telemetry() -> None:
    """The same precondition passes under fault and fails once the system is healthy."""
    env = MockEnvironment(fault_injected=True)
    adapter = MockTelemetryAdapter(environment=env)
    assert evaluate_preconditions([CONNS, "approval:active"], adapter).all_satisfied is True
    env.clear_fault()
    report = evaluate_preconditions([CONNS], adapter)
    assert report.all_satisfied is False
    assert report.unverifiable is False
    assert report.results[0].observed_value is not None


def test_unavailable_telemetry_fails_closed_as_unverifiable() -> None:
    """No data means the precondition cannot be proven, so execution is blocked."""
    report = evaluate_preconditions([CONNS], ScriptedTelemetryAdapter({}))
    assert report.all_satisfied is False
    assert report.unverifiable is True


def _verify(adapter: ScriptedTelemetryAdapter, **kwargs: object):  # type: ignore[no-untyped-def]
    defaults: dict[str, object] = {
        "service_id": ServiceId.ORDER_SERVICE,
        "adapter": adapter,
        "executed_at_utc": datetime.now(UTC) - timedelta(seconds=1),
        "pool_target": ServiceId.ORDER_SERVICE,
        "samples": 2,
        "interval_seconds": 0.0,
        "sleep": lambda _s: None,
    }
    defaults.update(kwargs)
    return verify_recovery_with_fresh_telemetry(**defaults)  # type: ignore[arg-type]


def test_verification_succeeds_only_with_fresh_distinct_healthy_samples() -> None:
    """Healthy, fresh, strictly-newer samples verify recovery."""
    adapter = FixedTimestampAdapter(HEALTHY, age=timedelta(0))
    result = _verify(adapter)
    assert result.recovered is True
    assert result.verification_status == RecoveryVerificationStatus.VERIFIED_RECOVERED
    assert result.samples_evaluated == 2


def test_verification_rejects_data_older_than_the_remediation() -> None:
    """Pre-remediation datapoints can never prove recovery (even if they look healthy)."""
    adapter = FixedTimestampAdapter(HEALTHY, age=timedelta(minutes=2))
    result = _verify(adapter)
    assert result.recovered is False
    assert result.verification_status == RecoveryVerificationStatus.ESCALATED
    assert "poll budget" in result.summary


def test_verification_counts_distinct_scrapes_not_repeated_reads() -> None:
    """The same datapoint read repeatedly is a single confirmation, not N."""

    class _Frozen(ScriptedTelemetryAdapter):
        def __init__(self) -> None:
            super().__init__(HEALTHY)
            self.ts = datetime.now(UTC)

        def query_metrics(self, req):  # type: ignore[no-untyped-def]
            resp = super().query_metrics(req)
            if resp.series:
                resp.series[0].timestamp_utc = self.ts
            return resp

    result = _verify(_Frozen(), samples=3)
    assert result.recovered is False
    assert result.samples_evaluated == 1


def test_verification_escalates_immediately_on_a_breaching_fresh_sample() -> None:
    """Fresh telemetry that still breaches thresholds escalates (never RESOLVED)."""
    result = _verify(FixedTimestampAdapter(faulted_metrics(), age=timedelta(0)))
    assert result.recovered is False
    assert result.verification_status == RecoveryVerificationStatus.ESCALATED
    assert "breaches" in result.summary


def test_verification_escalates_when_a_metric_is_missing() -> None:
    """A missing series is not "0 errors"; recovery is unverifiable and escalates."""
    metrics = dict(HEALTHY)
    del metrics[(ServiceId.POSTGRES, MetricName.PG_ACTIVE_CONNECTIONS)]
    result = _verify(FixedTimestampAdapter(metrics, age=timedelta(0)))
    assert result.recovered is False
    assert "NO_DATA" in result.summary
