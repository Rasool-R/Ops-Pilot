"""Prometheus metrics exposing OpsPilot's own health (separate from the monitored system)."""

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

REGISTRY = CollectorRegistry()

ALERTS_INGESTED_TOTAL = Counter(
    "opspilot_alerts_ingested_total",
    "Alerts processed by the webhook/ingest endpoints.",
    ["result"],
    registry=REGISTRY,
)
INVESTIGATIONS_TOTAL = Counter(
    "opspilot_investigations_total",
    "Investigation runs by terminal status.",
    ["status"],
    registry=REGISTRY,
)
INVESTIGATION_SECONDS = Histogram(
    "opspilot_investigation_duration_seconds",
    "Wall-clock duration of investigation runs.",
    registry=REGISTRY,
)
APPROVALS_TOTAL = Counter(
    "opspilot_approvals_total",
    "Human approval decisions.",
    ["decision"],
    registry=REGISTRY,
)
REMEDIATION_EXECUTIONS_TOTAL = Counter(
    "opspilot_remediation_executions_total",
    "Remediation executions by outcome.",
    ["status", "dry_run"],
    registry=REGISTRY,
)
REMEDIATION_BLOCKED_TOTAL = Counter(
    "opspilot_remediation_blocked_total",
    "Remediation executions rejected by policy, approval or preconditions.",
    ["violation_code"],
    registry=REGISTRY,
)


def render_metrics() -> bytes:
    """Return metrics in the Prometheus text exposition format."""
    return generate_latest(REGISTRY)
