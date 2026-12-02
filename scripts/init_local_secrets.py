"""Generate a local `.env` (random secrets) and the Alertmanager webhook secret file.

Usage: python scripts/init_local_secrets.py [--force]

* Copies `.env.example` to `.env`, replacing every `<CHANGE_ME_*>` placeholder with a random value.
* Writes `.secrets/webhook_token` (mounted by docker compose as a secret for Alertmanager).
* Refuses to overwrite an existing `.env` unless `--force` is given. Secrets are never printed.
"""

import argparse
import re
import secrets
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDER = re.compile(r"<CHANGE_ME_([A-Z0-9_]+)>")


def _token() -> str:
    return secrets.token_urlsafe(32)


def build_env(template: str) -> tuple[str, str]:
    """Return (env_text, webhook_secret) with all placeholders replaced consistently."""
    values: dict[str, str] = {}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        values.setdefault(name, _token())
        return values[name]

    env_text = PLACEHOLDER.sub(replace, template)
    webhook = values.get("WEBHOOK_SECRET", "")
    return env_text, webhook


def main(argv: list[str] | None = None) -> int:
    """Create `.env` and `.secrets/webhook_token`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="overwrite an existing .env")
    args = parser.parse_args(argv)

    env_path = ROOT / ".env"
    if env_path.exists() and not args.force:
        print(".env already exists; use --force to regenerate (this rotates all secrets).")
        return 1

    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    env_text, webhook_secret = build_env(template)
    if not webhook_secret:
        print("Template has no <CHANGE_ME_WEBHOOK_SECRET> placeholder.", file=sys.stderr)
        return 2

    env_path.write_text(env_text, encoding="utf-8")
    env_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    secrets_dir = ROOT / ".secrets"
    secrets_dir.mkdir(exist_ok=True)
    token_path = secrets_dir / "webhook_token"
    token_path.write_text(webhook_secret, encoding="utf-8")
    # World-readable on purpose: the Alertmanager container user (nobody) must read the bind mount.
    token_path.chmod(0o644)
    print("Wrote .env and .secrets/webhook_token with freshly generated secrets.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
