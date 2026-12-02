"""Incident lifecycle service orchestrating ingestion, investigation, and safe resume."""

import logging
import time

from sqlalchemy.orm import Session

from app.agents.graph import InvestigationGraph
from app.agents.llm import RCASynthesizer, build_synthesizer
from app.agents.state import InvestigationState
from app.config import Settings, get_settings
from app.db.models import Incident, InvestigationStatus, ServiceId, Severity
from app.db.repository import IncidentRepository, NormalizedAlertInput
from app.integrations.telemetry import TelemetryAdapter, build_telemetry_adapter
from app.observability.metrics import INVESTIGATION_SECONDS, INVESTIGATIONS_TOTAL
from app.observability.tracing import create_trace_context, runnable_config_for

logger = logging.getLogger(__name__)


class IncidentService:
    """Application service coordinating incident persistence and LangGraph investigation."""

    def __init__(
        self,
        session: Session,
        telemetry_adapter: TelemetryAdapter | None = None,
        synthesizer: RCASynthesizer | None = None,
        settings: Settings | None = None,
        graph: InvestigationGraph | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._repo = IncidentRepository(session)
        self._adapter = telemetry_adapter or build_telemetry_adapter(self._settings)
        self._synthesizer = (
            synthesizer if synthesizer is not None else build_synthesizer(self._settings)
        )
        self._graph = graph or InvestigationGraph(
            adapter=self._adapter, synthesizer=self._synthesizer
        )

    def ingest(self, alert_in: NormalizedAlertInput) -> tuple[Incident, bool]:
        """Persist an alert and correlate it to an incident without investigating."""
        incident, _alert, created_new = self._repo.ingest_alert(alert_in)
        return incident, created_new

    def ingest_and_investigate(
        self,
        alert_in: NormalizedAlertInput,
        auto_investigate: bool = True,
    ) -> tuple[Incident, bool]:
        """Ingest a normalized alert idempotently and optionally run RCA investigation."""
        incident, created_new = self.ingest(alert_in)
        if auto_investigate and incident.investigation_status != (
            InvestigationStatus.COMPLETED.value
        ):
            incident = self.run_or_resume_investigation(incident.id)
        return incident, created_new

    def run_or_resume_investigation(
        self,
        incident_id: str,
        force_rerun: bool = False,
    ) -> Incident:
        """Execute or safely resume an RCA investigation for an incident.

        * COMPLETED and not forced: returns the durable record untouched.
        * Another run in progress: returns the incident without starting a second run.
        * Previous run FAILED with a live checkpoint: resumes from the last good node.
        """
        incident = self._repo.get_incident_by_id(incident_id)
        if incident is None:
            raise ValueError(f"Incident '{incident_id}' does not exist")

        if (
            incident.investigation_status == InvestigationStatus.COMPLETED.value
            and incident.report is not None
            and not force_rerun
        ):
            return incident

        resume_thread = (
            self._repo.last_failed_thread_id(incident_id)
            if incident.investigation_status == InvestigationStatus.FAILED.value
            else None
        )
        if not self._repo.try_claim_investigation(incident_id):
            logger.info("Investigation already running for incident %s", incident_id)
            refreshed = self._repo.get_incident_by_id(incident_id)
            assert refreshed is not None
            return refreshed

        trace = create_trace_context(
            incident_id=incident.id,
            alert_fingerprint=incident.alert_fingerprint,
            service_id=incident.service_id,
            settings=self._settings,
        )
        started = time.monotonic()
        can_resume = resume_thread is not None and self._graph.has_resumable_checkpoint(
            resume_thread
        )
        thread_id = (
            resume_thread
            if can_resume and resume_thread
            else self._graph.new_thread_id(incident.id)
        )
        run_config = runnable_config_for(trace, thread_id)

        try:
            if can_resume:
                final_state = self._graph.resume(thread_id, run_config)
            else:
                initial_state = InvestigationState(
                    incident_id=incident.id,
                    alert_fingerprint=incident.alert_fingerprint,
                    primary_service=ServiceId(incident.service_id),
                    alert_title=incident.title,
                    severity=Severity(incident.severity),
                    max_steps=self._settings.GRAPH_MAX_STEPS,
                    max_retries=self._settings.GRAPH_MAX_RETRIES,
                )
                final_state = self._graph.invoke(initial_state, thread_id, run_config)
        except Exception as exc:
            logger.exception("Investigation failed for incident %s", incident.id)
            INVESTIGATIONS_TOTAL.labels(status="FAILED").inc()
            self._repo.mark_investigation_failed(incident.id, thread_id, exc.__class__.__name__)
            failed = self._repo.get_incident_by_id(incident.id)
            assert failed is not None
            return failed

        INVESTIGATIONS_TOTAL.labels(status=final_state.investigation_status.value).inc()
        INVESTIGATION_SECONDS.observe(time.monotonic() - started)
        return self._repo.save_investigation_outcome(incident.id, final_state)
