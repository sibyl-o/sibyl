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
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "models" / "registry.json"
BASELINE_DIR = REPO_ROOT / "data" / "backtests"

# Match the candidate-side window. Apples-to-apples requires identical
# values on both sides — keep ci_backtest_candidate.py's
# DEFAULT_BACKTEST_WINDOW_DAYS in sync.
BACKTEST_WINDOW_DAYS = 252


# ─── Per-domain backtester dispatch (F11) ──────────────────────────────────
# Each backend takes (domain, model_dir, window_days) and returns
# {metric_name: float, ...}. The CI harness in ci_backtest_candidate.py
# imports this same table so freeze + comparison run identically.
#
# Crypto: uses _run_walk_forward via WalkForwardLiveBacktester. Parquet
# layout (data/crypto/<SYMBOL>_<INTERVAL>.parquet) matches the generic
# loader. RiskManager refuses to start without SIBYL_RISK_OVERRIDE
# because the backtest config disables some risk layers (CVaR + feature-
# health); we set the override inline so the freeze is self-contained.
#
# Other domains TBD — see F11 in TODOS.md. Falling through to the
# crypto path is wrong for them (no parquet at the expected path), so
# they currently raise NotImplementedError rather than write a misleading
# all-zero baseline.


def _run_crypto(domain: str, model_dir: str, window_days: int) -> dict[str, float]:
    """Crypto backtest via _run_walk_forward + SIBYL_RISK_OVERRIDE."""
    from sibyl.autopilot.retrain_loop import _run_walk_forward

    prev = os.environ.get("SIBYL_RISK_OVERRIDE")
    os.environ["SIBYL_RISK_OVERRIDE"] = "baseline_freeze:F11-crypto-dispatch"
    try:
        metrics: dict[str, float] = _run_walk_forward(
            domain=domain, model_dir=model_dir, backtest_window_days=window_days
        )
    finally:
        if prev is None:
            os.environ.pop("SIBYL_RISK_OVERRIDE", None)
        else:
            os.environ["SIBYL_RISK_OVERRIDE"] = prev
    return metrics


def _run_equities(domain: str, model_dir: str, window_days: int) -> dict[str, float]:  # noqa: ARG001
    """Equities backtest via EquityBacktester (the real CLI-backed harness).

    Reuses the same code path as ``sibyl backtest equities --model <dir>``
    so the freeze and the operator-driven backtest produce identical
    metrics. Returns the BacktestResult dataclass fields that overlap
    with the canary gate's expected keys (sharpe, hit_rate, IR, etc.).
    Adds ``rank_ic`` etc. when available from the training metadata
    (the freeze-time backtest is walk-forward + can't recompute
    rank_ic without the validation set — pulls it from the registry
    metrics if present).
    """
    from datetime import date, timedelta

    from sibyl.domains.equities.backtest import BacktestConfig, EquityBacktester

    end = date.today()
    start = end - timedelta(days=window_days)

    config = BacktestConfig(
        top_n_stocks=20,
        rebalance_frequency_days=63,  # quarterly — matches production
        benchmark_ticker="VTI",
        transaction_cost_bps=5,
        equal_weight=True,
        use_regime=False,
    )
    bt = EquityBacktester(config=config, model_dir=model_dir, use_value_scorer=True)
    result = bt.run(start=start.isoformat(), end=end.isoformat())

    # Map BacktestResult → canary metric vocabulary. Keep all useful fields;
    # promotion_gate.decide is resilient to extra keys.
    return {
        "sharpe": float(result.sharpe_ratio),
        "hit_rate": float(result.hit_rate),
        "information_ratio": float(result.information_ratio),
        "annualized_return": float(result.annualized_return),
        "annualized_vol": float(result.annualized_vol),
        "max_drawdown": float(result.max_drawdown),
        "excess_return": float(result.excess_return),
        "tracking_error": float(result.tracking_error),
        "n_periods": float(result.n_periods),
    }


_HIT_RATE_ALIASES = ("win_accuracy", "accuracy", "win_auc", "auc", "directional_accuracy")


def _alias_hit_rate(metrics: dict[str, float]) -> dict[str, float]:
    """Project each domain's natural accuracy metric into ``hit_rate``.

    promotion_gate.decide expects ``hit_rate`` (the canary vocabulary
    that emerged from NFL + crypto). Sports use ``win_accuracy``,
    weather uses ``directional_accuracy``, economics uses
    ``directional_accuracy``. This is the one-line bridge.
    """
    if "hit_rate" not in metrics:
        for alias in _HIT_RATE_ALIASES:
            if alias in metrics:
                metrics["hit_rate"] = metrics[alias]
                break
    return metrics


