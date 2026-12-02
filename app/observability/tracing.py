"""LangSmith trace correlation and safe observability metadata."""

import os
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from app.config import Settings, get_settings, is_placeholder_secret


def utc_now() -> datetime:
    """Return current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def new_trace_id() -> str:
    """Generate a unique UUID4 string for trace correlation."""
    return str(uuid4())


class TraceContext(BaseModel):
    """Correlated trace metadata linking LangSmith runs to OpsPilot incidents."""

    trace_id: str = Field(default_factory=new_trace_id)
    incident_id: str
    alert_fingerprint: str
    service_id: str
    project_name: str
    environment: str
    tracing_enabled: bool
    started_at_utc: datetime = Field(default_factory=utc_now)
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, str | int | bool] = Field(default_factory=dict)


def is_langsmith_configured(settings: Settings) -> bool:
    """Return True only when tracing is enabled and a real (non-placeholder) key is present."""
    return settings.LANGCHAIN_TRACING_V2 and not is_placeholder_secret(
        settings.LANGCHAIN_API_KEY.get_secret_value()
    )


def configure_langsmith(settings: Settings | None = None) -> bool:
    """Export LangSmith settings to the process environment so LangChain/LangGraph trace runs.

    pydantic-settings does not populate ``os.environ``; without this the tracing flags never
    reach the LangSmith client. Returns True when tracing was enabled.
    """
    cfg = settings or get_settings()
    if not is_langsmith_configured(cfg):
        os.environ["LANGCHAIN_TRACING_V2"] = "false"
        os.environ["LANGSMITH_TRACING"] = "false"
        return False
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGCHAIN_API_KEY"] = cfg.LANGCHAIN_API_KEY.get_secret_value()
    os.environ["LANGSMITH_API_KEY"] = cfg.LANGCHAIN_API_KEY.get_secret_value()
    os.environ["LANGCHAIN_ENDPOINT"] = cfg.LANGCHAIN_ENDPOINT
    os.environ["LANGSMITH_ENDPOINT"] = cfg.LANGCHAIN_ENDPOINT
    os.environ["LANGCHAIN_PROJECT"] = cfg.LANGCHAIN_PROJECT
    os.environ["LANGSMITH_PROJECT"] = cfg.LANGCHAIN_PROJECT
    return True


def runnable_config_for(ctx: TraceContext, thread_id: str) -> dict[str, Any]:
    """Build a LangGraph RunnableConfig carrying correlation tags/metadata (no secrets)."""
    return {
        "run_name": "opspilot-investigation",
        "tags": list(ctx.tags),
        "metadata": {**ctx.metadata, "trace_id": ctx.trace_id},
        "configurable": {"thread_id": thread_id},
    }


def create_trace_context(
    incident_id: str,
    alert_fingerprint: str,
    service_id: str,
    step_limit: int | None = None,
    settings: Settings | None = None,
) -> TraceContext:
    """Build a safe, secret-free trace context correlated to an incident lifecycle."""
    cfg = settings or get_settings()
    is_configured = is_langsmith_configured(cfg)
    bound_steps = step_limit if step_limit is not None else cfg.GRAPH_MAX_STEPS

    return TraceContext(
        incident_id=incident_id,
        alert_fingerprint=alert_fingerprint,
        service_id=service_id,
        project_name=cfg.LANGCHAIN_PROJECT,
        environment=cfg.APP_ENV,
        tracing_enabled=is_configured,
        tags=[
            f"env:{cfg.APP_ENV}",
            f"service:{service_id}",
            "component:investigation_graph",
        ],
        metadata={
            "incident_id": incident_id,
            "alert_fingerprint": alert_fingerprint,
            "service_id": service_id,
            "graph_max_steps": bound_steps,
            "use_mock_telemetry": cfg.USE_MOCK_TELEMETRY,
        },
    )
