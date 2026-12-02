"""CI workflow and governance files enforce the documented quality gates."""

from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CI = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"


def _workflow() -> dict[str, object]:
    loaded: dict[str, object] = yaml.safe_load(CI.read_text(encoding="utf-8"))
    return loaded


def test_ci_has_all_required_jobs_and_least_privilege() -> None:
    wf = _workflow()
    assert wf["permissions"] == {"contents": "read"}
    jobs = wf["jobs"]
    assert isinstance(jobs, dict)
    assert {"quality", "monitoring", "postgres", "security", "container"} <= set(jobs)


def test_quality_job_runs_the_full_gate_set() -> None:
    text = CI.read_text(encoding="utf-8")
    for command in (
        "ruff check .",
        "ruff format --check .",
        "mypy app tests evaluation scripts",
        'pytest -m "not postgres"',
        "python -m evaluation.run_eval",
        "scripts.verify_mvp_readiness",
        "docker compose config -q",
    ):
        assert command in text, f"missing CI gate: {command}"


def test_postgres_job_runs_real_migration_and_integration_tests() -> None:
    text = CI.read_text(encoding="utf-8")
    assert "postgres:16-alpine" in text
    assert "pytest -m postgres" in text
    assert "alembic upgrade head" in text
    assert "schema_status" in text


def test_monitoring_security_and_container_gates_exist() -> None:
    text = CI.read_text(encoding="utf-8")
    for needle in (
        "promtool",
        "test rules",
        "amtool",
        "check-config",
        "pip-audit",
        "docker build",
        "trivy-action",
        "alembic heads",
    ):
        assert needle in text, f"missing: {needle}"


def test_github_governance_files() -> None:
    codeowners = (PROJECT_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert "/docker-compose.yaml" in codeowners
    assert "docker-compose.yml" not in codeowners
    for path in ("/tests/security/", "/tests/integration/", "/tests/scenarios/", "/app/simulator/"):
        assert path in codeowners

    pr_content = (PROJECT_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    assert "Database & Migration Impact" in pr_content
    assert "Security Review" in pr_content
    assert (PROJECT_ROOT / ".github" / "ISSUE_TEMPLATE" / "task.md").exists()
    assert (PROJECT_ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.md").exists()
