"""Operational documentation exists and configuration templates contain no real secrets."""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_env_example_and_operational_docs_exist_without_secrets() -> None:
    env_text = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for doc in ("security", "deployment", "troubleshooting", "telemetry-contracts"):
        assert (PROJECT_ROOT / "docs" / f"{doc}.md").exists(), doc
    assert "sk-proj-" not in env_text
    assert "lsv2_pt_" not in env_text
    assert "<CHANGE_ME_" in env_text
    assert "local_dev_password" not in env_text
    for required in ("API_KEYS=", "WEBHOOK_SHARED_SECRET=", "SIMULATOR_ADMIN_TOKEN="):
        assert required in env_text


def test_secrets_bootstrap_generates_unique_values_and_never_leaves_placeholders() -> None:
    from scripts.init_local_secrets import build_env

    template = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    first, webhook_a = build_env(template)
    second, webhook_b = build_env(template)
    assert "<CHANGE_ME_" not in first
    assert webhook_a and webhook_a != webhook_b
    assert webhook_a in first
    assert first != second


def test_gitignore_and_dockerignore_exclude_secrets() -> None:
    for name in (".gitignore", ".dockerignore"):
        content = (PROJECT_ROOT / name).read_text(encoding="utf-8")
        assert ".env" in content
        assert ".secrets/" in content


def test_deployment_doc_covers_backup_and_restore() -> None:
    text = (PROJECT_ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    assert "pg_dump" in text
    assert "pg_restore" in text
