"""Service orchestrating human approvals, policy-gated execution, and verification.

Safety properties enforced here:

* approval is bound to the parameters stored on the proposal (no late substitution);
* a decision is only accepted while the proposal is PENDING_APPROVAL or EXPIRED, under a row lock;
* the global ``REMEDIATION_DRY_RUN_ONLY`` switch cannot be bypassed per request;
* preconditions are evaluated against fresh telemetry immediately before execution;
* the execution record is committed (status EXECUTING) *before* the side effect, so a crash can
  never lead to a silent duplicate execution;
* a dry run or failed run never claims recovery; recovery requires fresh, healthy telemetry.
"""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.schemas import RiskLevel
from app.clock import strict_utc_now
from app.config import Settings, get_settings
from app.db.models import (
    ActionExecution,
    ApprovalDecision,
    ApprovalStatus,
    AuditEvent,
    Incident,
    IncidentStatus,
    RecoveryVerificationStatus,
    RemediationExecutionStatus,
    RemediationProposal,
    ServiceId,
    VerificationResult,
)
from app.integrations.telemetry import TelemetryAdapter, build_telemetry_adapter
from app.observability.metrics import (
    APPROVALS_TOTAL,
    REMEDIATION_BLOCKED_TOTAL,
    REMEDIATION_EXECUTIONS_TOTAL,
)
from app.policies.authorization import (
    authorize_execution_preflight,
    validate_human_approver_identity,
)
from app.policies.preconditions import evaluate_preconditions
from app.policies.remediation_policy import ActionRequest
from app.tools.remediation import (
    ExecutionOutcome,
    RemediationExecutor,
    build_remediation_executor,
    verify_recovery_with_fresh_telemetry,
)

MAX_EXECUTION_ATTEMPTS = 3
ACTIVE_STATUSES = (
    IncidentStatus.OPEN.value,
    IncidentStatus.INVESTIGATING.value,
    IncidentStatus.MITIGATING.value,
)


class PermissionDeniedError(Exception):
    """Raised when deterministic policy or authorization checks reject an operation."""

    def __init__(self, violation_code: str, message: str) -> None:
        super().__init__(message)
        self.violation_code = violation_code
        self.message = message


class ConflictError(Exception):
    """Raised when the requested transition conflicts with the current durable state."""

    def __init__(self, conflict_code: str, message: str) -> None:
        super().__init__(message)
        self.conflict_code = conflict_code
        self.message = message


