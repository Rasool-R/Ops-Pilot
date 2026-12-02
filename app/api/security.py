"""API authentication and role-based authorization (fail-closed).

Credentials are configured through ``API_KEYS`` as comma-separated ``principal:role:token``
entries. Roles:

* ``viewer``   - read incidents, reports and lifecycle views;
* ``operator`` - viewer + ingest, investigate and execute approved remediation;
* ``approver`` - viewer + approve/reject proposals (identity comes from the credential,
  never from the request body).

If no credentials are configured every protected endpoint answers 503, never "open".
"""

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status

from app.config import Settings, get_settings, is_placeholder_secret
from app.policies.authorization import validate_human_approver_identity


class Role(StrEnum):
    """Authorization roles."""

    VIEWER = "viewer"
    OPERATOR = "operator"
    APPROVER = "approver"


@dataclass(frozen=True)
class Principal:
    """An authenticated caller."""

    name: str
    role: Role


def parse_api_keys(raw: str) -> list[tuple[Principal, str]]:
    """Parse ``principal:role:token`` entries; malformed entries raise ValueError."""
    entries: list[tuple[Principal, str]] = []
    for chunk in (c.strip() for c in raw.split(",")):
        if not chunk:
            continue
        parts = chunk.split(":", 2)
        if len(parts) != 3 or not all(p.strip() for p in parts):
            raise ValueError("API_KEYS entries must look like 'principal:role:token'.")
        name, role_raw, token = (p.strip() for p in parts)
        role = Role(role_raw.lower())
        if role is Role.APPROVER:
            ok, msg = validate_human_approver_identity(name)
            if not ok:
                raise ValueError(msg)
        entries.append((Principal(name=name, role=role), token))
    return entries


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def authenticate(
    authorization: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> Principal:
    """Resolve the caller from the bearer token using constant-time comparisons."""
    raw_keys = settings.API_KEYS.get_secret_value()
    try:
        entries = parse_api_keys(raw_keys)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API credentials are misconfigured.",
        ) from exc
    if not entries:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API credentials are not configured.",
        )

    supplied = _extract_bearer(authorization)
    if supplied is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    match: Principal | None = None
    for principal, token in entries:  # compare against every entry: no early exit
        if secrets.compare_digest(supplied.encode(), token.encode()):
            match = principal
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return match


def require_roles(*allowed: Role) -> Callable[..., Principal]:
    """Build a dependency that admits only the given roles."""

    def dependency(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
        if principal.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{principal.role.value}' may not perform this action.",
            )
        return principal

    return dependency


READ_ROLES = (Role.VIEWER, Role.OPERATOR, Role.APPROVER)
ViewerDep = Annotated[Principal, Depends(require_roles(*READ_ROLES))]
OperatorDep = Annotated[Principal, Depends(require_roles(Role.OPERATOR))]
ApproverDep = Annotated[Principal, Depends(require_roles(Role.APPROVER))]


def verify_webhook_credentials(
    settings: Settings,
    authorization: str | None,
    legacy_header: str | None,
) -> None:
    """Fail-closed webhook authentication (Authorization: Bearer, or legacy header)."""
    configured = settings.WEBHOOK_SHARED_SECRET.get_secret_value()
    if is_placeholder_secret(configured):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook authentication is not configured.",
        )
    supplied = _extract_bearer(authorization) or legacy_header
    if not supplied or not secrets.compare_digest(supplied.encode(), configured.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing webhook credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )
