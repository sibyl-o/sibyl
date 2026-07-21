"""Phase-0 de-risk gate for the crypto distributional forecaster (candidate_4).

Thin wiring over the already-built units: per asset, extract event-level forward-
return targets (returns_target.py), fit the unconditional vol-scaled Student-t
baseline (baseline.py) and check its tail calibration is not degenerate
(calibration.py), then ask whether a MINIMAL conditional model (conditional_headroom,
also baseline.py) beats that baseline's tail-weighted CRPS on a purged holdout.

The verdict answers one question: does conditional information about the TRADED
TAILS exist at all? If a majority of assets show real headroom over the
vol-scaled baseline, `"go"` — Phase 1 (a neural Student-t head) is worth building.
If not, `"stop"` — the conditional signal is not distinguishable from the
unconditional baseline, and the actionable levers are widening the horizon or
narrowing the traded tail, not rearchitecting the forecaster (see the plan's GATE
section). Read-only: writes exactly one research JSON, no model/registry/ledger
writes, no torch dependency.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.crypto.models.distributional.baseline import (
    UnconditionalBaseline,
    conditional_headroom,
)
from sibyl.domains.crypto.models.distributional.calibration import tail_calibration
from sibyl.domains.crypto.models.distributional.returns_target import (
    ReturnSamples,
    ewma_sigma,
    extract_return_targets,
)

_DEFAULT_TAIL_MONEYNESS: tuple[float, ...] = (0.87, 0.90, 1.10, 1.13)


def _asset_rationale(
    *,
    go_contribution: bool,
    baseline_degenerate: bool,
    delta: float,
    baseline_tail_crps: float,
    min_baseline_crps: float,
    rel_improve: float,
    min_rel_improve: float,
) -> str:
    if baseline_degenerate:
        return "unconditional baseline tail calibration is degenerate (non-finite tail_crps)"
    if go_contribution:
        return (
            f"conditional model SIGNIFICANTLY beats the unconditional baseline at the traded "
            f"tails: bootstrap CI-lower improvement {rel_improve:.1%} (delta={delta:.4g}) — "
            f"real exploitable tail signal beyond vol"
        )
    if baseline_tail_crps < min_baseline_crps:
        return (
            f"NO HEADROOM: the unconditional vol-scaled baseline is already near-perfect at "
            f"the traded tails (tail_crps={baseline_tail_crps:.3g} < floor {min_baseline_crps:g}) "
            f"— the brackets are effectively deterministic at this horizon (a move this far "
            f"~never happens), so no model can improve them"
        )
    return (
        f"conditional model does not SIGNIFICANTLY beat the baseline (delta={delta:.4g}, "
        f"bootstrap CI-lower rel_improve={rel_improve:.2%} < {min_rel_improve:.0%}) — the "
        f"apparent lift is not distinguishable from noise on overlapping-label data"
    )


def run_phase0(
    *,
    load_prices: Callable[[str], pd.DataFrame],
    assets: Sequence[str],
    lookback: int,
    horizon_bars: int,
    tail_moneyness: tuple[float, ...],
    feature_fn: Callable[[pd.DataFrame, np.ndarray], np.ndarray],
    min_baseline_crps: float = 1e-4,
    min_rel_improve: float = 0.02,
) -> dict[str, Any]:
    """Run the Phase-0 de-risk gate over `assets` and return a go/no-go report.

    Per asset: extract_return_targets -> UnconditionalBaseline.fit -> tail_calibration
    (baseline, in-sample degeneracy check) -> feature_fn (causal features) ->
    conditional_headroom (its own internal purged train/holdout split). Aggregate:
    verdict is "go" iff a MAJORITY of assets both beat the baseline
    (`headroom.beats_baseline`) AND have a finite (non-degenerate) baseline tail_crps;
    otherwise "stop" with a per-asset rationale.
    """
    if not assets:
        raise ValueError("run_phase0 requires at least one asset")

    embargo = horizon_bars  # purge exactly the label-horizon window at the split boundary
    per_asset: dict[str, Any] = {}
    go_votes = 0

    for asset in assets:
        prices = load_prices(asset)
        samples: ReturnSamples = extract_return_targets(
            prices, lookback=lookback, horizon_bars=horizon_bars
        )
        baseline = UnconditionalBaseline().fit(samples)
        base_params = [(baseline.loc, baseline.c, baseline.nu)] * len(samples.y)
        baseline_report = tail_calibration(
            spot=samples.spot,
            sigma_hat=samples.sigma_hat,
            y=samples.y,
            params=base_params,
            tail_moneyness=tail_moneyness,
        )
        baseline_degenerate = not math.isfinite(baseline_report.tail_crps)

        features = feature_fn(prices, samples.anchors)
        headroom = conditional_headroom(
            samples,
            features,
            embargo=embargo,
            tail_moneyness=tail_moneyness,
            horizon_bars=horizon_bars,
        )

        # A "go" needs a STATISTICALLY MEANINGFUL improvement, gated on the LOWER bound of
        # the block-bootstrap CI (not a raw point estimate — a point delta on overlapping
        # h-bar labels nearly-noise). And if the baseline is already near-perfect
        # (tail_crps below the floor), the brackets are effectively DETERMINISTIC at this
        # horizon (a 13% hourly move ~never happens → emp=0/1) → NO headroom → STOP. The
        # relative-improvement floor is applied to the CI LOWER bound so a tiny-but-
        # significant delta on a near-perfect baseline doesn't count.
        rel_improve_lo = (
            headroom.delta_ci_lo / headroom.baseline_tail_crps
            if headroom.baseline_tail_crps > 0
            else 0.0
        )
        go_contribution = bool(
            not baseline_degenerate
            and headroom.baseline_tail_crps >= min_baseline_crps
            and headroom.delta_ci_lo > 0.0
            and rel_improve_lo >= min_rel_improve
        )
        if go_contribution:
            go_votes += 1

        per_asset[asset] = {
            "n_samples": int(len(samples.y)),
            "baseline_params": {"loc": baseline.loc, "c": baseline.c, "nu": baseline.nu},
            "baseline_calibration": {
                "bins": baseline_report.bins,
                "pit_tail_ks": baseline_report.pit_tail_ks,
                "tail_crps": baseline_report.tail_crps,
                "n_tail": baseline_report.n_tail,
            },
            "baseline_degenerate": baseline_degenerate,
            "headroom": {
                "beats_baseline": headroom.beats_baseline,
                "baseline_tail_crps": headroom.baseline_tail_crps,
                "conditional_tail_crps": headroom.conditional_tail_crps,
                "delta": headroom.delta,
                "delta_ci_lo": headroom.delta_ci_lo,
                "delta_ci_hi": headroom.delta_ci_hi,
                "rel_improve_lo": rel_improve_lo,
            },
            "go_contribution": go_contribution,
            "rationale": _asset_rationale(
                go_contribution=go_contribution,
                baseline_degenerate=baseline_degenerate,
                delta=headroom.delta,
                baseline_tail_crps=headroom.baseline_tail_crps,
                min_baseline_crps=min_baseline_crps,
                rel_improve=rel_improve_lo,
                min_rel_improve=min_rel_improve,
            ),
        }

    n_assets = len(assets)
    is_majority = go_votes * 2 > n_assets
    verdict = "go" if is_majority else "stop"
    if verdict == "go":
        summary_rationale = (
            f"{go_votes}/{n_assets} assets show conditional tail signal beating the "
            "unconditional vol-scaled baseline — Phase 1 (a neural Student-t head) is "
            "worth building."
        )
    else:
        summary_rationale = (
            f"only {go_votes}/{n_assets} assets show conditional tail signal beating the "
            "unconditional vol-scaled baseline (majority required) — the conditional "
            "signal at the traded tails is not distinguishable from the unconditional "
            "baseline. Actionable levers are widening the horizon or narrowing the traded "
            "tail, not rearchitecting the forecaster. Phase 1 is not built."
        )

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "config": {
            "assets": list(assets),
            "lookback": lookback,
            "horizon_bars": horizon_bars,
            "tail_moneyness": list(tail_moneyness),
        },
        "assets": per_asset,
        "verdict": verdict,
        "summary": {
            "go_votes": go_votes,
            "n_assets": n_assets,
            "rationale": summary_rationale,
        },
    }


def _causal_features(
    prices: pd.DataFrame, anchors: np.ndarray, *, close_col: str = "close"
) -> np.ndarray:
    """Causal, vol-predictive feature set for `conditional_headroom`.

    Far-tail exceedance probability is driven by volatility, not the mean (see
    baseline.py's docstring and its `test_headroom_detects_scale_signal_and_rejects_noise`
    test), so the conditional model needs features that predict FORWARD vol — computed
    strictly from information available AT OR BEFORE each anchor bar (no look-ahead):
    lagged EWMA vol, a trailing realized high-low range, and trailing |return| momentum.
    """
    close = prices[close_col].to_numpy(float)
    n = len(close)
    log_returns = np.concatenate([[0.0], np.diff(np.log(close))])
    ewma_vol = ewma_sigma(log_returns, lam=0.94)

    high = prices["high"].to_numpy(float) if "high" in prices.columns else close
    low = prices["low"].to_numpy(float) if "low" in prices.columns else close
    with np.errstate(divide="ignore", invalid="ignore"):
        realized_range = np.where(close > 0, (high - low) / close, 0.0)
    realized_range = np.nan_to_num(realized_range, nan=0.0, posinf=0.0, neginf=0.0)
    range_ma = pd.Series(realized_range).rolling(10, min_periods=1).mean().to_numpy()

    abs_mom = pd.Series(np.abs(log_returns)).rolling(10, min_periods=1).mean().to_numpy()

    idx = np.clip(anchors, 0, n - 1)
    return np.column_stack([ewma_vol[idx], range_ma[idx], abs_mom[idx]])


def _json_safe(obj: Any) -> Any:
    # Non-finite floats (NaN/Inf) are not valid JSON per RFC-8259; map them to null
    # so downstream consumers with strict parsers can read the artifact.
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Crypto distributional Phase-0 de-risk gate (read-only go/no-go)"
    )
    ap.add_argument("--assets", default="BTC,ETH")
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--lookback", type=int, default=30)
    ap.add_argument("--horizon-bars", type=int, required=True)
    ap.add_argument(
        "--tail-moneyness",
        default=",".join(str(m) for m in _DEFAULT_TAIL_MONEYNESS),
        help="comma-separated moneyness levels (spot-relative) to evaluate the far tails at",
    )
    ap.add_argument("--data-dir", default="data/crypto")
    ap.add_argument("--out-dir", default="data/research")
    ap.add_argument(
        "--price-lookback-bars",
        type=int,
        default=20000,
        help="bars of history for the baseline fit. Phase-0 is a TRAINING task and needs a "
        "LONG history for enough far-tail events — NOT the small serve-parity window.",
    )
    args = ap.parse_args(argv)

    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore

    assets = tuple(a.strip().upper() for a in args.assets.split(",") if a.strip())
    tail_moneyness = tuple(float(x) for x in args.tail_moneyness.split(","))

    store = CryptoDataStore(args.data_dir)
    price_service = CryptoPriceService(store, interval=args.interval)
    # Phase-0 fits the baseline on a LONG history (many far-tail events), not the small
    # serve-parity window — the 300-extra default was far too few (~300 samples → ~0
    # realized far-tail moves → noise-level delta). Fetch --price-lookback-bars.
    price_bars = max(args.price_lookback_bars, args.lookback + args.horizon_bars + 300)

    def load_prices(asset: str) -> pd.DataFrame:
        df = price_service.get_prices(asset, lookback_bars=price_bars)
        df.attrs["asset"] = asset
        return df

    rep = run_phase0(
        load_prices=load_prices,
        assets=assets,
        lookback=args.lookback,
        horizon_bars=args.horizon_bars,
        tail_moneyness=tail_moneyness,
        feature_fn=_causal_features,
    )

    as_of = datetime.now(UTC)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"crypto_distributional_phase0_{as_of.strftime('%Y%m%dT%H%M%SZ')}.json"
    out.write_text(json.dumps(_json_safe(rep), indent=1, default=str) + "\n")

    print(f"\ncrypto distributional Phase-0 -> {out}")
    print(f"  verdict: {rep['verdict']} -- {rep['summary']['rationale']}")
    for asset, r in rep["assets"].items():
        h = r["headroom"]
        print(
            f"  {asset:6s} go={r['go_contribution']} delta={h['delta']:.4g} "
            f"CI=[{h['delta_ci_lo']:.4g}, {h['delta_ci_hi']:.4g}] "
            f"base_crps={h['baseline_tail_crps']:.4g}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
