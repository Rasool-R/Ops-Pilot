"""Machine-checkable remediation preconditions.

Grammar (anything else is rejected, never silently ignored):

* ``metric:<metric_name>@<service_id><op><number>`` with op in ``>= <= > <`` - evaluated
  against fresh telemetry immediately before execution.
* ``approval:active`` - satisfied only by the human approval gate (checked separately).
"""

import operator
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

from app.db.models import ServiceId
from app.integrations.telemetry import MetricName, TelemetryAdapter
from app.tools.metrics import query_service_metrics

APPROVAL_ACTIVE = "approval:active"

_METRIC_RE = re.compile(
    r"^metric:(?P<metric>[a-z0-9_]+)@(?P<service>[a-z\-]+)(?P<op>>=|<=|>|<)(?P<value>-?\d+(?:\.\d+)?)$"
)
_OPS: dict[str, Callable[[float, float], bool]] = {
    ">=": operator.ge,
    "<=": operator.le,
    ">": operator.gt,
    "<": operator.lt,
}


@dataclass(frozen=True)
class MetricPrecondition:
    """Parsed numeric metric precondition."""

    metric: MetricName
    service: ServiceId
    op: str
    threshold: float

    def render(self) -> str:
        """Return the canonical string form."""
        return f"metric:{self.metric.value}@{self.service.value}{self.op}{self.threshold:g}"


def metric_precondition(metric: MetricName, service: ServiceId, op: str, threshold: float) -> str:
    """Build a canonical metric precondition string."""
    return MetricPrecondition(metric, service, op, threshold).render()


def parse_precondition(text: str) -> MetricPrecondition | str | None:
    """Parse a precondition; returns a MetricPrecondition, APPROVAL_ACTIVE, or None if invalid."""
    candidate = text.strip()
    if candidate == APPROVAL_ACTIVE:
        return APPROVAL_ACTIVE
    match = _METRIC_RE.match(candidate)
    if match is None:
        return None
    try:
        return MetricPrecondition(
            metric=MetricName(match["metric"]),
            service=ServiceId(match["service"]),
            op=match["op"],
            threshold=float(match["value"]),
        )
    except ValueError:
        return None


class PreconditionResult(BaseModel):
    """Outcome of evaluating a single precondition."""

    precondition: str
    satisfied: bool
    observed_value: float | None = None
    detail: str


class PreconditionReport(BaseModel):
    """Aggregate outcome of precondition evaluation."""

    all_satisfied: bool
    unverifiable: bool = False
    results: list[PreconditionResult]


def evaluate_preconditions(
    preconditions: list[str],
    adapter: TelemetryAdapter,
    now_utc: datetime | None = None,
) -> PreconditionReport:
    """Evaluate every metric precondition against fresh telemetry (fail closed on no data)."""
    end = now_utc or datetime.now(UTC)
    start = end - timedelta(minutes=5)
    results: list[PreconditionResult] = []
    unverifiable = False

    for raw in preconditions:
        parsed = parse_precondition(raw)
        if parsed is None:
            results.append(
                PreconditionResult(
                    precondition=raw, satisfied=False, detail="Unparseable precondition."
                )
            )
            unverifiable = True
            continue
        if isinstance(parsed, str):  # approval:active is enforced by the approval gate
            results.append(
                PreconditionResult(
                    precondition=raw, satisfied=True, detail="Enforced by the approval gate."
                )
            )
            continue

        resp = query_service_metrics(
            service_id=parsed.service,
            metric_name=parsed.metric,
            start_time_utc=start,
            end_time_utc=end,
            limit=1,
            adapter=adapter,
        )
        if resp.error is not None or not resp.series:
            unverifiable = True
            code = resp.error.error_code if resp.error else "NO_DATA"
            results.append(
                PreconditionResult(
                    precondition=raw,
                    satisfied=False,
                    detail=f"Telemetry unavailable ({code}); precondition cannot be verified.",
                )
            )
            continue

        observed = resp.series[-1].value
        ok = _OPS[parsed.op](observed, parsed.threshold)
        results.append(
            PreconditionResult(
                precondition=raw,
                satisfied=ok,
                observed_value=observed,
                detail=f"observed {observed:g} {parsed.op} {parsed.threshold:g} -> {ok}",
            )
        )

    return PreconditionReport(
        all_satisfied=all(r.satisfied for r in results),
        unverifiable=unverifiable,
        results=results,
    )
