"""Robustness gate for equities models: rolling OOS windows + sector slices.

Supports both cross_sectional (rank IC) and binary (AUC/accuracy) models.
Model mode is auto-detected from metadata.json.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score
import xgboost as xgb

from sibyl.domains.equities.cross_sectional import compute_rank_ic
from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig


def _load_tickers(path: str | None, max_tickers: int) -> list[str] | None:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        raise ValueError(f"Universe file not found: {p}")
    tickers = [
        line.strip().upper()
        for line in p.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return tickers[:max_tickers] if max_tickers > 0 else tickers


def _rolling_windows(dates: pd.DatetimeIndex, n_windows: int, months: int):
    max_date = pd.Timestamp(dates.max())
    windows = []
    for i in range(n_windows):
        end = max_date - pd.DateOffset(months=i * months)
        start = end - pd.DateOffset(months=months)
        windows.append((i + 1, start, end))
    return windows


def _load_model_metadata(model_dir: Path) -> dict:
    meta_path = model_dir / "metadata.json"
    if not meta_path.exists():
        return {}
    try:
        return json.loads(meta_path.read_text())
    except Exception:
        return {}


def _sector_ic_per_date(
    pred: np.ndarray,
    actual: np.ndarray,
    dates: np.ndarray,
    *,
    min_per_date: int = 5,
) -> float:
    vals: list[float] = []
    df = pd.DataFrame({"pred": pred, "actual": actual, "date": dates})
    for _, grp in df.groupby("date"):
        if len(grp) < min_per_date:
            continue
        if grp["pred"].std() <= 1e-12 or grp["actual"].std() <= 1e-12:
            continue
        corr, _ = spearmanr(grp["pred"].values, grp["actual"].values)
        if not np.isnan(corr):
            vals.append(float(corr))
    return float(np.mean(vals)) if vals else 0.0


def _binary_metrics(pred_proba: np.ndarray, actual: np.ndarray) -> dict:
    """Compute accuracy, AUC, Brier for binary predictions."""
    pred_label = (pred_proba >= 0.5).astype(int)
    acc = float(accuracy_score(actual, pred_label))
    try:
        auc = float(roc_auc_score(actual, pred_proba))
    except ValueError:
        auc = 0.5  # single class in window
    brier = float(brier_score_loss(actual, pred_proba))
    return {"accuracy": round(acc, 6), "auc": round(auc, 6), "brier": round(brier, 6)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Equities robustness gate")
    parser.add_argument(
        "--models",
        default="models/equities_v6",
        help="Comma-separated model dirs containing model.json + feature_names.json",
    )
    parser.add_argument("--data-dir", default="data/equities")
    parser.add_argument("--universe-file", default="configs/equities_universe_liquid_v1.txt")
    parser.add_argument("--max-tickers", type=int, default=0)
    parser.add_argument(
        "--sample-frequency-days",
        type=int,
        default=None,
        help="Override sample frequency. Default: use model metadata if available.",
    )
    parser.add_argument("--n-windows", type=int, default=3)
    parser.add_argument("--window-months", type=int, default=12)
    parser.add_argument("--top-sectors", type=int, default=5)
    parser.add_argument("--out-dir", default="reports/equities_robustness_gate")
    args = parser.parse_args()

    model_dirs = [m.strip() for m in args.models.split(",") if m.strip()]
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(args.data_dir)
    universe = EquityUniverse()
    sector_map = universe.sector_map

    results: list[dict] = []
    for model_dir in model_dirs:
        mdir = Path(model_dir)
        model_file = mdir / "model.json"
        features_file = mdir / "feature_names.json"
        if not model_file.exists() or not features_file.exists():
            results.append({"model_dir": model_dir, "status": "missing_artifacts"})
            continue

        model_meta = _load_model_metadata(mdir)
        model_mode = str(model_meta.get("mode", "cross_sectional"))
        is_binary = model_mode == "binary"
        sample_frequency_days = (
            args.sample_frequency_days
            if args.sample_frequency_days is not None
            else int(model_meta.get("sample_frequency_days", 5))
        )
        target_horizon_days = int(model_meta.get("target_horizon_days", 21))
        target_winsor_pct = float(model_meta.get("target_winsor_pct", 0.01))
        sector_neutral = bool(model_meta.get("sector_neutral", True))
        vol_adjust = bool(model_meta.get("vol_adjust", True))

        tickers = _load_tickers(args.universe_file, args.max_tickers)
        cfg = EquitiesTrainerConfig(
            data_dir=args.data_dir,
            mode=model_mode,
            sample_frequency_days=sample_frequency_days,
            target_horizon_days=target_horizon_days,
            target_winsor_pct=target_winsor_pct,
            sector_neutral=sector_neutral,
            vol_adjust=vol_adjust,
            use_boruta=False,
        )
        trainer = EquitiesModelTrainer(cfg)
        feature_df, target = trainer._build_feature_matrix(
            store,
            universe,
            tickers=tickers,
        )
        dates = pd.DatetimeIndex(feature_df.index.get_level_values("date"))
        ticker_index = feature_df.index.get_level_values("ticker")
        windows = _rolling_windows(dates, args.n_windows, args.window_months)

        model_features = json.loads(features_file.read_text())
        keep = [f for f in model_features if f in feature_df.columns]
        if len(keep) < 5:
            results.append({"model_dir": model_dir, "status": "missing_features"})
            continue

        if is_binary:
            model = xgb.XGBClassifier()
        else:
            model = xgb.XGBRegressor()
        model.load_model(model_file)

        model_result: dict = {
            "model_dir": model_dir,
            "status": "ok",
            "mode": model_mode,
            "n_features_used": len(keep),
            "sample_frequency_days": sample_frequency_days,
            "target_horizon_days": target_horizon_days,
            "target_winsor_pct": target_winsor_pct,
            "partial_universe": args.max_tickers > 0,
            "windows": [],
        }

        window_passes = 0
        sector_score = 0

        for idx, start, end in windows:
            mask = (dates > start) & (dates <= end)
            if mask.sum() < 100:
                model_result["windows"].append(
                    {"window": idx, "status": "insufficient_samples", "n": int(mask.sum())}
                )
                continue

            Xw = feature_df[mask][keep]
            yw = target[mask]
            dw = Xw.index.get_level_values("date").values

            if is_binary:
                pred_proba = model.predict_proba(Xw)[:, 1]
                overall_metrics = _binary_metrics(pred_proba, yw.values)
            else:
                pred = model.predict(Xw)
                overall = compute_rank_ic(pred, yw.values, dw)

            # Sector slices: top-N sectors by sample count in this window
            tw = ticker_index[mask]
            sector_counts = {}
            for t in tw:
                s = sector_map.get(t, "Unknown")
                sector_counts[s] = sector_counts.get(s, 0) + 1
            top_sectors = [k for k, _ in sorted(sector_counts.items(), key=lambda x: x[1], reverse=True)][
                : args.top_sectors
            ]

            sector_rows = []
            positive_sector_count = 0
            for s in top_sectors:
                smask = np.array([sector_map.get(t, "Unknown") == s for t in tw], dtype=bool)
                if smask.sum() < 50:
                    continue

                if is_binary:
                    sec_proba = pred_proba[smask]
                    sec_actual = yw.values[smask]
                    sec_metrics = _binary_metrics(sec_proba, sec_actual)
                    sector_rows.append(
                        {"sector": s, "n": int(smask.sum()), **sec_metrics}
                    )
                    if sec_metrics["auc"] > 0.50:
                        positive_sector_count += 1
                else:
                    sec_pred = pred[smask]
                    sec_actual = yw.values[smask]
                    sec_dates = dw[smask]
                    sec_rank_ic = _sector_ic_per_date(sec_pred, sec_actual, sec_dates)
                    q = np.quantile(sec_pred, [0.2, 0.8])
                    low = sec_actual[sec_pred <= q[0]]
                    high = sec_actual[sec_pred >= q[1]]
                    sec_ls = float(high.mean() - low.mean()) if len(low) and len(high) else 0.0
                    sector_rows.append(
                        {
                            "sector": s,
                            "n": int(smask.sum()),
                            "rank_ic": round(sec_rank_ic, 6),
                            "long_short_return": round(sec_ls, 6),
                        }
                    )
                    if sec_rank_ic > 0 and sec_ls > 0:
                        positive_sector_count += 1

            if is_binary:
                if overall_metrics["auc"] > 0.50:
                    window_passes += 1
            else:
                if overall.rank_ic > 0 and overall.long_short_return > 0:
                    window_passes += 1
            if positive_sector_count >= 3:
                sector_score += 1

            if is_binary:
                window_data = {
                    "window": idx,
                    "start": str(start),
                    "end": str(end),
                    "n": int(mask.sum()),
                    "overall": overall_metrics,
                    "sector_slices": sector_rows,
                }
            else:
                window_data = {
                    "window": idx,
                    "start": str(start),
                    "end": str(end),
                    "n": int(mask.sum()),
                    "overall": {
                        "rank_ic": overall.rank_ic,
                        "rank_ic_ir": overall.rank_ic_ir,
                        "long_short_return": overall.long_short_return,
                        "n_periods": overall.n_periods,
                    },
                    "sector_slices": sector_rows,
                }
            model_result["windows"].append(window_data)

        model_result["gate"] = {
            "window_passes": window_passes,
            "sector_window_passes": sector_score,
            "pass": (window_passes >= args.n_windows and sector_score >= args.n_windows),
        }
        results.append(model_result)

    out_root = Path(args.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    run_dir = out_root / datetime.now(UTC).strftime("run_%Y%m%dT%H%M%SZ")
    run_dir.mkdir(parents=True, exist_ok=True)

    summary_path = run_dir / "summary.json"
    summary_path.write_text(json.dumps(results, indent=2))

    lines = [
        "# Equities Robustness Gate",
        f"- Generated: {datetime.now(UTC).isoformat()}",
        f"- Models: {model_dirs}",
        f"- Windows: {args.n_windows} x {args.window_months} months",
        f"- Universe file: `{args.universe_file}`",
        f"- Max tickers: {args.max_tickers} (`0` means full configured universe)",
        f"- Sample frequency days override: {args.sample_frequency_days}",
        "",
        "## Results",
        "```",
        json.dumps(results, indent=2),
        "```",
    ]
    (run_dir / "README.md").write_text("\n".join(lines))

    print(f"Saved robustness summary: {summary_path}")
    print(f"Saved robustness report: {run_dir / 'README.md'}")


if __name__ == "__main__":
    main()