class RemediationService:
    """Application service managing human approvals, execution, and verification."""

    def __init__(
        self,
        session: Session,
        executor: RemediationExecutor | None = None,
        telemetry_adapter: TelemetryAdapter | None = None,
        settings: Settings | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._session = session
        self._settings = settings or get_settings()
        self._executor = executor or build_remediation_executor(self._settings)
        self._telemetry = telemetry_adapter or build_telemetry_adapter(self._settings)
        self._sleep = sleep

    # ------------------------------------------------------------------ helpers
    def _lock_proposal(self, proposal_id: str) -> RemediationProposal:
        proposal = self._session.scalar(
            select(RemediationProposal)
            .where(RemediationProposal.id == proposal_id)
            .with_for_update()
        )
        if proposal is None:
            raise ValueError(f"RemediationProposal '{proposal_id}' not found")
        return proposal

    def _load_incident(self, incident_id: str) -> Incident:
        incident = self._session.scalar(select(Incident).where(Incident.id == incident_id))
        if incident is None:
            raise ValueError(f"Incident '{incident_id}' not found")
        return incident

    def _audit(self, incident_id: str, event_type: str, actor: str, **details: object) -> None:
        self._session.add(
            AuditEvent(
                incident_id=incident_id,
                event_type=event_type,
                actor=actor,
                details_json=dict(details),
            )
        )

    def _reject(
        self,
        incident: Incident,
        proposal: RemediationProposal,
        code: str,
        reason: str,
        mark_expired: bool = False,
    ) -> PermissionDeniedError:
        """Persist the rejection (audit + optional EXPIRED transition) and build the error."""
        if mark_expired:
            proposal.approval_status = ApprovalStatus.EXPIRED.value
            incident.approval_status = ApprovalStatus.EXPIRED.value
        self._audit(
            incident.id,
            "remediation.execution.rejected",
            "policy.authorization_engine",
            proposal_id=proposal.id,
            violation_code=code,
            reason=reason,
        )
        self._session.commit()
        REMEDIATION_BLOCKED_TOTAL.labels(violation_code=code).inc()
        return PermissionDeniedError(code, reason)

    # ---------------------------------------------------------------- approvals
    def record_approval_decision(
        self,
        proposal_id: str,
        approver_id: str,
        decision: Literal["APPROVED", "REJECTED"],
        reason: str,
        expiry_minutes: int | None = None,
    ) -> ApprovalDecision:
        """Record an explicit human approval or rejection for a remediation proposal."""
        proposal = self._lock_proposal(proposal_id)

        valid_human, msg = validate_human_approver_identity(approver_id)
        if not valid_human:
            raise PermissionDeniedError("SELF_AUTHORIZATION_FORBIDDEN", msg)

        incident = self._load_incident(proposal.incident_id)
        if incident.incident_status not in ACTIVE_STATUSES:
            raise ConflictError(
                "INCIDENT_NOT_ACTIVE",
                f"Incident is {incident.incident_status}; decisions are no longer accepted.",
            )
        if proposal.approval_status not in (
            ApprovalStatus.PENDING_APPROVAL.value,
            ApprovalStatus.EXPIRED.value,
        ):
            raise ConflictError(
                "DECISION_ALREADY_RECORDED",
                f"Proposal approval_status is {proposal.approval_status}; a decision cannot be "
                "recorded or changed.",
            )

        now = strict_utc_now()
        ttl_mins = (
            expiry_minutes if expiry_minutes is not None else self._settings.APPROVAL_EXPIRY_MINUTES
        )
        ttl_mins = min(ttl_mins, 240)
        expires_at = now + timedelta(minutes=ttl_mins)

        new_status = (
            ApprovalStatus.APPROVED.value
            if decision == "APPROVED"
            else ApprovalStatus.REJECTED.value
        )
        proposal.approval_status = new_status
        incident.approval_status = new_status
        incident.updated_at_utc = now

        decision_record = ApprovalDecision(
            incident_id=incident.id,
            proposal_id=proposal.id,
            approver_id=approver_id.strip(),
            decision=new_status,
            reason=reason,
            decided_at_utc=now,
            expires_at_utc=expires_at,
        )
        self._session.add(decision_record)
        self._session.flush()
        self._audit(
            incident.id,
            f"remediation.approval.{new_status.lower()}",
            approver_id.strip(),
            proposal_id=proposal.id,
            decision_id=decision_record.id,
            decision=new_status,
            expires_at_utc=expires_at.isoformat(),
            bound_parameters=dict(proposal.parameters_json),
        )
        self._session.commit()
        self._session.refresh(decision_record)
        APPROVALS_TOTAL.labels(decision=new_status).inc()
        return decision_record

    # ---------------------------------------------------------------- execution
    def execute_and_verify_proposal(
        self,
        proposal_id: str,
        dry_run: bool | None = None,
        executed_by: str = "operator",
    ) -> tuple[ActionExecution, VerificationResult]:
        """Revalidate policy/approval/preconditions, execute once, then verify recovery."""
        proposal = self._lock_proposal(proposal_id)
        incident = self._load_incident(proposal.incident_id)

        global_dry_run = self._settings.REMEDIATION_DRY_RUN_ONLY
        if dry_run is False and global_dry_run:
            raise self._reject(
                incident,
                proposal,
                "LIVE_EXECUTION_DISABLED",
                "Live remediation is disabled (REMEDIATION_DRY_RUN_ONLY=true).",
            )
        use_dry_run = True if global_dry_run else (True if dry_run is None else dry_run)
        mode = "dry" if use_dry_run else "live"

        attempts = list(
            self._session.scalars(
                select(ActionExecution)
                .where(
                    ActionExecution.proposal_id == proposal.id,
                    ActionExecution.dry_run == use_dry_run,
                )
                .order_by(ActionExecution.executed_at_utc.asc())
            ).all()
        )
        if attempts:
            latest = attempts[-1]
            if latest.execution_status == RemediationExecutionStatus.EXECUTING.value:
                raise ConflictError(
                    "EXECUTION_INDETERMINATE",
                    "A previous execution is recorded as EXECUTING (possible crash). Reconcile "
                    "the target state manually before retrying; no automatic re-execution.",
                )
            if latest.execution_status != RemediationExecutionStatus.FAILED.value:
                verification = self._session.scalar(
                    select(VerificationResult).where(VerificationResult.execution_id == latest.id)
                )
                if verification is not None:
                    return latest, verification
            if len(attempts) >= MAX_EXECUTION_ATTEMPTS:
                raise self._reject(
                    incident,
                    proposal,
                    "MAX_EXECUTION_ATTEMPTS",
                    f"Execution already failed {len(attempts)} time(s); escalate to a human SRE.",
                )
        attempt_no = len(attempts) + 1
        exec_idem_key = f"exec-{proposal.idempotency_key}-{mode}-{attempt_no}"

        if incident.incident_status not in ACTIVE_STATUSES:
            raise self._reject(
                incident,
                proposal,
                "INCIDENT_NOT_ACTIVE",
                f"Incident is {incident.incident_status}; remediation is no longer permitted.",
            )

        latest_decision = self._session.scalar(
            select(ApprovalDecision)
            .where(ApprovalDecision.proposal_id == proposal.id)
            .order_by(ApprovalDecision.decided_at_utc.desc())
        )
        action_req = ActionRequest(
            action_id=proposal.id,
            incident_id=incident.id,
            action_type=proposal.action_type,
            parameters=dict(proposal.parameters_json),  # bound at proposal time
            target=proposal.target_service,
            risk_level=RiskLevel(proposal.risk_level),
            preconditions=list(proposal.preconditions_json),
            requested_by=proposal.requested_by,
            approval_status=ApprovalStatus(proposal.approval_status),
            idempotency_key=exec_idem_key,
        )
        auth_check = authorize_execution_preflight(
            request=action_req,
            approver_id=latest_decision.approver_id if latest_decision else None,
            approval_expires_at_utc=latest_decision.expires_at_utc if latest_decision else None,
        )
        if not auth_check.authorized:
            raise self._reject(
                incident,
                proposal,
                auth_check.violation_code or "UNAUTHORIZED",
                auth_check.reason,
                mark_expired=auth_check.violation_code == "APPROVAL_EXPIRED",
            )

        precheck = evaluate_preconditions(list(proposal.preconditions_json), self._telemetry)
        if not precheck.all_satisfied:
            code = "PRECONDITION_UNVERIFIABLE" if precheck.unverifiable else "PRECONDITION_NOT_MET"
            failed = [r.detail for r in precheck.results if not r.satisfied]
            raise self._reject(
                incident,
                proposal,
                code,
                f"Execution blocked: preconditions not satisfied ({'; '.join(failed)}).",
            )

        # Durable claim BEFORE the side effect.
        execution = ActionExecution(
            incident_id=incident.id,
            proposal_id=proposal.id,
            idempotency_key=exec_idem_key,
            action_type=proposal.action_type,
            target_service=proposal.target_service,
            parameters_json=dict(action_req.parameters),
            dry_run=use_dry_run,
            execution_status=RemediationExecutionStatus.EXECUTING.value,
            output_message="Execution started.",
            rollback_plan=auth_check.rollback_plan,
            executed_at_utc=strict_utc_now(),
        )
        self._session.add(execution)
        if not use_dry_run:
            incident.incident_status = IncidentStatus.MITIGATING.value
        incident.remediation_execution_status = RemediationExecutionStatus.EXECUTING.value
        self._audit(
            incident.id,
            "remediation.execution.started",
            executed_by,
            proposal_id=proposal.id,
            idempotency_key=exec_idem_key,
            dry_run=use_dry_run,
            preconditions=[r.model_dump() for r in precheck.results],
        )
        try:
            self._session.commit()
        except IntegrityError as exc:
            self._session.rollback()
            raise ConflictError(
                "EXECUTION_ALREADY_CLAIMED",
                "Another request already claimed this execution.",
            ) from exc

        try:
            outcome = self._executor.execute(action_req, dry_run=use_dry_run)
        except Exception as exc:  # noqa: BLE001 - executor faults must be recorded, not leaked
            outcome = ExecutionOutcome(
                succeeded=False,
                execution_status=RemediationExecutionStatus.FAILED,
                dry_run=use_dry_run,
                message=f"Executor raised {exc.__class__.__name__}.",
                executed_at_utc=strict_utc_now(),
            )

        completed_at = strict_utc_now()
        execution.execution_status = outcome.execution_status.value
        execution.output_message = outcome.message
        execution.completed_at_utc = completed_at
        incident.remediation_execution_status = outcome.execution_status.value
        REMEDIATION_EXECUTIONS_TOTAL.labels(
            status=outcome.execution_status.value, dry_run=str(use_dry_run).lower()
        ).inc()
        self._audit(
            incident.id,
            "remediation.action.executed",
            "system.remediation_executor",
            execution_id=execution.id,
            proposal_id=proposal.id,
            status=execution.execution_status,
            dry_run=use_dry_run,
        )

        verification = self._verify(incident, proposal, execution, outcome, completed_at)
        self._session.commit()
        self._session.refresh(execution)
        self._session.refresh(verification)
        return execution, verification

    def _verify(
        self,
        incident: Incident,
        proposal: RemediationProposal,
        execution: ActionExecution,
        outcome: ExecutionOutcome,
        completed_at: datetime,
    ) -> VerificationResult:
        """Create the verification record; only a live, successful run may claim recovery."""
        now = datetime.now(UTC)
        if outcome.dry_run:
            status = RecoveryVerificationStatus.NOT_ATTEMPTED
            recovered, summary, samples = (
                False,
                "Dry run: no state was changed, so recovery was not evaluated or claimed.",
                0,
            )
            five_xx = wait = None
        elif not outcome.succeeded:
            status = RecoveryVerificationStatus.ESCALATED
            recovered, summary, samples = (
                False,
                "Remediation execution failed; skipping recovery claim and escalating.",
                0,
            )
            five_xx = wait = None
        else:
            result = verify_recovery_with_fresh_telemetry(
                service_id=ServiceId(incident.service_id),
                adapter=self._telemetry,
                executed_at_utc=completed_at,  # freshness floor = when the action finished
                pool_target=ServiceId(proposal.target_service),
                samples=self._settings.VERIFICATION_SAMPLES,
                interval_seconds=self._settings.VERIFICATION_INTERVAL_SECONDS,
                sleep=self._sleep,
            )
            status, recovered, summary = (
                result.verification_status,
                result.recovered,
                result.summary,
            )
            samples = result.samples_evaluated
            five_xx, wait = result.observed_5xx_rate, result.observed_pool_wait_ms

        record = VerificationResult(
            incident_id=incident.id,
            execution_id=execution.id,
            verification_status=status.value,
            recovered=recovered,
            observed_5xx_rate=five_xx,
            observed_pool_wait_ms=wait,
            samples_evaluated=samples,
            summary=summary,
            verified_at_utc=now,
        )
        self._session.add(record)
        self._session.flush()

        incident.recovery_verification_status = status.value
        incident.updated_at_utc = now
        if recovered:
            incident.incident_status = IncidentStatus.RESOLVED.value
            incident.resolved_at_utc = now

        self._audit(
            incident.id,
            "remediation.verification.completed",
            "system.recovery_verifier",
            verification_id=record.id,
            recovered=recovered,
            verification_status=status.value,
            samples_evaluated=samples,
        )
        return record
