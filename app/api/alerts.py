"""FastAPI webhook endpoint for Alertmanager ingestion and correlation."""

import logging
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.security import verify_webhook_credentials
from app.config import Settings, get_settings
from app.db.repository import IncidentRepository
from app.db.session import get_db, get_session_factory
from app.integrations.alertmanager import (
    AlertmanagerWebhookPayload,
    is_alert_stale,
    normalize_alertmanager_item,
)
from app.observability.metrics import ALERTS_INGESTED_TOTAL
from app.services.incident_service import IncidentService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/alerts", tags=["alerts"])
SessionFactoryDep = Annotated[Callable[[], Session], Depends(get_session_factory)]

DbSessionDep = Annotated[Session, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


class WebhookIngestionResponse(BaseModel):
    """Structured summary of processed, correlated, resolved, and skipped webhook alerts."""

    firing_processed: int = 0
    incidents_created: int = 0
    resolved_processed: int = 0
    stale_skipped: int = 0
    incident_ids: list[str] = Field(default_factory=list)
    investigations_scheduled: int = 0


def run_investigation_job(incident_id: str, session_factory: Callable[[], Session]) -> None:
    """Background job: investigate one incident in its own session (never blocks the webhook)."""
    session = session_factory()
    try:
        IncidentService(session=session).run_or_resume_investigation(incident_id)
    except Exception:
        logger.exception("Background investigation crashed for incident %s", incident_id)
    finally:
        session.close()


@router.post(
    "/webhook",
    response_model=WebhookIngestionResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def alertmanager_webhook_endpoint(
    payload: AlertmanagerWebhookPayload,
    background_tasks: BackgroundTasks,
    db: DbSessionDep,
    settings: SettingsDep,
    session_factory: SessionFactoryDep,
    authorization: Annotated[str | None, Header()] = None,
    x_opspilot_webhook_secret: Annotated[str | None, Header()] = None,
) -> WebhookIngestionResponse:
    """Authenticate, persist and correlate alerts quickly; investigate in the background."""
    verify_webhook_credentials(settings, authorization, x_opspilot_webhook_secret)

    inc_service = IncidentService(session=db)
    repo = IncidentRepository(session=db)

    summary = WebhookIngestionResponse()
    seen_incident_ids: list[str] = []
    to_investigate: list[str] = []

    for item in payload.alerts:
        if is_alert_stale(item):
            summary.stale_skipped += 1
            ALERTS_INGESTED_TOTAL.labels(result="stale").inc()
            continue

        try:
            normalized = normalize_alertmanager_item(item)
        except ValueError as exc:
            ALERTS_INGESTED_TOTAL.labels(result="invalid").inc()
            raise HTTPException(
                status_code=422,
                detail=str(exc),
            ) from exc

        if item.status == "resolved":
            incident, matched = repo.record_resolved_alert(normalized)
            ALERTS_INGESTED_TOTAL.labels(result="resolved").inc()
            if matched and incident is not None:
                summary.resolved_processed += 1
                if incident.id not in seen_incident_ids:
                    seen_incident_ids.append(incident.id)
            continue

        incident, created_new = inc_service.ingest(normalized)
        ALERTS_INGESTED_TOTAL.labels(result="firing").inc()
        summary.firing_processed += 1
        if created_new:
            summary.incidents_created += 1
        if incident.id not in seen_incident_ids:
            seen_incident_ids.append(incident.id)
        if incident.investigation_status != "COMPLETED" and incident.id not in to_investigate:
            to_investigate.append(incident.id)

    for incident_id in to_investigate:
        background_tasks.add_task(run_investigation_job, incident_id, session_factory)
    summary.investigations_scheduled = len(to_investigate)
    summary.incident_ids = seen_incident_ids
    return summary
