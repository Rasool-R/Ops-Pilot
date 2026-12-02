"""Shared fixtures: isolated settings, in-memory database, authenticated API clients."""

from collections.abc import Callable, Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db.base import Base
from app.db.session import get_db, get_session_factory
from app.integrations.telemetry import get_mock_environment
from app.main import create_app

APPROVER_TOKEN = "tok-approver-0123456789"  # noqa: S105
OPERATOR_TOKEN = "tok-operator-0123456789"  # noqa: S105
VIEWER_TOKEN = "tok-viewer-0123456789"  # noqa: S105
WEBHOOK_TOKEN = "tok-webhook-0123456789"  # noqa: S105
SIMULATOR_TOKEN = "tok-simulator-0123456789"  # noqa: S105

BASE_ENV: dict[str, str] = {
    "APP_ENV": "testing",
    "API_KEYS": (
        f"sre.alice:approver:{APPROVER_TOKEN},"
        f"ops.bob:operator:{OPERATOR_TOKEN},"
        f"view.carol:viewer:{VIEWER_TOKEN}"
    ),
    "WEBHOOK_SHARED_SECRET": WEBHOOK_TOKEN,
    "SIMULATOR_ADMIN_TOKEN": SIMULATOR_TOKEN,
    "USE_MOCK_TELEMETRY": "true",
    "REMEDIATION_EXECUTOR": "mock",
    "REMEDIATION_DRY_RUN_ONLY": "true",
    "VERIFICATION_SAMPLES": "2",
    "VERIFICATION_INTERVAL_SECONDS": "0",
}


def bearer(token: str) -> dict[str, str]:
    """Return an Authorization header for the given token."""
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Give every test a deterministic, fully-configured environment and a fresh mock fault."""
    for key, value in BASE_ENV.items():
        monkeypatch.setenv(key, value)
    # Hermetic: never read the developer's local .env (it may hold a real LLM key) and never
    # inherit LLM/tracing/DB settings from the shell, so tests cannot call live services.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key in (
        "LLM_API_KEY",
        "LLM_PROVIDER",
        "LLM_MODEL",
        "LLM_API_BASE_URL",
        "LANGCHAIN_API_KEY",
        "LANGCHAIN_TRACING_V2",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    get_mock_environment().reset(fault_injected=True)
    yield
    get_settings.cache_clear()
    get_mock_environment().reset(fault_injected=True)


@pytest.fixture()
def engine() -> Generator[Engine, None, None]:
    """In-memory SQLite engine with the full ORM schema."""
    eng = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    try:
        yield eng
    finally:
        Base.metadata.drop_all(bind=eng)
        eng.dispose()


@pytest.fixture()
def session_factory(engine: Engine) -> sessionmaker[Session]:
    """Session factory bound to the test engine."""
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


@pytest.fixture()
def db_session(session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    """A session bound to the test database."""
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def make_client(
    db_session: Session,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., TestClient]:
    """Factory building a TestClient; keyword overrides become environment settings."""

    def _make(**setting_overrides: str) -> TestClient:
        for key, value in setting_overrides.items():
            monkeypatch.setenv(key, str(value))
        get_settings.cache_clear()
        app = create_app()

        def override_get_db() -> Generator[Session, None, None]:
            yield db_session

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_session_factory] = lambda: session_factory
        return TestClient(app)

    return _make


@pytest.fixture()
def client(make_client: Callable[..., TestClient]) -> TestClient:
    """Default client (dry-run-only remediation, mock telemetry)."""
    return make_client()


@pytest.fixture()
def operator_headers() -> dict[str, str]:
    """Operator credentials."""
    return bearer(OPERATOR_TOKEN)


@pytest.fixture()
def approver_headers() -> dict[str, str]:
    """Approver credentials."""
    return bearer(APPROVER_TOKEN)


@pytest.fixture()
def viewer_headers() -> dict[str, str]:
    """Viewer credentials."""
    return bearer(VIEWER_TOKEN)


@pytest.fixture()
def webhook_headers() -> dict[str, str]:
    """Alertmanager webhook credentials."""
    return bearer(WEBHOOK_TOKEN)
