"""Scoped, TTL'd, control-plane-safe data-quality halt (#1080-A rewrite).

Replaces the original #1080 GLOBAL data_quality kill-switch. The original:
  - used a single UNSCOPED key — an equities-data fault blocked EVERY domain
    (crypto/nfl/mlb/nhl/weather/econ/futures), paper AND live;
  - blocked the CONTROL PLANE (`sibyl run` / `sibyl train`) — disabling the very
    tools needed to recover;
  - had NO TTL — if the clear-run failed, the halt latched indefinitely = a
    cross-domain dormant book, the system's #1 failure mode.

This halt is PER-DOMAIN (within a per-env namespace), gates ONLY signal approval
in RiskManager (never run/train/settlement/queue consumers), AUTO-EXPIRES via a
TTL so a missed clear can't hang the book, and honors an operator override env
var. The RiskManager reader is default-OFF / observe — see
``RiskManagerConfig.enforce_data_quality_halt``.

State: ``data/data_quality_halts/{env}__{domain}.halted`` — a JSON object
``{domain, env, reason, halted_at, expires_at}``. Existence + unexpired = halted.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 6 * 3600  # auto-expire: a missed clear-run cannot hang the book
_OVERRIDE_ENV = "SIBYL_DATA_QUALITY_OVERRIDE"  # =1 → is_halted always False (operator escape)
_UNSAFE = re.compile(r"[^a-z0-9]+")


def _slug(s: str) -> str:
    return _UNSAFE.sub("-", (s or "unknown").strip().lower()).strip("-") or "unknown"


def _halt_dir() -> Path:
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "data_quality_halts"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "data_quality_halts"
        cur = cur.parent
    return Path.cwd() / "data" / "data_quality_halts"


def _halt_path(domain: str, env: str) -> Path:
    return _halt_dir() / f"{_slug(env)}__{_slug(domain)}.halted"


def set_halt(
    domain: str, *, env: str = "paper", reason: str = "", ttl_s: float = DEFAULT_TTL_S
) -> bool:
    """Set/refresh a scoped data-quality halt.

    Returns True if NEWLY halted (was not already active), False if it refreshed
    an existing live halt — lets the caller alert-once and avoid re-trigger spam.
    """
    already = is_halted(domain, env=env, _check_override=False)
    now = datetime.now(UTC)
    payload = {
        "domain": domain,
        "env": env,
        "reason": reason,
        "halted_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_s)).isoformat(),
    }
    path = _halt_path(domain, env)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)  # atomic — a reader never sees a partial file
    except OSError:
        logger.warning("data_quality_halt: failed to write %s", path, exc_info=True)
        return False
    if not already:
        logger.warning(
            "data_quality halt SET domain=%s env=%s reason=%s ttl_s=%s", domain, env, reason, ttl_s
        )
    return not already


def clear_halt(domain: str, *, env: str = "paper") -> bool:
    """Remove a scoped halt. Returns True if a halt file was removed."""
    path = _halt_path(domain, env)
    if path.exists():
        try:
            path.unlink()
            logger.info("data_quality halt CLEARED domain=%s env=%s", domain, env)
            return True
        except OSError:
            logger.warning("data_quality_halt: failed to clear %s", path, exc_info=True)
    return False


def is_halted(domain: str, *, env: str = "paper", _check_override: bool = True) -> bool:
    """True iff a non-expired scoped halt exists and no operator override is set.

    Fails OPEN (not halted) on a missing/corrupt/expired file — a data-quality
    halt is a quality signal, not an account-safety stop, and failing closed here
    is what produces the indefinite dormant book this rewrite exists to prevent.
    """
    override = os.environ.get(_OVERRIDE_ENV, "").strip().lower()
    if _check_override and override in ("1", "true", "yes"):
        return False
    path = _halt_path(domain, env)
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text())
        expires_at = datetime.fromisoformat(data["expires_at"])
        if expires_at.tzinfo is None:  # legacy/naive timestamp → can't compare to UTC
            raise ValueError("naive expires_at")
    except (OSError, ValueError, KeyError, TypeError):
        # Atomic writes make partial files impossible, so a corrupt file here is a
        # real anomaly. Fail OPEN (a data-quality halt is a quality signal, not an
        # account stop — failing closed would dormant-book the domain) but log LOUDLY.
        logger.error(
            "data_quality_halt: corrupt halt file %s → treating as not halted", path, exc_info=True
        )
        return False
    if datetime.now(UTC) >= expires_at:
        try:  # TTL expired — a missed clear-run can't hang the book.
            path.unlink()
        except OSError:
            pass
        logger.info("data_quality halt EXPIRED (ttl) domain=%s env=%s", domain, env)
        return False
    return True


def active_halts() -> list[dict]:
    """All currently-active (non-expired) halts — for the dashboard/status."""
    out: list[dict] = []
    d = _halt_dir()
    if not d.exists():
        return out
    now = datetime.now(UTC)
    for p in sorted(d.glob("*.halted")):
        try:
            data = json.loads(p.read_text())
            if now < datetime.fromisoformat(data.get("expires_at", "")):
                out.append(data)
        except (OSError, ValueError, KeyError):
            continue
    return out
