"""Restricted remediation execution adapters and fresh-telemetry recovery verification."""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx
from pydantic import BaseModel

from app.agents.domain import ERROR_RATE_ELEVATED, PG_CONNECTIONS_SATURATED
from app.clock import strict_utc_now
from app.config import Settings, get_settings, is_placeholder_secret
from app.db.models import RecoveryVerificationStatus, RemediationExecutionStatus, ServiceId
from app.integrations.telemetry import (
    MetricName,
    MockEnvironment,
    TelemetryAdapter,
    get_mock_environment,
)
from app.policies.remediation_policy import ActionRequest
from app.tools.metrics import query_service_metrics

POOL_WAIT_RECOVERED_MS = 100.0


class ExecutionOutcome(BaseModel):
    """Structured result of executing a restricted remediation action."""

    succeeded: bool
    mutated: bool = False
    execution_status: RemediationExecutionStatus
    dry_run: bool
    message: str
    executed_at_utc: datetime


class FreshVerificationOutcome(BaseModel):
    """Result of verifying service recovery against fresh post-execution telemetry."""

    recovered: bool
    verification_status: RecoveryVerificationStatus
    observed_5xx_rate: float | None = None
    observed_pool_wait_ms: float | None = None
    samples_evaluated: int = 0
    summary: str


class RemediationExecutor(Protocol):
    """Protocol for executing allowlisted actions in a disposable or dry-run target."""

    def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
        """Execute an authorized remediation request."""
        ...


def _dry_run_outcome(request: ActionRequest, now: datetime) -> ExecutionOutcome:
    return ExecutionOutcome(
        succeeded=True,
        mutated=False,
        execution_status=RemediationExecutionStatus.DRY_RUN_COMPLETED,
        dry_run=True,
        message=(
            f"[DRY-RUN] Validated '{request.action_type}' on '{request.target}'; no state mutated."
        ),
        executed_at_utc=now,
    )


class MockRemediationExecutor:
    """Deterministic executor for tests and local demos; clears the mock fault only when live."""

    def __init__(
        self,
        simulate_execution_failure: bool = False,
        environment: MockEnvironment | None = None,
    ) -> None:
        self.simulate_execution_failure = simulate_execution_failure
        self._environment = environment

    def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
        """Simulate restricted execution outcome without external network calls."""
        now = datetime.now(UTC)
        if dry_run:
            return _dry_run_outcome(request, now)
        if self.simulate_execution_failure:
            return ExecutionOutcome(
                succeeded=False,
                execution_status=RemediationExecutionStatus.FAILED,
                dry_run=False,
                message=(
                    f"Simulated execution failure for '{request.action_type}' "
                    f"on '{request.target}'."
                ),
                executed_at_utc=now,
            )
        if self._environment is not None:
            self._environment.clear_fault()
        return ExecutionOutcome(
            succeeded=True,
            mutated=True,
            execution_status=RemediationExecutionStatus.SUCCEEDED,
            dry_run=False,
            message=(
                f"[DISPOSABLE-ENV] Executed '{request.action_type}' on '{request.target}' "
                f"with idempotency_key='{request.idempotency_key}'."
            ),
            executed_at_utc=now,
        )


