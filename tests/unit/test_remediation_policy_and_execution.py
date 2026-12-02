"""Remediation policy, approval state machine, safe execution and honest verification."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.schemas import RiskLevel
from app.config import get_settings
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
    VerificationResult,
)
from app.integrations.telemetry import MockTelemetryAdapter, get_mock_environment
from app.policies.authorization import authorize_execution_preflight
from app.policies.remediation_policy import ActionRequest, evaluate_remediation_policy
from app.services.remediation_service import (
    ConflictError,
    PermissionDeniedError,
    RemediationService,
)
from app.tools.remediation import ExecutionOutcome, MockRemediationExecutor
from tests.helpers import ScriptedTelemetryAdapter, seed_incident


@pytest.fixture()
def live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable live (non dry-run) remediation for the test."""
    monkeypatch.setenv("REMEDIATION_DRY_RUN_ONLY", "false")
    get_settings.cache_clear()


def _approve(svc: RemediationService, proposal_id: str, who: str = "sre.alice") -> None:
    svc.record_approval_decision(proposal_id, who, "APPROVED", "Verified in Prometheus.")


def _action(**over: object) -> ActionRequest:
    base: dict[str, object] = {
        "action_id": "act-1",
        "incident_id": "inc-1",
        "action_type": "reset_db_connection_pool",
        "parameters": {},
        "target": "order-service",
        "risk_level": RiskLevel.MEDIUM,
        "preconditions": ["approval:active"],
        "requested_by": "agent.investigation_graph",
        "approval_status": ApprovalStatus.APPROVED,
        "idempotency_key": "idem-1",
    }
    base.update(over)
    return ActionRequest(**base)  # type: ignore[arg-type]


# ------------------------------------------------------------------ pure policy
def test_policy_rejects_unallowlisted_actions_targets_parameters_and_free_text_preconditions() -> (
    None
):
    res = evaluate_remediation_policy(_action(action_type="drop_production_database"))
    assert (res.allowed, res.violation_code) == (False, "UNALLOWLISTED_ACTION_TYPE")

    res = evaluate_remediation_policy(
        _action(action_type="restart_service_container", target="postgres")
    )
    assert res.violation_code == "TARGET_NOT_PERMITTED_FOR_ACTION"

    res = evaluate_remediation_policy(_action(parameters={"shell_cmd": "rm -rf /"}))
    assert res.violation_code == "INVALID_ACTION_PARAMETERS"

    res = evaluate_remediation_policy(_action(preconditions=["pool looks saturated"]))
    assert res.violation_code == "UNEVALUABLE_PRECONDITION"

    assert evaluate_remediation_policy(_action()).allowed is True


def test_preflight_blocks_expired_approval_and_agent_approvers() -> None:
    now = datetime.now(UTC)
    expired = authorize_execution_preflight(
        request=_action(),
        approver_id="sre.alice",
        approval_expires_at_utc=now - timedelta(minutes=1),
        now_utc=now,
    )
    assert expired.violation_code == "APPROVAL_EXPIRED"
    agent = authorize_execution_preflight(
        request=_action(),
        approver_id="agent",
        approval_expires_at_utc=now + timedelta(minutes=5),
        now_utc=now,
    )
    assert agent.authorized is False


# ------------------------------------------------------------------ approvals
def test_unapproved_and_self_approved_actions_are_blocked(db_session: Session) -> None:
    _incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)

    with pytest.raises(PermissionDeniedError) as exc:
        svc.execute_and_verify_proposal(proposal_id)
    assert exc.value.violation_code == "APPROVAL_REQUIRED"

    with pytest.raises(PermissionDeniedError) as exc2:
        svc.record_approval_decision(proposal_id, "agent", "APPROVED", "LLM self-approval")
    assert exc2.value.violation_code == "SELF_AUTHORIZATION_FORBIDDEN"


def test_decisions_cannot_be_flipped_or_repeated(db_session: Session) -> None:
    _incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)

    svc.record_approval_decision(proposal_id, "sre.alice", "REJECTED", "Not safe.")
    for decision in ("APPROVED", "REJECTED"):
        with pytest.raises(ConflictError) as exc:
            svc.record_approval_decision(proposal_id, "sre.alice", decision, "flip")
        assert exc.value.conflict_code == "DECISION_ALREADY_RECORDED"
    with pytest.raises(PermissionDeniedError):
        svc.execute_and_verify_proposal(proposal_id)
    decisions = list(db_session.scalars(select(ApprovalDecision)).all())
    assert [d.decision for d in decisions] == ["REJECTED"]


