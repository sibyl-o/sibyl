#!/usr/bin/env python3
"""PR-gated candidate backtest harness (F4 / A13, v1.0 GA).

Pairs with ``scripts/detect_candidate_changes.py``. For each added or
status-modified model in the PR's ``models/registry.json`` diff:

  1. Load the frozen production baseline from
     ``data/backtests/<domain>_production_baseline.json``.
  2. Run a walk-forward backtest of the candidate against the *same*
     window the baseline was computed for, reusing
     ``sibyl.autopilot.retrain_loop._run_walk_forward``.
  3. Apply both gates from the existing autopilot:
     ``promotion_gate.decide()`` for the canary comparison + the gate's
     internal call to ``overfitting_gate.check_overfitting`` for PBO/DSR.
  4. Emit a structured per-candidate verdict to stdout (JSON list).

Verdict shape per candidate (one element of the list)::

    {
      "candidate_id": "equities_v9_20260510",
      "baseline_id": "equities_v7",
      "domain": "equities",
      "verdict": "GO" | "NO_GO" | "PARTIAL" | "NO_BASELINE" |
                 "INCOMPATIBLE_FEATURES" | "MISSING_MODEL_ARTIFACT" |
                 "BACKTEST_FAILED",
      "baseline_metrics": {...},
      "candidate_metrics": {...},
      "deltas": {...},               # relative per-metric
      "reason": "human-readable",    # from promotion_gate
      "gate_pass": true | false,
      "computed_at": "<iso-utc>",
    }

The wrapping workflow consumes this list to build the PR comment.

Exit codes:
  * 0 — all candidates either passed or are non-gating
        (NO_BASELINE / INCOMPATIBLE_FEATURES / MISSING_MODEL_ARTIFACT
        emit warnings but don't fail CI).
  * 1 — at least one candidate hit BACKTEST_FAILED. Forces investigation
        before merge.

Usage::

    uv run python scripts/ci_backtest_candidate.py \\
        --detection-json /tmp/detection.json \\
        --output /tmp/verdicts.json

If ``--output`` is omitted, JSON also lands on stdout. The detection JSON
is the structured output of ``detect_candidate_changes.py`` — pipe the
two together in the workflow.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "models" / "registry.json"
BASELINE_DIR = REPO_ROOT / "data" / "backtests"

# Walk-forward window in days. Matches the autopilot default + the
# baseline freeze script (scripts/freeze_baseline.py). Keep these in
# sync — apples-to-apples comparison requires the same window.
DEFAULT_BACKTEST_WINDOW_DAYS = 252


def _load_registry() -> dict[str, dict]:
    with REGISTRY_PATH.open() as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def _baseline_path(domain: str) -> Path:
    return BASELINE_DIR / f"{domain}_production_baseline.json"


def _load_baseline(domain: str) -> dict | None:
    """Return the frozen baseline JSON for the domain, or None when absent."""
    path = _baseline_path(domain)
    if not path.exists():
        return None
    try:
        with path.open() as f:
            data: dict = json.load(f)
            return data
    except (json.JSONDecodeError, OSError):
        return None


def _compute_deltas(
    baseline: dict[str, float],
    candidate: dict[str, float],
) -> dict[str, float]:
    """Relative per-metric delta (cand - base) / |base|. Shared with the
    promotion_gate's internal logic; we recompute here so the verdict
    can stand alone without importing promotion_gate's private helpers.
    """
    out: dict[str, float] = {}
    for key in set(baseline) & set(candidate):
        b = baseline.get(key)
        c = candidate.get(key)
        if not isinstance(b, (int, float)) or not isinstance(c, (int, float)):
            continue
        if b == 0:
            out[key] = 1.0 if c > 0 else (-1.0 if c < 0 else 0.0)
        else:
            out[key] = (c - b) / abs(b)
    return out


def _run_candidate_backtest(domain: str, model_dir: str) -> dict[str, float]:
    """Invoke the per-domain backtester via the F11 dispatch table.

    Reuses the same dispatch as ``scripts/freeze_baseline.py`` so the
    baseline and candidate metrics are computed by the same backend
    (same window, same code paths, same risk-override behavior).

    Imported lazily so this script remains importable in environments
    without the full sibyl install (e.g. for unit tests of the
    detection/verdict logic that mock out _run_candidate_backtest).
    """
    # Path-load the freeze_baseline module so we get the same dispatch
    # table without an extra import-time package surface.
    import importlib.util

    freeze_path = Path(__file__).resolve().parent / "freeze_baseline.py"
    spec = importlib.util.spec_from_file_location("freeze_baseline", freeze_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not import freeze_baseline.py at {freeze_path}")
    freeze_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(freeze_mod)

    backend = freeze_mod.BACKTEST_DISPATCH.get(domain)
    if backend is None:
        raise NotImplementedError(f"no backtest backend for domain={domain!r}")

    metrics: dict[str, float] = backend(
        domain=domain,
        model_dir=model_dir,
        window_days=DEFAULT_BACKTEST_WINDOW_DAYS,
    )
    return metrics


def _apply_gate(
    domain: str,
    baseline_metrics: dict[str, float],
    candidate_metrics: dict[str, float],
) -> tuple[bool, str]:
    """Run promotion_gate.decide; return (promote, reason).

    Loads the autopilot config from configs/autopilot.toml (so the
    min_improvement_pct + other thresholds match the live retrain loop).
    """
    from sibyl.autopilot.promotion_gate import decide
    from sibyl.autopilot.retrain_loop import AutopilotConfig

    config = AutopilotConfig.load(REPO_ROOT / "configs" / "autopilot.toml")
    decision = decide(baseline_metrics, candidate_metrics, config)
    return decision.promote, decision.reason


def evaluate_one(
    candidate_id: str,
    registry: dict[str, dict],
) -> dict[str, Any]:
    """Build one verdict dict for ``candidate_id``. Pure function
    over registry + filesystem — no stdout side effects."""
    now = datetime.now(UTC).isoformat()
    entry = registry.get(candidate_id) or {}
    domain = entry.get("domain")
    model_path = entry.get("path")

    base_verdict: dict[str, Any] = {
        "candidate_id": candidate_id,
        "baseline_id": None,
        "domain": domain,
        "verdict": "NO_GO",
        "baseline_metrics": {},
        "candidate_metrics": {},
        "deltas": {},
        "reason": "",
        "gate_pass": False,
        "computed_at": now,
    }

    if not domain:
        base_verdict["verdict"] = "MISSING_MODEL_ARTIFACT"
        base_verdict["reason"] = f"registry entry missing 'domain' for {candidate_id}"
        return base_verdict

    if not model_path or not Path(model_path).exists():
        base_verdict["verdict"] = "MISSING_MODEL_ARTIFACT"
        base_verdict["reason"] = (
            f"model path {model_path!r} does not exist on this runner — "
            "the gh-runner needs the parquet/artifact tree mounted at the "
            "registry's recorded path."
        )
        return base_verdict

    baseline = _load_baseline(domain)
    if baseline is None:
        base_verdict["verdict"] = "NO_BASELINE"
        base_verdict["reason"] = (
            f"data/backtests/{domain}_production_baseline.json missing — "
            "operator must run scripts/freeze_baseline.py for this domain "
            "before candidate backtests can compare against production."
        )
        return base_verdict

    base_verdict["baseline_id"] = baseline.get("model_id")
    baseline_metrics = {
        k: v for k, v in baseline.get("metrics", {}).items() if isinstance(v, (int, float))
    }
    base_verdict["baseline_metrics"] = baseline_metrics

    # Run the candidate backtest
    try:
        cand_metrics = _run_candidate_backtest(domain, model_path)
    except Exception as exc:  # noqa: BLE001 — any backtest crash is a verdict
        base_verdict["verdict"] = "BACKTEST_FAILED"
        base_verdict["reason"] = (
            f"backtest crashed: {type(exc).__name__}: {exc}\n"
            f"traceback: {traceback.format_exc().splitlines()[-3:]}"
        )
        return base_verdict

    base_verdict["candidate_metrics"] = cand_metrics

    if not cand_metrics:
        base_verdict["verdict"] = "BACKTEST_FAILED"
        base_verdict["reason"] = "backtest returned empty metrics dict (NaN run?)"
        return base_verdict

    # Compute deltas + apply gate
    deltas = _compute_deltas(baseline_metrics, cand_metrics)
    base_verdict["deltas"] = deltas

    try:
        promote, reason = _apply_gate(domain, baseline_metrics, cand_metrics)
    except Exception as exc:  # noqa: BLE001
        base_verdict["verdict"] = "BACKTEST_FAILED"
        base_verdict["reason"] = f"promotion_gate crashed: {type(exc).__name__}: {exc}"
        return base_verdict

    base_verdict["gate_pass"] = bool(promote)
    base_verdict["reason"] = reason
    # Partial: positive deltas but didn't clear all gate thresholds
    if promote:
        base_verdict["verdict"] = "GO"
    elif any(d > 0 for d in deltas.values()):
        base_verdict["verdict"] = "PARTIAL"
    else:
        base_verdict["verdict"] = "NO_GO"
    return base_verdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--detection-json",
        type=Path,
        required=True,
        help="Path to detect_candidate_changes.py output",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Where to write the verdicts JSON list (also printed to stdout)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log progress to stderr",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s: %(message)s",
        stream=sys.stderr,
    )

    detection = json.loads(args.detection_json.read_text())
    targets: list[str] = list(detection.get("added", []))
    for entry in detection.get("modified", []):
        targets.append(entry["model_id"])

    if not targets:
        logger.info("No candidate changes detected — nothing to backtest")
        verdicts: list[dict] = []
    else:
        registry = _load_registry()
        verdicts = [evaluate_one(model_id, registry) for model_id in targets]

    payload = json.dumps(verdicts, indent=2)
    if args.output:
        args.output.write_text(payload)
    print(payload)

    # Exit 1 only if any candidate hit BACKTEST_FAILED — NO_BASELINE +
    # INCOMPATIBLE_FEATURES + MISSING_MODEL_ARTIFACT are warnings, not
    # CI-blocking failures. NO_GO is informational (the gate says no)
    # but doesn't block CI either — operator decides whether to merge.
    return 1 if any(v.get("verdict") == "BACKTEST_FAILED" for v in verdicts) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
