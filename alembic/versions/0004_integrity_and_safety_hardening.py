"""Integrity and safety hardening.

* JSON -> JSONB on PostgreSQL
* CHECK constraints on every state-machine column
* one active incident per service (partial unique index)
* one verification result per execution
* proposal parameters bound at proposal time, requested_by recorded
* audit_events: ON DELETE RESTRICT plus database-level append-only triggers

Revision ID: 0004_integrity_hardening
Revises: 0003_remediation_schema
Create Date: 2026-11-20 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0004_integrity_hardening"
down_revision: str | None = "0003_remediation_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_COLUMNS: tuple[tuple[str, str], ...] = (
    ("alerts", "labels_json"),
    ("alerts", "annotations_json"),
    ("hypotheses", "supporting_fact_ids_json"),
    ("hypotheses", "contradicting_fact_ids_json"),
    ("remediation_proposals", "preconditions_json"),
    ("action_executions", "parameters_json"),
    ("incident_reports", "unknowns_json"),
    ("incident_reports", "report_payload_json"),
    ("audit_events", "details_json"),
)

APPROVAL_VALUES = "'NOT_REQUIRED', 'PENDING_APPROVAL', 'APPROVED', 'REJECTED', 'EXPIRED'"
SERVICES = (
    "'frontend', 'api-gateway', 'order-service', 'payment-service', 'inventory-service', 'postgres'"
)
ACTIVE_WHERE = sa.text("incident_status IN ('OPEN', 'INVESTIGATING', 'MITIGATING')")

CHECKS: tuple[tuple[str, str, str], ...] = (
    (
        "incidents",
        "ck_incidents_incident_status",
        "incident_status IN ('OPEN', 'INVESTIGATING', 'MITIGATING', 'RESOLVED', 'CLOSED')",
    ),
    (
        "incidents",
        "ck_incidents_investigation",
        "investigation_status IN ('PENDING', 'RUNNING', 'COMPLETED', 'INCONCLUSIVE', 'FAILED')",
    ),
    (
        "incidents",
        "ck_incidents_approval_status",
        f"approval_status IN ({APPROVAL_VALUES})",
    ),
    (
        "incidents",
        "ck_incidents_execution_status",
        "remediation_execution_status IN ('NOT_STARTED', 'EXECUTING', 'DRY_RUN_COMPLETED', "
        "'SUCCEEDED', 'FAILED', 'ROLLED_BACK')",
    ),
    (
        "incidents",
        "ck_incidents_verification_status",
        "recovery_verification_status IN ('PENDING', 'NOT_ATTEMPTED', 'VERIFYING', "
        "'VERIFIED_RECOVERED', 'VERIFICATION_FAILED', 'ESCALATED')",
    ),
    ("incidents", "ck_incidents_severity", "severity IN ('CRITICAL', 'HIGH', 'WARNING', 'INFO')"),
    ("incidents", "ck_incidents_service_id", f"service_id IN ({SERVICES})"),
    (
        "remediation_proposals",
        "ck_proposals_approval_status",
        f"approval_status IN ({APPROVAL_VALUES})",
    ),
    (
        "remediation_proposals",
        "ck_proposals_risk_level",
        "risk_level IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
    ),
    (
        "approval_decisions",
        "ck_approval_decisions_decision",
        "decision IN ('APPROVED', 'REJECTED')",
    ),
    (
        "action_executions",
        "ck_action_executions_status",
        "execution_status IN ('NOT_STARTED', 'EXECUTING', 'DRY_RUN_COMPLETED', 'SUCCEEDED', "
        "'FAILED', 'ROLLED_BACK')",
    ),
    (
        "verification_results",
        "ck_verification_results_status",
        "verification_status IN ('PENDING', 'NOT_ATTEMPTED', 'VERIFYING', 'VERIFIED_RECOVERED', "
        "'VERIFICATION_FAILED', 'ESCALATED')",
    ),
)

AUDIT_GUARD_FN = """
CREATE OR REPLACE FUNCTION opspilot_audit_events_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% blocked)', TG_OP;
END;
$$ LANGUAGE plpgsql;
"""


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _assert_no_conflicting_rows() -> None:
    """Fail fast with an actionable message instead of a cryptic constraint error."""
    bind = op.get_bind()
    dup_active = bind.execute(
        sa.text(
            "SELECT service_id FROM incidents "
            "WHERE incident_status IN ('OPEN', 'INVESTIGATING', 'MITIGATING') "
            "GROUP BY service_id HAVING COUNT(*) > 1"
        )
    ).fetchall()
    if dup_active:
        services = ", ".join(row[0] for row in dup_active)
        raise RuntimeError(
            "Cannot create one-active-incident-per-service index: multiple active incidents "
            f"exist for: {services}. Resolve or close the older incidents, then re-run."
        )


def upgrade() -> None:
    """Apply integrity and safety hardening."""
    _assert_no_conflicting_rows()

    op.add_column(
        "remediation_proposals",
        sa.Column("parameters_json", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "remediation_proposals",
        sa.Column(
            "requested_by",
            sa.String(length=64),
            nullable=False,
            server_default="agent.investigation_graph",
        ),
    )
    op.add_column(
        "action_executions",
        sa.Column("completed_at_utc", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "verification_results",
        sa.Column("samples_evaluated", sa.Integer(), nullable=False, server_default="0"),
    )
    op.alter_column("remediation_proposals", "parameters_json", server_default=None)
    op.alter_column("remediation_proposals", "requested_by", server_default=None)
    op.alter_column("verification_results", "samples_evaluated", server_default=None)

    if _is_postgres():
        for table, column in JSON_COLUMNS + (("remediation_proposals", "parameters_json"),):
            op.alter_column(
                table,
                column,
                type_=postgresql.JSONB(),
                existing_type=sa.JSON(),
                existing_nullable=False,
                postgresql_using=f"{column}::jsonb",
            )

    for table, name, expr in CHECKS:
        with op.batch_alter_table(table) as batch:
            batch.create_check_constraint(name, expr)

    op.create_index("ix_incidents_created_at", "incidents", ["created_at_utc"])
    op.create_index("ix_action_executions_proposal_id", "action_executions", ["proposal_id"])
    op.create_index(
        "uq_incidents_one_active_per_service",
        "incidents",
        ["service_id"],
        unique=True,
        postgresql_where=ACTIVE_WHERE,
        sqlite_where=ACTIVE_WHERE,
    )
    with op.batch_alter_table("verification_results") as batch:
        batch.create_unique_constraint("uq_verification_execution", ["execution_id"])

    # audit_events: never cascade-delete history; enforce append-only at the database level.
    bind = op.get_bind()
    fk_name = next(
        (
            fk["name"]
            for fk in sa.inspect(bind).get_foreign_keys("audit_events")
            if fk["referred_table"] == "incidents"
        ),
        None,
    )
    with op.batch_alter_table("audit_events") as batch:
        if fk_name:
            batch.drop_constraint(fk_name, type_="foreignkey")
        batch.create_foreign_key(
            "fk_audit_events_incident_id",
            "incidents",
            ["incident_id"],
            ["id"],
            ondelete="RESTRICT",
        )

    if _is_postgres():
        op.execute(AUDIT_GUARD_FN)
        op.execute(
            "CREATE TRIGGER trg_audit_events_no_update_delete "
            "BEFORE UPDATE OR DELETE ON audit_events "
            "FOR EACH ROW EXECUTE FUNCTION opspilot_audit_events_immutable()"
        )
        op.execute(
            "CREATE TRIGGER trg_audit_events_no_truncate "
            "BEFORE TRUNCATE ON audit_events "
            "FOR EACH STATEMENT EXECUTE FUNCTION opspilot_audit_events_immutable()"
        )


def downgrade() -> None:
    """Revert integrity and safety hardening."""
    if _is_postgres():
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_no_truncate ON audit_events")
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_no_update_delete ON audit_events")
        op.execute("DROP FUNCTION IF EXISTS opspilot_audit_events_immutable()")

    with op.batch_alter_table("audit_events") as batch:
        batch.drop_constraint("fk_audit_events_incident_id", type_="foreignkey")
        batch.create_foreign_key(None, "incidents", ["incident_id"], ["id"], ondelete="CASCADE")

    with op.batch_alter_table("verification_results") as batch:
        batch.drop_constraint("uq_verification_execution", type_="unique")
    op.drop_index("uq_incidents_one_active_per_service", table_name="incidents")
    op.drop_index("ix_action_executions_proposal_id", table_name="action_executions")
    op.drop_index("ix_incidents_created_at", table_name="incidents")

    for table, name, _expr in reversed(CHECKS):
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(name, type_="check")

    if _is_postgres():
        for table, column in JSON_COLUMNS + (("remediation_proposals", "parameters_json"),):
            op.alter_column(
                table,
                column,
                type_=sa.JSON(),
                existing_type=postgresql.JSONB(),
                existing_nullable=False,
                postgresql_using=f"{column}::json",
            )

    op.drop_column("verification_results", "samples_evaluated")
    op.drop_column("action_executions", "completed_at_utc")
    op.drop_column("remediation_proposals", "requested_by")
    op.drop_column("remediation_proposals", "parameters_json")