def test_expired_approval_is_marked_expired_and_can_be_reapproved(
    db_session: Session, live: None
) -> None:
    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    svc.record_approval_decision(proposal_id, "sre.alice", "APPROVED", "ok", expiry_minutes=5)
    decision = db_session.scalar(select(ApprovalDecision))
    assert decision is not None
    decision.expires_at_utc = datetime.now(UTC) - timedelta(minutes=1)
    db_session.commit()

    with pytest.raises(PermissionDeniedError) as exc:
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert exc.value.violation_code == "APPROVAL_EXPIRED"
    db_session.refresh(incident)
    assert incident.approval_status == ApprovalStatus.EXPIRED.value

    _approve(svc, proposal_id)  # fresh human decision is accepted after expiry
    execution, verification = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert verification.recovered is True
    assert execution.execution_status == RemediationExecutionStatus.SUCCEEDED.value


# ------------------------------------------------------------------ execution
def test_dry_run_never_claims_recovery_or_mutates_the_system(db_session: Session) -> None:
    """Regression: a dry run used to end as VERIFIED_RECOVERED / RESOLVED."""
    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    _approve(svc, proposal_id)

    execution, verification = svc.execute_and_verify_proposal(proposal_id, dry_run=True)

    assert execution.dry_run is True
    assert execution.execution_status == RemediationExecutionStatus.DRY_RUN_COMPLETED.value
    assert verification.recovered is False
    assert verification.verification_status == RecoveryVerificationStatus.NOT_ATTEMPTED.value
    db_session.refresh(incident)
    assert incident.incident_status == IncidentStatus.INVESTIGATING.value
    assert incident.recovery_verification_status == RecoveryVerificationStatus.NOT_ATTEMPTED.value
    assert get_mock_environment().fault_injected is True, "dry run must not change the system"


def test_global_dry_run_switch_cannot_be_bypassed_per_request(db_session: Session) -> None:
    """Regression: dry_run=False in the request used to override REMEDIATION_DRY_RUN_ONLY."""
    _incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    _approve(svc, proposal_id)

    with pytest.raises(PermissionDeniedError) as exc:
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert exc.value.violation_code == "LIVE_EXECUTION_DISABLED"
    # Omitting dry_run under the global switch silently degrades to a dry run.
    execution, _ = svc.execute_and_verify_proposal(proposal_id)
    assert execution.dry_run is True
    assert get_mock_environment().fault_injected is True


def test_live_execution_verifies_recovery_and_is_idempotent(
    db_session: Session, live: None
) -> None:
    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    _approve(svc, proposal_id)

    first_exec, first_ver = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert first_exec.execution_status == RemediationExecutionStatus.SUCCEEDED.value
    assert first_ver.recovered is True
    assert first_ver.samples_evaluated == 2
    assert first_exec.parameters_json == {}
    db_session.refresh(incident)
    assert incident.incident_status == IncidentStatus.RESOLVED.value
    assert get_mock_environment().fault_injected is False

    again_exec, again_ver = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert (again_exec.id, again_ver.id) == (first_exec.id, first_ver.id)
    assert len(list(db_session.scalars(select(ActionExecution)).all())) == 1


def test_execution_that_does_not_fix_the_system_escalates_instead_of_resolving(
    db_session: Session, live: None
) -> None:
    """A "successful" action with unchanged telemetry is not recovery."""

    class _NoOpExecutor(MockRemediationExecutor):
        def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
            return super().execute(request, dry_run)  # environment=None: fault stays

    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session, executor=_NoOpExecutor())
    _approve(svc, proposal_id)

    execution, verification = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert execution.execution_status == RemediationExecutionStatus.SUCCEEDED.value
    assert verification.recovered is False
    assert verification.verification_status == RecoveryVerificationStatus.ESCALATED.value
    db_session.refresh(incident)
    assert incident.incident_status == IncidentStatus.MITIGATING.value


def test_preconditions_block_execution_when_the_fault_is_gone(
    db_session: Session, live: None
) -> None:
    _incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    _approve(svc, proposal_id)
    get_mock_environment().clear_fault()  # the system recovered by itself meanwhile

    with pytest.raises(PermissionDeniedError) as exc:
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert exc.value.violation_code == "PRECONDITION_NOT_MET"
    assert list(db_session.scalars(select(ActionExecution)).all()) == []


def test_unverifiable_preconditions_fail_closed(db_session: Session, live: None) -> None:
    _incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session, telemetry_adapter=ScriptedTelemetryAdapter({}))
    _approve(svc, proposal_id)

    with pytest.raises(PermissionDeniedError) as exc:
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert exc.value.violation_code == "PRECONDITION_UNVERIFIABLE"


