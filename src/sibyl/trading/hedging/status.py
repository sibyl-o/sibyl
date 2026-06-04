"""Deep-hedger operational status for the ops dashboard (ADR-012).

Folds the per-underlying training-cycle log + on-disk weight presence into a
single dict the dashboard renders. File-based and dependency-light so it is
unit-testable without a FastAPI app context — the portal route is a thin wrapper.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_LOG = "data/deep_hedger_cycle.jsonl"
_DEFAULT_MODELS_ROOT = "models/deep_hedge"


def _latest_per_underlying(log_path: Path) -> dict[str, dict[str, Any]]:
    """Last JSONL cycle record keyed by underlying (later lines win)."""
    latest: dict[str, dict[str, Any]] = {}
    if not log_path.is_file():
        return latest
    for line in log_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        u = rec.get("underlying")
        if isinstance(u, str):
            latest[u.upper()] = rec
    return latest


def deep_hedger_status(
    *,
    cycle_log_path: str | Path = _DEFAULT_LOG,
    models_root: str | Path = _DEFAULT_MODELS_ROOT,
) -> dict[str, Any]:
    """Summarize deep-hedger gate + promotion state per underlying.

    Returns a dict with ``underlyings`` (per-underlying detail), ``any_promoted``,
    and ``log_present``. Each underlying merges its last cycle record with live
    ``hedge_weights.json`` presence so the dashboard shows whether the OCaml
    strategy / futures host is actually on the NN path or the analytical fallback.
    """
    log_path = Path(cycle_log_path)
    root = Path(models_root)
    records = _latest_per_underlying(log_path)

    # Union of underlyings seen in the log and on disk.
    on_disk = {p.name.upper() for p in root.glob("*") if p.is_dir()} if root.is_dir() else set()
    underlyings = sorted(set(records) | on_disk)

    out: dict[str, Any] = {}
    any_promoted = False
    for u in underlyings:
        rec = records.get(u, {})
        ev = rec.get("eval", {}) if isinstance(rec.get("eval"), dict) else {}
        gate = rec.get("gate", {}) if isinstance(rec.get("gate"), dict) else {}
        calib = rec.get("calibration", {}) if isinstance(rec.get("calibration"), dict) else {}
        prod_present = (root / u / "hedge_weights.json").is_file()
        any_promoted = any_promoted or prod_present
        out[u] = {
            "active_path": "nn" if prod_present else "analytical_fallback",
            "prod_weights_present": prod_present,
            "gate_passed": gate.get("passed"),
            "gate_reason": gate.get("reason"),
            "promoted": rec.get("promoted"),
            "registered": rec.get("registered"),
            "nn_cvar_95": ev.get("nn_cvar_95"),
            "analytical_cvar_95": ev.get("analytical_cvar_95"),
            "improvement_pct": ev.get("improvement_pct"),
            "calibration_source": calib.get("source"),
            "calibrated": calib.get("calibrated"),
            "last_run_ts": rec.get("ts"),
        }

    return {
        "underlyings": out,
        "any_promoted": any_promoted,
        "log_present": log_path.is_file(),
    }


__all__ = ["deep_hedger_status"]
