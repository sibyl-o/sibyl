"""Integrity helpers for the deep-hedger eval report.

``eval.json`` is the **single artifact the ADR-005 §5 gate trusts** to decide
promotion: the training cycle (``scripts/run_deep_hedger_cycle.py``) produces it,
``sibyl.trading.hedging.hedger_gate`` consumes it. A corrupted or degenerate report
— NaN CVaR, an empty option chain, zero-vol paths, a partial write — must never read
as a *good* eval, because promote is the dangerous direction (it ships learned hedge
weights to the live path). These helpers keep the producer side honest:

- :func:`safe_improvement_pct` collapses a degenerate comparison to ``None`` (which
  the gate holds on) instead of emitting a meaningless or non-finite ratio.
- :func:`validate_eval_report` schema/finiteness-checks the report before it is
  trusted, so a broken trainer run can't write a plausible-looking file.
- :func:`atomic_write_json` writes via temp + ``os.replace`` so a crash mid-write
  can't leave a truncated file the gate later reads.

Pure-Python, no heavy deps — unit-testable in isolation from the training stack.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

# The keys the gate and dashboards rely on. ``improvement_pct`` may be ``None``.
EVAL_REQUIRED_KEYS = ("nn_cvar_95", "analytical_cvar_95", "improvement_pct", "n_paths", "n_steps")


def _finite(x: object) -> bool:
    """True only for a real, finite number. ``bool`` is an int subclass (a stray
    ``True`` would read as ``1.0``) and NaN/Inf are floats that slip ``isinstance``
    yet make ``<``/``>`` silently False — both excluded so the gate stays honest."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def safe_improvement_pct(nn_cvar: float, analytical_cvar: float) -> float | None:
    """CVaR₉₅-reduction % of the NN hedge vs the analytical baseline, or ``None``.

    Returns ``None`` when the comparison is degenerate: a non-finite input, or a
    non-positive analytical baseline (an empty option chain / zero-vol / NaN paths
    drive analytical CVaR to ≤0, where a ratio is meaningless). ``None`` propagates
    to the gate, which treats a missing improvement as below-margin and holds —
    fail-closed. A positive result means the NN reduced tail risk vs analytical.
    """
    if not _finite(nn_cvar) or not _finite(analytical_cvar) or analytical_cvar <= 0:
        return None
    return 100.0 * (analytical_cvar - nn_cvar) / analytical_cvar


def validate_eval_report(report: dict[str, Any]) -> tuple[bool, str]:
    """Schema + finiteness check for an eval report before it is trusted.

    Returns ``(ok, reason)`` — ``reason`` is empty when ``ok``. The two CVaR values
    must be finite and non-negative; ``improvement_pct`` may be ``None`` (a
    deliberately-degenerate comparison, per :func:`safe_improvement_pct`) but not
    NaN/Inf/non-numeric. Used producer-side to force a gate hold on a bad report.
    """
    missing = [k for k in EVAL_REQUIRED_KEYS if k not in report]
    if missing:
        return False, f"missing_keys:{missing}"
    for name in ("nn_cvar_95", "analytical_cvar_95"):
        v = report[name]
        if not _finite(v) or v < 0:
            return False, f"bad_{name}:{v!r}"
    imp = report["improvement_pct"]
    if imp is not None and not _finite(imp):
        return False, f"bad_improvement_pct:{imp!r}"
    return True, ""


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` to ``path`` atomically: a temp file in the same directory
    plus ``os.replace`` (an atomic rename on the same filesystem), so a crash
    mid-write can't leave a truncated ``eval.json`` the gate would later read.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp") as fh:
        json.dump(payload, fh, indent=2)
        tmp = fh.name
    os.replace(tmp, path)


__all__ = [
    "EVAL_REQUIRED_KEYS",
    "atomic_write_json",
    "safe_improvement_pct",
    "validate_eval_report",
]
