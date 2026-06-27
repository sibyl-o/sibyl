"""Persisted correlation-stress state + observe-first wiring (#12 — wire correlation_stress).

`risk/correlation_stress.CorrelationShockTester` computes a book-level position-limit
multiplier (1.0 / 0.5 / 0.2) from cross-domain P&L correlation under an elevated-correlation
shock — but it was never wired (DARK_FORGOTTEN). This module is the bridge:

  - `compute_stress(pnl_matrix)` runs the tester (fit → shock → multiplier), fail-safe.
  - `scripts/correlation_stress_check.py` (weekly timer) builds the cross-domain P&L matrix
    and persists the multiplier to `data/correlation_stress.json`.
  - `RiskManager` reads `read_multiplier()` OBSERVE-FIRST: it logs the would-scale and only
    applies it to sizing when `enforce_correlation_stress` is on (default OFF), per
    docs/runbooks/enforce_gate_checklist.md.

Fail-safe: a missing / corrupt / stale state reads as multiplier **1.0** (no stress) — a
correlation-stress signal must never *create* a dormant book by silently shrinking the book.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 30 * 24 * 3600  # weekly cadence → expire after ~a month stale (fail-safe to 1.0)


def _state_path() -> Path:
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "correlation_stress.json"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "correlation_stress.json"
        cur = cur.parent
    return Path.cwd() / "data" / "correlation_stress.json"


def compute_stress(pnl_matrix: Any, config: Any | None = None) -> tuple[float, str, int]:
    """Fit the shock tester to a (T, N_domains) P&L matrix → (multiplier, intensity, n_domains).

    Fail-safe: any error / insufficient data → (1.0, "normal", 0). A correlation-stress
    miscalculation must never shrink the book on its own.
    """
    try:
        import numpy as np

        from sibyl.risk.correlation_stress import CorrelationShockTester

        mat = np.asarray(pnl_matrix, dtype=float)
        if mat.ndim != 2 or mat.shape[1] < 2:
            return 1.0, "normal", int(mat.shape[1]) if mat.ndim == 2 else 0
        tester = CorrelationShockTester(config)
        tester.fit(mat)
        tester.generate_shock_scenarios()
        return float(tester.limit_multiplier()), str(tester.stress_intensity()), int(mat.shape[1])
    except Exception:  # noqa: BLE001 — never let a stress miscalc shrink the book
        logger.warning("correlation_stress: compute failed → multiplier 1.0", exc_info=True)
        return 1.0, "normal", 0


def write_state(
    multiplier: float, intensity: str, *, n_domains: int, ttl_s: float = DEFAULT_TTL_S
) -> None:
    """Persist the computed multiplier atomically (observe artifact for the risk reader)."""
    global _mult_cache
    now = datetime.now(UTC)
    payload = {
        "multiplier": float(multiplier),
        "intensity": intensity,
        "n_domains": int(n_domains),
        "computed_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_s)).isoformat(),
    }
    path = _state_path()
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)
        # Bust the read cache: a fresh value was just written. The mtime-keyed
        # cache alone can serve a stale value when two writes land within the
        # filesystem's mtime resolution (a same-process write→read, e.g. tests or
        # a writer that also reads) — having the writer invalidate it makes
        # read_multiplier correct regardless of mtime granularity. Cross-process
        # hot-path readers never call write_state, so their stat()-cheap mtime
        # cache is unaffected.
        _mult_cache = None
    except OSError:
        logger.warning("correlation_stress: failed to write %s", path, exc_info=True)


def read_state() -> dict | None:
    path = _state_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        expires_at = datetime.fromisoformat(data["expires_at"])
        if expires_at.tzinfo is None:
            raise ValueError("naive expires_at")
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("correlation_stress: corrupt state %s → ignoring", path, exc_info=True)
        return None
    if not isinstance(data, dict) or datetime.now(UTC) >= expires_at:
        return None  # malformed or stale → fail-safe to no-stress
    return data


_mult_cache: tuple[float, float] | None = None  # (multiplier, state-file mtime)


def _read_multiplier_uncached() -> float:
    state = read_state()
    if not state:
        return 1.0
    try:
        return max(0.0, min(1.0, float(state["multiplier"])))
    except (KeyError, ValueError, TypeError):
        return 1.0


def read_multiplier() -> float:
    """Current position-limit multiplier in [0, 1]. Missing/corrupt/stale → 1.0 (no stress).

    Cached on the state-file mtime so the per-signal RiskManager read is a cheap stat()
    between the weekly writes (not a full read+parse on the hot path) while still picking
    up a new file immediately.
    """
    global _mult_cache
    path = _state_path()
    try:
        mtime = path.stat().st_mtime if path.exists() else 0.0
    except OSError:
        mtime = 0.0
    if _mult_cache is not None and _mult_cache[1] == mtime:
        return _mult_cache[0]
    val = _read_multiplier_uncached()
    _mult_cache = (val, mtime)
    return val