def test_crash_after_claim_never_causes_a_second_execution(db_session: Session, live: None) -> None:
    """The EXECUTING row is committed before the side effect, so retries cannot duplicate it."""
    calls = {"n": 0}

    class _CrashingExecutor:
        def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
            calls["n"] += 1
            raise KeyboardInterrupt  # BaseException: simulates the process dying mid-action

    _incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session, executor=_CrashingExecutor())
    _approve(svc, proposal_id)

    with pytest.raises(KeyboardInterrupt):
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    db_session.rollback()
    stored = db_session.scalar(select(ActionExecution))
    assert stored is not None
    assert stored.execution_status == RemediationExecutionStatus.EXECUTING.value

    with pytest.raises(ConflictError) as exc:
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert exc.value.conflict_code == "EXECUTION_INDETERMINATE"
    assert calls["n"] == 1


def test_failed_execution_is_escalated_and_retries_are_bounded(
    db_session: Session, live: None
) -> None:
    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(
        session=db_session, executor=MockRemediationExecutor(simulate_execution_failure=True)
    )
    _approve(svc, proposal_id)

    for attempt in range(3):
        execution, verification = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
        assert execution.execution_status == RemediationExecutionStatus.FAILED.value
        assert verification.verification_status == RecoveryVerificationStatus.ESCALATED.value
        assert verification.recovered is False
        assert execution.idempotency_key.endswith(f"-live-{attempt + 1}")

    with pytest.raises(PermissionDeniedError) as exc:
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert exc.value.violation_code == "MAX_EXECUTION_ATTEMPTS"
    db_session.refresh(incident)
    assert incident.incident_status == IncidentStatus.MITIGATING.value


def test_execution_uses_only_parameters_bound_to_the_proposal(
    db_session: Session, live: None
) -> None:
    _incident, proposal_id = seed_incident(db_session)
    proposal = db_session.get(RemediationProposal, proposal_id)
    assert proposal is not None
    assert proposal.parameters_json == {}
    assert proposal.requested_by == "agent.investigation_graph"

    seen: list[dict[str, object]] = []

    class _Spy(MockRemediationExecutor):
        def execute(self, request: ActionRequest, dry_run: bool) -> ExecutionOutcome:
            seen.append(dict(request.parameters))
            return super().execute(request, dry_run)

    svc = RemediationService(session=db_session, executor=_Spy())
    _approve(svc, proposal_id)
    with pytest.raises(TypeError):
        svc.execute_and_verify_proposal(  # type: ignore[call-arg]
            proposal_id, dry_run=False, parameters={"force": True}
        )
    svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert seen == [{}]


def test_resolved_incident_accepts_no_further_remediation(db_session: Session, live: None) -> None:
    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    _approve(svc, proposal_id)
    svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    db_session.refresh(incident)
    assert incident.incident_status == IncidentStatus.RESOLVED.value
    with pytest.raises(ConflictError):
        svc.record_approval_decision(proposal_id, "sre.alice", "APPROVED", "late")


def test_audit_trail_records_every_step_and_is_append_only(db_session: Session, live: None) -> None:
    incident, proposal_id = seed_incident(db_session)
    svc = RemediationService(session=db_session)
    with pytest.raises(PermissionDeniedError):
        svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    _approve(svc, proposal_id)
    svc.execute_and_verify_proposal(proposal_id, dry_run=False)

    events = [
        e.event_type
        for e in db_session.scalars(
            select(AuditEvent).where(AuditEvent.incident_id == incident.id)
        ).all()
    ]
    for expected in (
        "remediation.execution.rejected",
        "remediation.approval.approved",
        "remediation.execution.started",
        "remediation.action.executed",
        "remediation.verification.completed",
    ):
        assert expected in events

    event = db_session.scalar(select(AuditEvent))
    assert event is not None
    event.actor = "tampered"
    with pytest.raises(ValueError, match="append-only"):
        db_session.commit()
    db_session.rollback()
    db_session.delete(event)
    with pytest.raises(ValueError, match="append-only"):
        db_session.commit()
    db_session.rollback()
    assert db_session.scalar(select(VerificationResult)) is not None
    assert db_session.get(Incident, incident.id) is not None


def test_mock_adapter_with_shared_environment_reflects_execution() -> None:
    env = get_mock_environment()
    adapter = MockTelemetryAdapter(environment=env)
    assert adapter.fault_injected is True
    env.clear_fault()
    assert adapter.fault_injected is False
