#!/usr/bin/env python3
"""Freeze production-model baseline backtest for the candidate gate (F4 / A13).

Operator-side companion to ``scripts/ci_backtest_candidate.py``. For a
given domain, this script:

  1. Finds the production model from ``models/registry.json``.
  2. Runs the same walk-forward backtest the CI harness will run for
     candidates (``_run_walk_forward`` from autopilot).
  3. Writes the result to
     ``data/backtests/<domain>_production_baseline.json``.

Once a baseline file exists, every PR that touches ``models/registry.json``
gets its candidates auto-backtested against that baseline by the
``candidate-backtest.yml`` workflow.

Re-baselining
=============
Should rarely happen. The baseline is **immutable on purpose** — the
point is to detect candidate-vs-frozen-prod drift. Re-baseline only when:

  * The production model is officially promoted (e.g. v7 → v8 → v9).
  * The backtest window definition changes (rare).

Each re-baseline run replaces the baseline JSON; commit it as part of
the promotion PR so future candidate diffs are against the new floor.

Usage
=====

::

    # On gmk (has full parquet data):
    cd /home/sibyl/sibyl
    set -a && . .env && set +a
    uv run python scripts/freeze_baseline.py --domain equities

    # All domains in one go:
    for d in equities crypto nfl mlb nhl weather economics; do
      uv run python scripts/freeze_baseline.py --domain "$d" || echo "FAIL $d"
    done

    git add data/backtests/
    git commit -m "data(backtests): freeze production baselines (F4)"

Skip cases (exits 0 with a clear message):
  * Domain has no production model in the registry (e.g. economics if it
    rotates Bayesian only). The CI harness will report NO_BASELINE for
    candidates in that domain — no information lost.
  * Production model artifact path doesn't exist on this machine. Same
    NO_BASELINE outcome on the CI side.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "models" / "registry.json"
BASELINE_DIR = REPO_ROOT / "data" / "backtests"

# Match the candidate-side window. Apples-to-apples requires identical
# values on both sides — keep ci_backtest_candidate.py's
# DEFAULT_BACKTEST_WINDOW_DAYS in sync.
BACKTEST_WINDOW_DAYS = 252


def _find_production(domain: str) -> dict | None:
    with REGISTRY_PATH.open() as f:
        registry = json.load(f)
    for model_id, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("domain") == domain and entry.get("status") == "production":
            entry["model_id"] = model_id  # echo back for output
            return entry
    return None


def freeze(domain: str) -> int:
    prod = _find_production(domain)
    if prod is None:
        print(
            f"freeze_baseline: no production model for domain={domain!r} — "
            "candidate gate will report NO_BASELINE; skipping",
            file=sys.stderr,
        )
        return 0

    model_path = prod.get("path")
    if not model_path or not Path(model_path).exists():
        print(
            f"freeze_baseline: production model path {model_path!r} not found "
            "on this machine. Run on a host with the full models/ tree (gmk).",
            file=sys.stderr,
        )
        return 0

    # F11 partial (audit 2026-05-21): some domains (notably crypto) have
    # production TOML configs that disable risk layers for paper-trading
    # ergonomics. RiskManager refuses to start with disabled layers unless
    # SIBYL_RISK_OVERRIDE is set. Baseline freeze is a legitimate
    # read-only backtest path — no orders placed, no live risk — so we
    # set the override token here. `setdefault` preserves any explicit
    # operator-set value (which would also flow through to the audit log).
    import os as _os

    _os.environ.setdefault("SIBYL_RISK_OVERRIDE", "baseline_freeze")

    from sibyl.autopilot.retrain_loop import _run_walk_forward

    print(
        f"freeze_baseline: domain={domain} model={prod['model_id']} "
        f"window={BACKTEST_WINDOW_DAYS}d — running walk-forward...",
        file=sys.stderr,
    )
    metrics = _run_walk_forward(
        domain=domain,
        model_dir=model_path,
        backtest_window_days=BACKTEST_WINDOW_DAYS,
    )

    if not metrics:
        print(
            f"freeze_baseline: walk-forward returned empty metrics for "
            f"{domain!r}. NaN run or no data in window — investigate before "
            "committing a baseline.",
            file=sys.stderr,
        )
        return 1

    # Guard: refuse to write all-zero baselines. _run_walk_forward returns
    # {sharpe: 0.0, hit_rate: 0.0} when WalkForwardLiveBacktester logs
    # "No historical data loaded for backtest" (look at the workflow logs
    # for the exact reason — most commonly the domain's data layout
    # doesn't match _load_<domain>_data's expectations; sports + weather
    # store in postgres, equities OHLC isn't where _load_equities_data
    # looks, etc.). A zero baseline is WORSE than no baseline because
    # every candidate would trivially "improve" against it.
    nonzero_count = sum(1 for v in metrics.values() if isinstance(v, (int, float)) and v != 0.0)
    if nonzero_count == 0:
        print(
            f"freeze_baseline: REFUSING to write all-zero baseline for "
            f"{domain!r} (metrics={metrics}). _run_walk_forward likely "
            "couldn't load this domain's historical data — F4 currently "
            "doesn't dispatch per-domain backtesters; see F11 in TODOS.md. "
            "Run with logging.INFO to confirm via the 'No historical data "
            "loaded' message.",
            file=sys.stderr,
        )
        return 1

    baseline = {
        "model_id": prod["model_id"],
        "domain": domain,
        "window_days": BACKTEST_WINDOW_DAYS,
        "computed_at": datetime.now(UTC).isoformat(),
        "metrics": metrics,
    }

    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    out_path = BASELINE_DIR / f"{domain}_production_baseline.json"
    out_path.write_text(json.dumps(baseline, indent=2) + "\n")
    print(f"freeze_baseline: wrote {out_path}", file=sys.stderr)
    print(f"  metrics: {metrics}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--domain",
        required=True,
        choices=["equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics", "futures"],
        help="Which domain's production model to baseline",
    )
    args = parser.parse_args(argv)
    return freeze(args.domain)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
