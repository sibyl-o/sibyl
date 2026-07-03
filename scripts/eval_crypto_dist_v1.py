#!/usr/bin/env python3
"""Evaluate the S4 distributional challenger (``crypto_dist_v1``), RPS-native.

Two modes:

``--mode synthetic`` (default)
    Scores the walk-forward held-out quantile predictions written by
    ``scripts/train_crypto_dist_v1.py`` on Kalshi-shaped SYNTHETIC bracket
    ladders (pre-registered geometry: ``dist_eval.synthetic_ladder``).
    Baselines: the NAIVE trailing-30d historical bracket-frequency
    distribution (panel requirement). The incumbent v16b and the market
    ladder are NOT scoreable here (v16b's feature pipeline is per-bracket
    binary and market quotes don't exist for synthetic ladders) — that
    comparison is what ``--mode ledger`` is for, and the gap is documented
    in the report rather than papered over.

``--mode ledger``
    Scores REAL settled Kalshi events from ``alpha_event_ledger``:
    challenger (CDF rebuilt from point-in-time features at ``predicted_at``),
    the incumbent's actually-recorded PMF (``--incumbent-model-id``,
    default ``crypto_v16b``), the MARKET ladder (renormalized
    ``market_price_cents`` — only where every bracket has a real quote), and
    the naive trailing baseline. This is the honest apples-to-apples panel
    comparison; it requires the gmk PG + parquet store.

Outputs one JSON report + a human-readable text summary. Per-event metrics:
RPS (lower is better) with paired Wilcoxon signed-rank deltas, PIT/coverage
calibration (80 %/90 % central intervals), per-difficulty-band and
per-volatility-regime breakdowns. Measurement is fail-soft: unscoreable
events are counted and skipped, never imputed.

.. code-block:: bash

    uv run python scripts/eval_crypto_dist_v1.py                     # synthetic
    uv run python scripts/eval_crypto_dist_v1.py --mode ledger       # gmk PG
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from sibyl.domains.crypto.dist_eval import (  # noqa: E402
    CalibrationReport,
    calibration_report,
    difficulty_band,
    event_rps,
    implied_pmf,
    market_pmf_from_prices,
    naive_trailing_pmf,
    realized_bracket_index,
    sort_markets_ascending,
    summarize_rps,
    synthetic_ladder,
    wilcoxon_paired,
)
from sibyl.domains.crypto.dist_model import (  # noqa: E402
    CoherenceError,
    CryptoDistModel,
    QuantileCDF,
    bracket_pmf_from_cdf,
    repair_quantile_crossings,
)

logger = logging.getLogger(__name__)

MODEL_ID = "crypto_dist_v1"
TRAILING_DAYS = 30


# ── shared helpers ────────────────────────────────────────────────────────


def _load_prices(data_dir: str, interval: str, assets: list[str]) -> dict[str, pd.DataFrame]:
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    out: dict[str, pd.DataFrame] = {}
    for a in assets:
        df = store.load(a, interval)
        if not df.empty:
            out[a] = df.sort_values("timestamp").reset_index(drop=True)
    return out


def _trailing_log_returns(
    prices: pd.DataFrame, as_of: pd.Timestamp, horizon_hours: int
) -> np.ndarray:
    """Trailing-30d realized h-hour log-returns, strictly before ``as_of``."""
    window = prices[
        (prices["timestamp"] < as_of)
        & (prices["timestamp"] >= as_of - pd.Timedelta(days=TRAILING_DAYS))
    ]
    close = window["close"].to_numpy(dtype=float)
    if close.size <= horizon_hours:
        return np.array([])
    r = np.log(close[horizon_hours:] / close[:-horizon_hours])
    return r[np.isfinite(r)]


def _cdf_from_row(row: pd.Series, quantiles: list[float]) -> QuantileCDF:
    q = np.array([row[f"q_{t:.4f}"] for t in quantiles], dtype=float)
    repaired, rate = repair_quantile_crossings(q)
    return QuantileCDF(
        levels=np.asarray(quantiles, dtype=float), values=repaired, crossing_rate=rate
    )


def _implied_pmf_for_event(
    chain_by_asset: dict[str, pd.DataFrame | None],
    data_dir: str,
    asset: str,
    as_of: pd.Timestamp,
    markets: list[dict[str, Any]],
    spot: float,
    horizon_hours: float,
) -> dict[str, float] | None:
    """IMPLIED baseline (S5a): point-in-time surface fit → bracket priors.

    Requires a PER-STRIKE options chain (``strike`` + ``iv`` columns) in the
    parquet store at ``as_of``; today's store only persists the aggregated
    chain, so this baseline is ABSENT until per-strike history lands —
    counted by the caller, never fabricated (measurement fail-soft).
    """
    try:
        if asset not in chain_by_asset:
            from sibyl.domains.crypto.data.store import CryptoDataStore

            chain_by_asset[asset] = CryptoDataStore(data_dir).load_options_chain(asset)
        chain = chain_by_asset.get(asset)
        if (
            chain is None
            or chain.empty
            or "strike" not in chain.columns
            or "iv" not in chain.columns
        ):
            return None
        if "timestamp" in chain.columns:
            chain = chain[chain["timestamp"] <= as_of]
        if chain.empty:
            return None
        from sibyl.domains.crypto.implied_density import fit_surface

        surface = fit_surface(chain, spot=spot, as_of=as_of.to_pydatetime(), asset=asset)
    except Exception:  # noqa: BLE001 — measurement fail-soft: absent, never fabricated
        logger.debug("implied baseline surface fit failed for %s", asset, exc_info=True)
        return None
    return implied_pmf(surface, markets, spot, horizon_hours)


def _quantiles_from_manifest(model_dir: Path) -> list[float]:
    manifest = json.loads((model_dir / "manifest.json").read_text())
    return [float(t) for t in manifest["quantile_grid"]]


# ── synthetic mode ────────────────────────────────────────────────────────


def eval_synthetic(args: argparse.Namespace) -> dict[str, Any]:
    model_dir = Path(args.output_root) / MODEL_ID
    pred_path = model_dir / "walkforward" / "predictions.parquet"
    if not pred_path.is_file():
        raise FileNotFoundError(
            f"{pred_path} not found — run scripts/train_crypto_dist_v1.py first."
        )
    preds = pd.read_parquet(pred_path)
    quantiles = _quantiles_from_manifest(model_dir)
    assets = sorted(preds["asset"].unique().tolist())
    prices = _load_prices(args.data_dir, args.interval, assets)

    rows: list[dict[str, Any]] = []
    skipped = {
        "no_realized_bracket": 0,
        "coherence_refused": 0,
        "naive_unavailable": 0,
        "implied_unavailable": 0,
    }
    pit_values: list[float] = []
    crossing_rates: list[float] = []
    chain_by_asset: dict[str, pd.DataFrame | None] = {}

    for _, row in preds.iterrows():
        spot = float(row["spot"])
        h = int(row["horizon_hours"])
        y = float(row["y_log_return"])
        settle_price = spot * np.exp(y)
        markets = synthetic_ladder(spot, h)
        realized = realized_bracket_index(markets, settle_price)
        if realized is None:
            skipped["no_realized_bracket"] += 1
            continue

        cdf = _cdf_from_row(row, quantiles)
        crossing_rates.append(cdf.crossing_rate)
        pit_values.append(cdf.pit(y))
        try:
            pmf = bracket_pmf_from_cdf(cdf, markets, spot)
        except CoherenceError:
            skipped["coherence_refused"] += 1
            continue
        rps_model = event_rps(pmf.probs, markets, realized)

        rps_naive = None
        asset_prices = prices.get(str(row["asset"]))
        if asset_prices is not None:
            trailing = _trailing_log_returns(asset_prices, pd.Timestamp(row["as_of"]), h)
            naive = naive_trailing_pmf(trailing, markets, spot)
            if naive is not None:
                rps_naive = event_rps(naive, markets, realized)
        if rps_naive is None:
            skipped["naive_unavailable"] += 1

        ipmf = _implied_pmf_for_event(
            chain_by_asset,
            args.data_dir,
            str(row["asset"]),
            pd.Timestamp(row["as_of"]),
            markets,
            spot,
            float(h),
        )
        rps_implied = event_rps(ipmf, markets, realized) if ipmf is not None else None
        if rps_implied is None:
            skipped["implied_unavailable"] += 1

        vol = float(row.get("vol_30d", float("nan")))
        rows.append(
            {
                "asset": row["asset"],
                "as_of": str(row["as_of"]),
                "horizon_hours": h,
                "rps_model": rps_model,
                "rps_naive": rps_naive,
                "rps_implied": rps_implied,
                "band": difficulty_band(y, vol, h),
                "vol_30d": vol,
                "fold": int(row.get("fold", -1)),
            }
        )

    df = pd.DataFrame(rows)
    return _assemble_report(
        mode="synthetic",
        df=df,
        scorers=["model", "naive", "implied"],
        pit=calibration_report(np.asarray(pit_values)),
        crossing_rates=np.asarray(crossing_rates),
        skipped=skipped,
        notes=[
            "v16b and the MARKET ladder are not scoreable on synthetic geometry — "
            "run --mode ledger for the real-event comparison (documented gap, "
            "not an omission).",
            "implied = options-surface bracket priors (S5a); absent unless a "
            "point-in-time PER-STRIKE chain exists in the store (counted in "
            "skipped.implied_unavailable, never imputed).",
        ],
    )


# ── ledger mode ───────────────────────────────────────────────────────────


def _fetch_ledger_events(args: argparse.Namespace) -> list[dict[str, Any]]:
    from sibyl.db import get_db

    db = get_db()
    return db.fetch_all_dicts(
        """
        SELECT model_id, contract_id, event_ticker, predicted_prob,
               market_price_cents, predicted_at, settled_at, outcome,
               strike_type, floor_strike, cap_strike
        FROM alpha_event_ledger
        WHERE domain = 'crypto'
          AND settled_at IS NOT NULL
          AND outcome IS NOT NULL
          AND strike_type IS NOT NULL
          AND event_ticker IS NOT NULL
          AND NOT is_backtest
        ORDER BY settled_at DESC
        LIMIT %s
        """,
        (args.ledger_limit,),
    )


def eval_ledger(args: argparse.Namespace) -> dict[str, Any]:
    from sibyl.domains.crypto.dist_training import (
        _asset_from_contract_id,
        build_decision_row,
    )
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    model_dir = Path(args.output_root) / MODEL_ID
    model = CryptoDistModel.load(model_dir)
    extractor = CryptoFeatureExtractor(interval=args.interval)
    live_names = list(extractor.feature_names())
    if live_names != model.extractor_feature_names:
        raise RuntimeError(
            "extractor feature order drifted from the model manifest — retrain "
            "before evaluating (silent column misalignment would fabricate skill)."
        )

    ledger_rows = _fetch_ledger_events(args)
    incumbent_id = args.incumbent_model_id

    # Group rows into events keyed by (event_ticker, settle hour).
    events: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in ledger_rows:
        key = (str(r["event_ticker"]), str(pd.Timestamp(r["settled_at"]).round("h")))
        events.setdefault(key, []).append(r)

    assets_needed = sorted(
        {
            a
            for rs in events.values()
            for a in [_asset_from_contract_id(str(rs[0]["contract_id"]))]
            if a
        }
    )
    prices = _load_prices(args.data_dir, args.interval, assets_needed)

    rows: list[dict[str, Any]] = []
    skipped: dict[str, int] = {
        "no_asset_or_prices": 0,
        "too_few_brackets": 0,
        "no_realized_bracket": 0,
        "coherence_refused": 0,
        "feature_build_failed": 0,
        "implied_unavailable": 0,
    }
    pit_values: list[float] = []
    crossing_rates: list[float] = []
    chain_by_asset: dict[str, pd.DataFrame | None] = {}

    for (event_ticker, _), event_rows in events.items():
        # One market dict per distinct bracket (dedupe across models).
        brackets: dict[str, dict[str, Any]] = {}
        outcome_by_ticker: dict[str, bool] = {}
        incumbent_probs: dict[str, float] = {}
        market_cents: dict[str, Any] = {}
        for r in event_rows:
            t = str(r["contract_id"])
            brackets.setdefault(
                t,
                {
                    "ticker": t,
                    "strike_type": r["strike_type"],
                    "floor_strike": r["floor_strike"],
                    "cap_strike": r["cap_strike"],
                },
            )
            outcome_by_ticker[t] = bool(r["outcome"]) or outcome_by_ticker.get(t, False)
            if r["model_id"] == incumbent_id:
                incumbent_probs[t] = float(r["predicted_prob"])
            if t not in market_cents:
                market_cents[t] = r["market_price_cents"]
        markets = sort_markets_ascending(list(brackets.values()))
        if len(markets) < 2:
            skipped["too_few_brackets"] += 1
            continue
        realized = next(
            (i for i, m in enumerate(markets) if outcome_by_ticker.get(str(m["ticker"]), False)),
            None,
        )
        if realized is None:
            skipped["no_realized_bracket"] += 1
            continue

        ref = event_rows[0]
        asset = _asset_from_contract_id(str(ref["contract_id"]))
        asset_prices = prices.get(asset) if asset else None
        if asset_prices is None:
            skipped["no_asset_or_prices"] += 1
            continue
        predicted_at = pd.Timestamp(ref["predicted_at"]).to_pydatetime()
        settled_at = pd.Timestamp(ref["settled_at"])
        horizon_hours = max(
            1, int(round((settled_at - pd.Timestamp(ref["predicted_at"])).total_seconds() / 3600))
        )

        feat = build_decision_row(
            extractor=extractor,
            prices=asset_prices,
            asset=asset or "BTC",
            as_of=predicted_at,
            horizon_hours=horizon_hours,
        )
        if feat is None:
            skipped["feature_build_failed"] += 1
            continue
        spot = float(feat["spot"])
        x = np.array([feat.get(f, float("nan")) for f in model.feature_names], dtype=float)
        cdf = model.predict_cdf(x)
        crossing_rates.append(cdf.crossing_rate)
        try:
            pmf = bracket_pmf_from_cdf(cdf, markets, spot)
        except CoherenceError:
            skipped["coherence_refused"] += 1
            continue
        rps_model = event_rps(pmf.probs, markets, realized)

        rps_incumbent = None
        if len(incumbent_probs) == len(markets):
            total = sum(incumbent_probs.values())
            if total > 0:
                rps_incumbent = event_rps(
                    {t: p / total for t, p in incumbent_probs.items()}, markets, realized
                )
        rps_market = None
        mpmf = market_pmf_from_prices(
            {str(m["ticker"]): market_cents.get(str(m["ticker"])) for m in markets}
        )
        if mpmf is not None:
            rps_market = event_rps(mpmf, markets, realized)

        trailing = _trailing_log_returns(asset_prices, pd.Timestamp(predicted_at), horizon_hours)
        naive = naive_trailing_pmf(trailing, markets, spot)
        rps_naive = event_rps(naive, markets, realized) if naive is not None else None

        ipmf = _implied_pmf_for_event(
            chain_by_asset,
            args.data_dir,
            asset or "BTC",
            pd.Timestamp(predicted_at),
            markets,
            spot,
            float(horizon_hours),
        )
        rps_implied = event_rps(ipmf, markets, realized) if ipmf is not None else None
        if rps_implied is None:
            skipped["implied_unavailable"] += 1

        y_real = feat.get("y_log_return")
        vol = float(feat.get("vol_30d", float("nan")))
        band = None
        if y_real is not None:
            pit_values.append(cdf.pit(float(y_real)))
            band = difficulty_band(float(y_real), vol, horizon_hours)
        rows.append(
            {
                "event_ticker": event_ticker,
                "asset": asset,
                "as_of": str(predicted_at),
                "horizon_hours": horizon_hours,
                "rps_model": rps_model,
                "rps_incumbent": rps_incumbent,
                "rps_market": rps_market,
                "rps_naive": rps_naive,
                "rps_implied": rps_implied,
                "band": band,
                "vol_30d": vol,
            }
        )

    df = pd.DataFrame(rows)
    return _assemble_report(
        mode="ledger",
        df=df,
        scorers=["model", "incumbent", "market", "naive", "implied"],
        pit=calibration_report(np.asarray(pit_values)),
        crossing_rates=np.asarray(crossing_rates),
        skipped=skipped,
        notes=[
            f"incumbent = {incumbent_id} scored on its actually-recorded ledger PMFs "
            "(events where it covered every bracket).",
            "market RPS computed only where every bracket had a real quote "
            "(market_price_cents), never imputed.",
            "implied = options-surface bracket priors (S5a); absent unless a "
            "point-in-time PER-STRIKE chain exists in the store (counted in "
            "skipped.implied_unavailable, never imputed).",
        ],
    )


# ── report assembly ───────────────────────────────────────────────────────


def _assemble_report(
    *,
    mode: str,
    df: pd.DataFrame,
    scorers: list[str],
    pit: CalibrationReport,
    crossing_rates: np.ndarray,
    skipped: dict[str, int],
    notes: list[str],
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "model_id": MODEL_ID,
        "mode": mode,
        "generated_at": datetime.now(UTC).isoformat(),
        "n_events_scored": int(len(df)),
        "skipped": skipped,
        "notes": notes,
        "headline": {},
        "paired_vs_model": {},
        "calibration": pit.to_dict(),
        "crossing_rate": {
            "mean": float(np.mean(crossing_rates)) if crossing_rates.size else None,
            "pct_events_unstable_gt5pct": (
                float(np.mean(crossing_rates > 0.05)) if crossing_rates.size else None
            ),
        },
        "by_difficulty_band": {},
        "by_vol_regime": {},
        "by_horizon": {},
    }
    if df.empty:
        return report

    for s in scorers:
        col = f"rps_{s}"
        if col in df.columns:
            report["headline"][s] = summarize_rps(df[col].to_numpy(dtype=float))
    for s in scorers:
        col = f"rps_{s}"
        if s == "model" or col not in df.columns:
            continue
        both = df[[c for c in ("rps_model", col)]].dropna()
        report["paired_vs_model"][s] = wilcoxon_paired(
            both["rps_model"].to_numpy(dtype=float), both[col].to_numpy(dtype=float)
        )

    for band, g in df.dropna(subset=["band"]).groupby("band"):
        report["by_difficulty_band"][str(band)] = {
            s: summarize_rps(g[f"rps_{s}"].to_numpy(dtype=float))
            for s in scorers
            if f"rps_{s}" in g.columns
        }
    vol = df["vol_30d"].to_numpy(dtype=float)
    finite_vol = vol[np.isfinite(vol)]
    if finite_vol.size:
        med = float(np.median(finite_vol))
        report["vol_regime_split_median"] = med
        for name, mask in (
            ("low_vol", df["vol_30d"] < med),
            ("high_vol", df["vol_30d"] >= med),
        ):
            g = df[mask]
            report["by_vol_regime"][name] = {
                s: summarize_rps(g[f"rps_{s}"].to_numpy(dtype=float))
                for s in scorers
                if f"rps_{s}" in g.columns
            }
    for h, g in df.groupby("horizon_hours"):
        report["by_horizon"][f"{int(h)}h"] = {
            s: summarize_rps(g[f"rps_{s}"].to_numpy(dtype=float))
            for s in scorers
            if f"rps_{s}" in g.columns
        }
    return report


def _human_summary(report: dict[str, Any]) -> str:
    lines = [
        f"crypto_dist_v1 eval — mode={report['mode']}  "
        f"events={report['n_events_scored']}  ({report['generated_at']})",
        "",
        "Headline mean RPS (lower is better):",
    ]
    for s, v in report["headline"].items():
        lines.append(f"  {s:<10} mean={v['mean_rps']}  median={v['median_rps']}  n={v['n_events']}")
    lines.append("")
    lines.append("Paired Wilcoxon (model − baseline; negative delta = model better):")
    for s, w in report["paired_vs_model"].items():
        lines.append(
            f"  vs {s:<10} mean_delta={w.get('mean_delta')}  p={w.get('p_value')}  "
            f"n_pairs={w.get('n_pairs')}"
        )
    cal = report["calibration"]
    lines.append("")
    lines.append(
        f"Calibration: coverage={cal.get('coverage')}  gaps={cal.get('coverage_gap')}  "
        f"n={cal.get('n')}"
    )
    xr = report["crossing_rate"]
    lines.append(
        f"Crossing rate: mean={xr.get('mean')}  "
        f"unstable(>5%)={xr.get('pct_events_unstable_gt5pct')}"
    )
    lines.append("")
    lines.append("By difficulty band (model / baselines mean RPS):")
    for band, per in report["by_difficulty_band"].items():
        parts = ", ".join(f"{s}={v['mean_rps']}" for s, v in per.items())
        lines.append(f"  {band}: {parts}")
    lines.append("")
    lines.append(f"Skipped: {report['skipped']}")
    for n in report["notes"]:
        lines.append(f"NOTE: {n}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--mode", choices=["synthetic", "ledger"], default="synthetic")
    p.add_argument("--data-dir", default="data/crypto")
    p.add_argument("--interval", default="1h")
    p.add_argument("--output-root", default="models")
    p.add_argument("--incumbent-model-id", default="crypto_v16b")
    p.add_argument("--ledger-limit", type=int, default=100000)
    p.add_argument(
        "--report-out",
        default=None,
        help="JSON report path (default: models/crypto_dist_v1/eval_<mode>.json).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)
    report = eval_synthetic(args) if args.mode == "synthetic" else eval_ledger(args)
    out = Path(args.report_out or Path(args.output_root) / MODEL_ID / f"eval_{args.mode}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    print(_human_summary(report))
    print(f"\nJSON report: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
