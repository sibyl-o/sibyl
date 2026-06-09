"""Sentry observability: initialization + secret scrubbing.

Kept separate from ``log_config`` so the security-critical scrubber is a pure,
isolated, unit-testable function. ``init_sentry`` is idempotent, DSN-gated, and
fail-soft — a missing ``sentry-sdk`` dependency or an unset ``SENTRY_DSN`` must
never crash a trading daemon.

Wiring: ``log_config.configure_logging`` calls ``init_sentry()`` at the end, so
every daemon that configures logging at entry gets Sentry with one gated call.

Config (all via env, all optional):
    SENTRY_DSN                  enable; unset/blank = disabled (no-op)
    SENTRY_ENVIRONMENT          default: SIBYL_ENV, else hostname
    SENTRY_TRACES_SAMPLE_RATE   default: 0.1 (0 disables performance tracing)
    SENTRY_RELEASE              default: installed package version, else None
"""

from __future__ import annotations

import logging
import os
import socket
from typing import Any, cast

logger = logging.getLogger(__name__)

_INITIALIZED = False

_REDACTED = "[redacted]"

# Sibyl-specific secret env-var names (exact match, case-insensitive). Sentry's
# built-in scrubbing keys off generic names; these are the ones it would miss.
_SECRET_EXACT: frozenset[str] = frozenset(
    name.lower()
    for name in (
        "KALSHI_PRIVATE_KEY",
        "KALSHI_KEY_ID",
        "PUBLIC_API_SECRET",
        "PUBLIC_ACCOUNT_ID",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "FIRECRAWL_API_KEY",
        "GREPTILE_API_KEY",
        "ANTHROPIC_API_KEY",
        "POLYMARKET_API_KEY",
        "POLYMARKET_API_SECRET",
        "POLYMARKET_PASSPHRASE",
        "KRAKEN_API_KEY",
        "KRAKEN_API_SECRET",
        "DB_PASSWORD",
        "DATABASE_URI",
        "DATABASE_URL",
    )
)

# Generic substrings — catch anything secret-shaped regardless of prefix.
_SECRET_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "private_key",
    "dsn",
)


def _is_secret_key(key: str) -> bool:
    k = key.lower()
    if k in _SECRET_EXACT:
        return True
    return any(sub in k for sub in _SECRET_SUBSTRINGS)


def _scrub(obj: Any) -> Any:
    """Recursively redact secret-named keys anywhere in a nested structure."""
    if isinstance(obj, dict):
        return {
            k: (_REDACTED if isinstance(k, str) and _is_secret_key(k) else _scrub(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _scrub_event(event: dict[str, Any], hint: Any = None) -> dict[str, Any]:
    """Sentry ``before_send`` hook: redact secrets from extra/contexts/frame locals.

    Recurses the whole event, so a secret-named variable captured in an exception
    stack frame's ``vars`` is redacted just like one in ``extra``.
    """
    return cast("dict[str, Any]", _scrub(event))


def _resolve_environment() -> str:
    env = os.environ.get("SENTRY_ENVIRONMENT") or os.environ.get("SIBYL_ENV")
    return env or socket.gethostname()


def _resolve_release() -> str | None:
    release = os.environ.get("SENTRY_RELEASE")
    if release:
        return release
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("sibyl")
    except PackageNotFoundError:
        return None


def _sentry_init_kwargs(dsn: str) -> dict[str, Any]:
    return {
        "dsn": dsn,
        "environment": _resolve_environment(),
        "release": _resolve_release(),
        "traces_sample_rate": float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
        "send_default_pii": False,
        "before_send": _scrub_event,
        "before_send_transaction": _scrub_event,
    }


def _sentry_integrations() -> list[Any]:
    """Build integrations, tolerating an absent sentry-sdk (returns [])."""
    try:
        from sentry_sdk.integrations.asyncio import AsyncioIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration
    except ImportError:
        return []
    # event_level=ERROR turns existing ERROR logs (~145 loggers) into Sentry events;
    # INFO breadcrumbs give context. FastApiIntegration auto-enables for the dashboard.
    return [
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        AsyncioIntegration(),
    ]


def init_sentry(sdk_module: Any = None) -> bool:
    """Initialize Sentry if ``SENTRY_DSN`` is set. Idempotent and fail-soft.

    Returns True when Sentry is (or already was) initialized, False when disabled
    or unavailable. ``sdk_module`` is an injection seam for tests; production passes
    the lazily-imported ``sentry_sdk``.
    """
    global _INITIALIZED
    if _INITIALIZED:
        return True

    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False

    sdk = sdk_module
    if sdk is None:
        try:
            import sentry_sdk
        except ImportError:
            logger.warning(
                "SENTRY_DSN set but sentry-sdk not installed; "
                "observability disabled (pip install sibyl[observability])"
            )
            return False
        sdk = sentry_sdk

    sdk.init(integrations=_sentry_integrations(), **_sentry_init_kwargs(dsn))
    _INITIALIZED = True
    logger.info(
        "sentry_initialized environment=%s release=%s",
        _resolve_environment(),
        _resolve_release(),
    )
    return True
