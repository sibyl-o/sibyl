"""Simple RBAC API key authentication for the ops dashboard.

Keys are stored in environment variables:
- SIBYL_DASHBOARD_ADMIN_KEY: Full access (config changes, kill switch)
- SIBYL_DASHBOARD_ANALYST_KEY: Read-only access (positions, PnL, risk)
- SIBYL_DASHBOARD_PUBLIC_KEY: Health check only

If no keys are configured, all endpoints are open (backward compatible).

Roles form a hierarchy: ADMIN > ANALYST > PUBLIC.
A key configured for a higher role grants access to all lower-role endpoints.

Usage::

    from sibyl.monitoring.auth import Role, require_role

    @app.get("/api/positions")
    async def positions(role: Role = Depends(require_role(Role.ANALYST))):
        ...
"""

from __future__ import annotations

import hmac
import logging
import os
from enum import IntEnum
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Role hierarchy (IntEnum so comparisons work: ADMIN > ANALYST > PUBLIC)
# ---------------------------------------------------------------------------


class Role(IntEnum):
    """Dashboard access roles, ordered by privilege level."""

    PUBLIC = 0  # Health check only
    ANALYST = 1  # Read-only access to all data
    ADMIN = 2  # Full access including config and kill switch


# ---------------------------------------------------------------------------
# Key registry — maps env var → role
# ---------------------------------------------------------------------------

_ENV_KEY_MAP: list[tuple[str, Role]] = [
    ("SIBYL_DASHBOARD_ADMIN_KEY", Role.ADMIN),
    ("SIBYL_DASHBOARD_OPENCLAW_KEY", Role.ADMIN),
    ("SIBYL_DASHBOARD_ANALYST_KEY", Role.ANALYST),
    ("SIBYL_DASHBOARD_BROTHER_KEY", Role.ANALYST),
    ("SIBYL_DASHBOARD_PUBLIC_KEY", Role.PUBLIC),
]


def _load_key_table() -> dict[str, Role]:
    """Build key → role mapping from environment variables.

    Called once at import time, and can be refreshed via ``reload_keys()``.
    """
    table: dict[str, Role] = {}
    for env_var, role in _ENV_KEY_MAP:
        key = os.environ.get(env_var, "").strip()
        if key:
            table[key] = role
    return table


_key_table: dict[str, Role] = _load_key_table()

if not _key_table:
    logger.warning(
        "No dashboard API keys configured. Set SIBYL_DASHBOARD_ADMIN_KEY "
        "env var for authentication, or SIBYL_AUTH_DISABLED=1 for open access."
    )


def reload_keys() -> None:
    """Reload API keys from environment (for testing or hot-reload)."""
    global _key_table  # noqa: PLW0603
    _key_table = _load_key_table()


def auth_enabled() -> bool:
    """Return True if at least one API key is configured."""
    return len(_key_table) > 0


def resolve_role(api_key: str | None) -> Role | None:
    """Look up the role for a given API key.

    Returns None if the key is invalid or not found.
    Uses constant-time comparison to prevent timing attacks.
    """
    if not api_key:
        return None
    for candidate_key, role in _key_table.items():
        if hmac.compare_digest(api_key, candidate_key):
            return role
    return None


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------


def require_role(min_role: Role) -> Any:
    # Returns ``fastapi.Depends(...)`` which is a runtime sentinel, not
    # something mypy can model. Annotated as ``Any`` so route handlers
    # can write ``_role: Role = require_role(Role.X)`` without a
    # type-check assignment error (FastAPI substitutes the resolved
    # ``Role`` at request time).
    """FastAPI dependency factory that enforces a minimum role.

    If no API keys are configured (backward-compatible mode), all requests
    are granted the ADMIN role silently.

    The API key is read from the ``X-API-Key`` header.

    Usage::

        @app.get("/api/positions")
        async def positions(_role: Role = Depends(require_role(Role.ANALYST))):
            ...
    """
    from fastapi import Depends, HTTPException, Security
    from fastapi.security import APIKeyHeader, APIKeyQuery

    _header = APIKeyHeader(name="X-API-Key", auto_error=False)
    # Query-param fallback for iframes + WS — browsers can't set custom
    # headers on those, so the portal JS appends ?api_key=<key> instead.
    _query = APIKeyQuery(name="api_key", auto_error=False)

    async def _check_role(
        api_key_header: str | None = Security(_header),
        api_key_query: str | None = Security(_query),
    ) -> Role:
        api_key = api_key_header or api_key_query

        # No keys configured: check for explicit opt-out
        if not auth_enabled():
            if os.environ.get("SIBYL_AUTH_DISABLED") == "1":
                return Role.ADMIN
            # Fail-closed: deny access when keys are missing
            # without explicit opt-out. This prevents silent
            # open-access from a misconfigured deployment.
            raise HTTPException(
                status_code=503,
                detail=(
                    "Dashboard authentication not configured. "
                    "Set SIBYL_DASHBOARD_ADMIN_KEY env var, or "
                    "set SIBYL_AUTH_DISABLED=1 to allow open access."
                ),
            )

        role = resolve_role(api_key)
        if role is None:
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing API key",
            )
        if role < min_role:
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient permissions: requires {min_role.name}, got {role.name}",
            )
        return role

    return Depends(_check_role)  # type: ignore[no-any-return]
