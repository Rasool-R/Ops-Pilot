"""FastAPI application entrypoint for OpsPilot."""

import logging

from fastapi import FastAPI, Response

from app import __version__
from app.api.alerts import router as alerts_router
from app.api.approvals import router as approvals_router
from app.api.health import router as health_router
from app.api.incidents import router as incidents_router
from app.config import get_settings
from app.observability.logging import RedactingJsonFormatter
from app.observability.metrics import render_metrics
from app.observability.tracing import configure_langsmith


def configure_logging(level: str) -> None:
    """Install the secret-redacting JSON formatter on the root logger (idempotent)."""
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(h.formatter, RedactingJsonFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(RedactingJsonFormatter())
        root.handlers = [handler]


def create_app() -> FastAPI:
    """Construct and configure the FastAPI application instance."""
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    configure_langsmith(settings)

    application = FastAPI(
        title=settings.APP_NAME,
        version=__version__,
        description="Stateful Agentic AIOps Platform for RCA and Controlled Remediation",
        docs_url=None if settings.APP_ENV == "production" else "/docs",
        redoc_url=None,
        openapi_url=None if settings.APP_ENV == "production" else "/openapi.json",
    )
    application.include_router(health_router, prefix=settings.API_V1_STR)
    application.include_router(alerts_router, prefix=settings.API_V1_STR)
    application.include_router(incidents_router, prefix=settings.API_V1_STR)
    application.include_router(approvals_router, prefix=settings.API_V1_STR)

    if settings.METRICS_ENABLED:

        @application.get("/metrics", include_in_schema=False)
        def metrics_endpoint() -> Response:
            """Expose OpsPilot's own Prometheus metrics (internal network only)."""
            return Response(content=render_metrics(), media_type="text/plain; version=0.0.4")

    return application


app = create_app()