def _metrics_for_entry(entry: dict) -> dict[str, float]:
    """Extract the gate-comparable metrics dict from a registry entry."""
    metrics_raw = entry.get("metrics") or {}
    metrics: dict[str, float] = {
        k: float(v) for k, v in metrics_raw.items() if isinstance(v, (int, float))
    }
    return _alias_hit_rate(metrics)


def _lift_from_registry(domain: str, model_dir: str, window_days: int) -> dict[str, float]:  # noqa: ARG001
    """Lift training metrics from registry.json for the given context.

    For domains where the production training already produces the right
    metric shape (sports = spread_mae/total_mae/win_accuracy, weather =
    crps/coverage, economics = brier/log_loss), running a fresh
    walk-forward backtest is wasteful + introduces gmk-side runtime
    dependencies (postgres data freshness, multi-hour XGBoost retrains).
    The training metrics already ARE the production-quality baseline —
    they're what the autopilot's promotion gate compares against.

    F11 realization: the "baseline" = "what does the registry say
    production produced when it was trained?". For sports/weather/
    economics that's the right and simplest answer.

    F11 follow-up (2026-05-23 substrate-activation): this function is
    called from both the baseline-freeze path AND the candidate-eval
    path (via ci_backtest_candidate). When called for the candidate,
    `model_dir` is the candidate's registered path — we need that
    entry's metrics, not production's. Match by ``path == model_dir``
    when ``model_dir`` is supplied; fall back to ``status="production"``
    when it isn't (legacy baseline-freeze callers without a path).

    Adds a ``hit_rate`` alias mapping from each domain's natural
    accuracy metric so promotion_gate.decide finds it.
    """
    with REGISTRY_PATH.open() as f:
        registry = json.load(f)
    # Pass 1 — match by exact path. Required for candidate-eval so the
    # gate compares apples-to-apples (candidate metrics, not production
    # metrics returned blindly).
    target = Path(model_dir).resolve() if model_dir else None
    if target is not None:
        for _model_id, entry in registry.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("domain") != domain:
                continue
            entry_path = entry.get("path")
            if entry_path and Path(entry_path).resolve() == target:
                return _metrics_for_entry(entry)
    # Pass 2 — fall back to the production entry for the domain. This
    # is the baseline-freeze use case.
    for _model_id, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("domain") == domain and entry.get("status") == "production":
            return _metrics_for_entry(entry)
    return {}


def _not_implemented(domain: str, *_args: Any, **_kwargs: Any) -> dict[str, float]:
    """Placeholder for domains awaiting per-backend wiring (equities, sports, weather, economics).

    Raises so the freeze script exits 1 with a clear message rather than
    silently writing a misleading baseline. Track per-domain wiring in
    TODOS.md F11 section.
    """
    raise NotImplementedError(
        f"F11: per-domain backtester for {domain!r} not yet wired. "
        "See TODOS.md F11 section for the per-domain dispatch plan "
        "(equities → sibyl backtest equities CLI; sports → "
        "NFL/MLB/NHLBacktester; weather → WeatherBacktester; economics "
        "→ EconomicsBacktester)."
    )


BACKTEST_DISPATCH: dict[str, Callable[..., dict[str, float]]] = {
    "crypto": _run_crypto,
    "equities": _run_equities,
    # Sports + weather + economics: lift production training metrics
    # directly from registry.json (these domains' training output IS the
    # gate-comparable metric set; running fresh walk-forward is wasteful
    # + needs gmk-side runtime deps). Candidate metrics ship the same
    # way at registration time, so apples-to-apples works.
    "nfl": _lift_from_registry,
    "mlb": _lift_from_registry,
    "nhl": _lift_from_registry,
    "weather": _lift_from_registry,
    "economics": _lift_from_registry,
    "futures": _not_implemented,
}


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

    backend = BACKTEST_DISPATCH.get(domain)
    if backend is None:
        print(
            f"freeze_baseline: no backend for domain={domain!r}",
            file=sys.stderr,
        )
        return 1

    print(
        f"freeze_baseline: domain={domain} model={prod['model_id']} "
        f"window={BACKTEST_WINDOW_DAYS}d — running {backend.__name__}...",
        file=sys.stderr,
    )
    try:
        metrics = backend(
            domain=domain,
            model_dir=model_path,
            window_days=BACKTEST_WINDOW_DAYS,
        )
    except NotImplementedError as exc:
        print(f"freeze_baseline: {exc}", file=sys.stderr)
        return 1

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