class SimulatorHttpRemediationExecutor:
    """HTTP executor invoking the disposable e-commerce simulator remediation endpoint."""

    def __init__(self, base_url: str | None = None, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.base_url = (base_url or self.settings.SIMULATOR_BASE_URL).rstrip("/")

    def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
        """Execute remediation against the disposable simulator or return a dry-run result."""
        now = datetime.now(UTC)
        if dry_run:
            return _dry_run_outcome(request, now)

        token = self.settings.SIMULATOR_ADMIN_TOKEN.get_secret_value()
        if is_placeholder_secret(token):
            return ExecutionOutcome(
                succeeded=False,
                execution_status=RemediationExecutionStatus.FAILED,
                dry_run=False,
                message="Simulator admin token is not configured; refusing to execute.",
                executed_at_utc=now,
            )
        try:
            with httpx.Client(timeout=self.settings.TELEMETRY_TIMEOUT_SECONDS) as client:
                resp = client.post(
                    f"{self.base_url}/admin/remediation/execute",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "action_type": request.action_type,
                        "target": request.target,
                        "parameters": request.parameters,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return ExecutionOutcome(
                succeeded=False,
                execution_status=RemediationExecutionStatus.FAILED,
                dry_run=False,
                message=f"Simulator remediation call failed: {exc.__class__.__name__}",
                executed_at_utc=now,
            )

        executed = bool(payload.get("executed", False))
        return ExecutionOutcome(
            succeeded=executed,
            mutated=executed,
            execution_status=(
                RemediationExecutionStatus.SUCCEEDED
                if executed
                else RemediationExecutionStatus.FAILED
            ),
            dry_run=False,
            message=str(payload.get("message", "Simulator reported no execution.")),
            executed_at_utc=now,
        )


def build_remediation_executor(settings: Settings | None = None) -> RemediationExecutor:
    """Select the executor from configuration."""
    cfg = settings or get_settings()
    if cfg.REMEDIATION_EXECUTOR == "simulator":
        return SimulatorHttpRemediationExecutor(settings=cfg)
    return MockRemediationExecutor(environment=get_mock_environment())


def _escalated(
    summary: str, samples: int = 0, **observed: float | None
) -> FreshVerificationOutcome:
    return FreshVerificationOutcome(
        recovered=False,
        verification_status=RecoveryVerificationStatus.ESCALATED,
        observed_5xx_rate=observed.get("five_xx"),
        observed_pool_wait_ms=observed.get("pool_wait"),
        samples_evaluated=samples,
        summary=summary,
    )


POLL_BUDGET_FACTOR = 4


def verify_recovery_with_fresh_telemetry(
    service_id: ServiceId,
    adapter: TelemetryAdapter,
    executed_at_utc: datetime | None = None,
    pool_target: ServiceId | None = None,
    samples: int = 1,
    interval_seconds: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> FreshVerificationOutcome:
    """Verify recovery from fresh telemetry; every counted sample must be fresh and healthy.

    * A sample is *fresh* when no datapoint is older than the moment the remediation finished
      (``executed_at_utc``, no tolerance), so pre-remediation data can never prove recovery. On
      clock skew the check fails safe (escalates) rather than accepting an old value.
    * Counted samples must come from *distinct* scrapes (strictly newer timestamps), so one
      datapoint read N times is not N confirmations.
    * Missing, stale or failed telemetry is retried within a bounded poll budget and otherwise
      escalates; it is never interpreted as "healthy".
    * Any fresh sample that breaches a threshold escalates immediately.
    """
    needed = max(1, samples)
    max_polls = needed * POLL_BUDGET_FACTOR
    pool_service = pool_target or service_id
    freshness_floor = executed_at_utc  # strict: nothing sampled before completion may count
    last_5xx: float | None = None
    last_wait: float | None = None
    last_counted_ts: datetime | None = None
    counted = 0
    not_ready_reason = "no fresh datapoint arrived"

    for poll in range(max_polls):
        if poll > 0 and interval_seconds > 0:
            sleep(interval_seconds)
        end_time = strict_utc_now()
        start_time = end_time - timedelta(minutes=5)

        readings: dict[str, float] = {}
        timestamps: dict[str, datetime] = {}
        problem: str | None = None
        for key, svc, metric in (
            ("five_xx", service_id, MetricName.HTTP_5XX_RATE),
            ("pool_wait", pool_service, MetricName.PG_POOL_WAIT_TIME_MS),
            ("pg_conns", ServiceId.POSTGRES, MetricName.PG_ACTIVE_CONNECTIONS),
        ):
            resp = query_service_metrics(
                service_id=svc,
                metric_name=metric,
                start_time_utc=start_time,
                end_time_utc=end_time,
                limit=1,
                adapter=adapter,
            )
            if resp.error is not None or not resp.series:
                code = resp.error.error_code if resp.error else "NO_DATA"
                problem = f"{metric.value} on {svc.value} unavailable ({code})"
                break
            point = resp.series[-1]
            if freshness_floor is not None and point.timestamp_utc < freshness_floor:
                problem = f"{metric.value} on {svc.value} still predates the remediation"
                break
            readings[key] = point.value
            timestamps[key] = point.timestamp_utc
        if problem is not None:
            not_ready_reason = problem
            continue

        newest = max(timestamps.values())
        if last_counted_ts is not None and newest <= last_counted_ts:
            not_ready_reason = "no newer scrape than the previous sample yet"
            continue

        last_5xx, last_wait = readings["five_xx"], readings["pool_wait"]
        if (
            readings["five_xx"] >= ERROR_RATE_ELEVATED
            or readings["pool_wait"] >= POOL_WAIT_RECOVERED_MS
            or readings["pg_conns"] >= PG_CONNECTIONS_SATURATED
        ):
            return _escalated(
                "Post-remediation telemetry still breaches thresholds "
                f"(5xx_rate={readings['five_xx']}, pg_pool_wait_time_ms={readings['pool_wait']}ms, "
                f"pg_active_connections={readings['pg_conns']}). Escalating for manual "
                "intervention.",
                counted + 1,
                five_xx=last_5xx,
                pool_wait=last_wait,
            )
        counted += 1
        last_counted_ts = newest
        if counted >= needed:
            return FreshVerificationOutcome(
                recovered=True,
                verification_status=RecoveryVerificationStatus.VERIFIED_RECOVERED,
                observed_5xx_rate=last_5xx,
                observed_pool_wait_ms=last_wait,
                samples_evaluated=counted,
                summary=(
                    f"Recovery verified over {counted} fresh, distinct sample(s): "
                    f"5xx_rate={last_5xx} (<{ERROR_RATE_ELEVATED}), "
                    f"pg_pool_wait_time_ms={last_wait}ms (<{POOL_WAIT_RECOVERED_MS:g}ms), "
                    f"postgres connections < {PG_CONNECTIONS_SATURATED:g}."
                ),
            )

    return _escalated(
        f"Recovery could not be verified within the poll budget ({counted}/{needed} fresh "
        f"samples; last issue: {not_ready_reason}). Escalating to human SRE.",
        counted,
        five_xx=last_5xx,
        pool_wait=last_wait,
    )
