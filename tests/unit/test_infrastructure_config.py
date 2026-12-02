"""Dockerfile and docker-compose structural/security requirements."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
    )
    return loaded


def test_dockerfile_hardening_and_packaged_assets() -> None:
    content = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER opspilot" in content
    assert "HEALTHCHECK" in content
    assert "/api/v1/health" in content
    # migrations and runbooks must be inside the image (the old image shipped neither)
    assert "COPY alembic.ini" in content
    assert "COPY alembic ./alembic" in content
    assert "COPY runbooks ./runbooks" in content
    assert "RUNBOOKS_DIR=/app/runbooks" in content


def test_compose_runs_migrations_before_the_app_and_has_no_insecure_defaults() -> None:
    compose = _compose()
    services = compose["services"]
    assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
    depends = services["opspilot-app"]["depends_on"]
    assert depends["migrate"]["condition"] == "service_completed_successfully"
    assert depends["ecomm-simulator"]["condition"] == "service_healthy"

    raw = (PROJECT_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
    assert "local_dev_password" not in raw
    for var in ("POSTGRES_PASSWORD", "API_KEYS", "WEBHOOK_SHARED_SECRET", "SIMULATOR_ADMIN_TOKEN"):
        assert re.search(rf"\$\{{{var}:\?", raw), f"{var} must be required (no default)"


def test_compose_healthchecks_limits_volumes_and_hardening() -> None:
    compose = _compose()
    services = compose["services"]
    assert services["postgres"]["image"] == "postgres:16-alpine"
    assert "pg_isready" in str(services["postgres"]["healthcheck"])
    assert "postgres_data" in compose["volumes"]
    for name in ("postgres", "ecomm-simulator", "prometheus", "alertmanager", "opspilot-app"):
        assert "limits" in services[name]["deploy"]["resources"], name
    for name in ("migrate", "ecomm-simulator", "prometheus", "alertmanager", "opspilot-app"):
        svc = services[name]
        assert svc["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in svc["security_opt"], name
    for name in ("migrate", "ecomm-simulator", "opspilot-app"):
        assert services[name]["read_only"] is True, name
    assert "--web.enable-lifecycle" not in services["prometheus"]["command"]
    # Compose rejects `pids_limit` together with deploy.resources.limits; use limits.pids only.
    for name, svc in services.items():
        assert "pids_limit" not in svc, name
    for name in ("migrate", "ecomm-simulator", "prometheus", "alertmanager", "opspilot-app"):
        assert services[name]["deploy"]["resources"]["limits"]["pids"] == 256, name


def test_compose_binds_ports_to_localhost_and_uses_real_telemetry_by_default() -> None:
    compose = _compose()
    for name, svc in compose["services"].items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} exposes {port} on all interfaces"
    env = compose["services"]["opspilot-app"]["environment"]
    assert env["USE_MOCK_TELEMETRY"].endswith(":-false}")
    assert env["REMEDIATION_EXECUTOR"].endswith(":-simulator}")
    assert env["REMEDIATION_DRY_RUN_ONLY"].endswith(":-true}")
    assert "webhook_token" in compose["secrets"]


def test_prometheus_rule_file_path_matches_the_compose_mount() -> None:
    """Regression: prometheus.yaml referenced alert_rules.yml while the mount was .yaml."""
    prom = yaml.safe_load((PROJECT_ROOT / "monitoring" / "prometheus.yaml").read_text("utf-8"))
    mounts = " ".join(_compose()["services"]["prometheus"]["volumes"])
    for rule_file in prom["rule_files"]:
        assert f"{rule_file}:ro" in mounts, f"{rule_file} is not mounted into the container"


def test_compose_host_ports_are_overridable_and_dockerignore_excludes_secrets() -> None:
    """Regression: a fixed host port (8001) made `up` fail when the port was already taken."""
    services = _compose()["services"]
    expected = {
        "ecomm-simulator": "${SIMULATOR_PORT:-8001}:8001",
        "prometheus": "${PROMETHEUS_PORT:-9090}:9090",
        "alertmanager": "${ALERTMANAGER_PORT:-9093}:9093",
    }
    for name, mapping in expected.items():
        assert f"127.0.0.1:{mapping}" in services[name]["ports"], name
    ignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert ".secrets/" in ignore
    assert "tmp/" in ignore


def test_settings_in_tests_ignore_local_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a developer's real LLM key in .env must never leak into the test run."""
    from app.agents.llm import build_synthesizer
    from app.config import Settings

    (tmp_path / ".env").write_text("LLM_API_KEY=gsk_realisticfakekey123456\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert build_synthesizer(Settings()) is None
