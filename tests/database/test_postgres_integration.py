"""Real PostgreSQL: migrations, drift, DB-level protections, true concurrency, full flow.

Skipped unless TEST_DATABASE_URL points at a disposable PostgreSQL database (CI provides one).
WARNING: the target database's `public` schema is dropped and recreated.
"""

import os
import threading
from collections.abc import Generator
from datetime import UTC, datetime

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

import app.db.models  # noqa: F401 - register metadata
from alembic import command
from app.config import get_settings
from app.db.base import Base
from app.db.models import ActionExecution, Alert, Incident
from app.db.repository import IncidentRepository
from app.db.session import check_schema_current, expected_alembic_head
from app.services.incident_service import IncidentService
from app.services.remediation_service import RemediationService
from tests.helpers import alert_input

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL not set"),
]

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))


def _alembic_cfg() -> Config:
    cfg = Config(os.path.join(ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(ROOT, "alembic"))
    return cfg


@pytest.fixture()
def pg_engine(monkeypatch: pytest.MonkeyPatch) -> Generator[Engine, None, None]:
    """Fresh migrated schema (alembic upgrade head) on the disposable database."""
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    get_settings.cache_clear()
    engine = create_engine(TEST_DB_URL, future=True)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(_alembic_cfg(), "head")
    try:
        yield engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


@pytest.fixture()
def pg_session(pg_engine: Engine) -> Generator[Session, None, None]:
    factory = sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)
    session = factory()
    try:
        yield session
    finally:
        session.close()


def test_migrations_match_models_and_readiness_sees_head(
    pg_engine: Engine, pg_session: Session
) -> None:
    with pg_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"ORM models and migrations drifted: {diff}"

    assert check_schema_current(pg_session) == (True, "ok")
    cols = {c["name"]: str(c["type"]) for c in inspect(pg_engine).get_columns("alerts")}
    assert cols["labels_json"] == "JSONB"

    with pg_engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = '0003_remediation_schema'"))
    stale_ok, detail = check_schema_current(pg_session)
    assert stale_ok is False
    assert "schema_outdated" in detail
    assert expected_alembic_head() == "0004_integrity_hardening"


def test_downgrade_and_upgrade_roundtrip(pg_engine: Engine) -> None:
    cfg = _alembic_cfg()
    command.downgrade(cfg, "base")
    assert "incidents" not in inspect(pg_engine).get_table_names()
    command.upgrade(cfg, "head")
    assert "incidents" in inspect(pg_engine).get_table_names()


def test_database_enforces_append_only_audit_fk_restrict_checks_and_unique_active(
    pg_engine: Engine, pg_session: Session
) -> None:
    incident, _, _ = IncidentRepository(pg_session).ingest_alert(alert_input(key="pgkey-1"))

    def run(sql: str) -> None:
        with pg_engine.begin() as conn:
            conn.execute(text(sql))

    with pytest.raises(DBAPIError, match="append-only"):
        run("DELETE FROM audit_events")
    with pytest.raises(DBAPIError, match="append-only"):
        run("UPDATE audit_events SET actor = 'tampered'")
    with pytest.raises(DBAPIError, match="append-only"):
        run("TRUNCATE audit_events")
    with pytest.raises(IntegrityError):
        run(f"DELETE FROM incidents WHERE id = '{incident.id}'")
    with pytest.raises(IntegrityError):
        run(f"UPDATE incidents SET incident_status = 'BOGUS' WHERE id = '{incident.id}'")
    with pytest.raises(IntegrityError):
        run(
            "INSERT INTO incidents (id, service_id, alert_fingerprint, title, severity, "
            "incident_status, investigation_status, approval_status, "
            "remediation_execution_status, recovery_verification_status, created_at_utc, "
            "updated_at_utc) VALUES ('dup-1', 'order-service', 'x', 'dup', 'HIGH', 'OPEN', "
            "'PENDING', 'NOT_REQUIRED', 'NOT_STARTED', 'PENDING', now(), now())"
        )


def test_concurrent_alert_ingestion_creates_exactly_one_incident(pg_engine: Engine) -> None:
    """Real concurrency: many requests race to open the incident for one service."""
    factory = sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)
    workers = 8
    barrier = threading.Barrier(workers)
    results: list[tuple[str, bool]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        session = factory()
        try:
            barrier.wait(timeout=10)
            incident, _alert, created = IncidentRepository(session).ingest_alert(
                alert_input(key=f"race-key-{i}", fingerprint=f"fp-race-{i}")
            )
            with lock:
                results.append((incident.id, created))
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    assert len({incident_id for incident_id, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1
    with factory() as check:
        assert len(list(check.scalars(select(Incident)).all())) == 1
        assert len(list(check.scalars(select(Alert)).all())) == workers


def test_full_incident_flow_on_postgres(
    pg_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REMEDIATION_DRY_RUN_ONLY", "false")
    get_settings.cache_clear()
    incident, _ = IncidentService(session=pg_session).ingest_and_investigate(
        alert_input(key="pgflow-1", starts_at=datetime.now(UTC))
    )
    assert incident.investigation_status == "COMPLETED"
    proposal_id = incident.remediation_proposals[0].id

    svc = RemediationService(session=pg_session)
    svc.record_approval_decision(proposal_id, "sre.alice", "APPROVED", "Verified.")
    execution, verification = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert verification.recovered is True
    assert execution.execution_status == "SUCCEEDED"
    again, _ = svc.execute_and_verify_proposal(proposal_id, dry_run=False)
    assert again.id == execution.id
    assert len(list(pg_session.scalars(select(ActionExecution)).all())) == 1
    pg_session.refresh(incident)
    assert incident.incident_status == "RESOLVED"
