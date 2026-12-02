"""Database engine, session management, and connectivity/schema verification."""

from collections.abc import Callable, Generator
from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def build_engine(settings: Settings | None = None) -> Engine:
    """Create a configured SQLAlchemy engine without exposing credentials in logs."""
    cfg = settings or get_settings()
    return create_engine(
        cfg.DATABASE_URL.get_secret_value(),
        pool_pre_ping=True,
        pool_size=cfg.DB_POOL_SIZE,
        max_overflow=cfg.DB_MAX_OVERFLOW,
        pool_timeout=cfg.DB_POOL_TIMEOUT_SECONDS,
        future=True,
    )


@lru_cache
def get_engine() -> Engine:
    """Return the lazily created process-wide engine (no connection at import time)."""
    return build_engine()


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    """Return the process-wide session factory."""
    return sessionmaker(
        bind=get_engine(), autoflush=False, autocommit=False, expire_on_commit=False
    )


def get_session_factory() -> Callable[[], Session]:
    """FastAPI dependency exposing the session factory (used by background jobs)."""
    return get_sessionmaker()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a session that is rolled back on unhandled errors."""
    db = get_sessionmaker()()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def check_db_connectivity(db: Session) -> tuple[bool, str]:
    """Execute a lightweight read-only probe to verify PostgreSQL connectivity."""
    try:
        db.execute(text("SELECT 1"))
        return True, "ok"
    except SQLAlchemyError as exc:
        return False, f"database_unreachable: {exc.__class__.__name__}"


def expected_alembic_head() -> str | None:
    """Return the Alembic head revision shipped with this build, if migrations are present."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    for root in (Path.cwd(), PROJECT_ROOT):
        script_dir = root / "alembic"
        if (script_dir / "versions").is_dir():
            cfg = Config()
            cfg.set_main_option("script_location", str(script_dir))
            return ScriptDirectory.from_config(cfg).get_current_head()
    return None


def check_schema_current(db: Session) -> tuple[bool, str]:
    """Verify the database schema is at the Alembic head (startup != schema correctness)."""
    bind = db.get_bind()
    if bind.dialect.name == "sqlite":
        return True, "skipped_sqlite"
    expected = expected_alembic_head()
    if expected is None:
        return False, "migrations_not_found"
    try:
        current = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except SQLAlchemyError:
        db.rollback()
        return False, "schema_not_initialized"
    if current != expected:
        return False, f"schema_outdated: current={current} expected={expected}"
    return True, "ok"
