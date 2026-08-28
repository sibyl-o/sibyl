#!/usr/bin/env python3
"""Analyze crypto model performance on near-the-money contracts.

Headline metrics (87% acc, 0.96 AUC) are inflated by easy deep ITM/OTM
contracts where even Black-Scholes gets the direction right. This script
measures the model's real edge in the uncertainty zone where market prices
are 40-60 cents (implied probability near 50%).

Workflow:
    1. Re-generate training samples from raw OHLCV data (same as trainer)
    2. Temporal split to validation set (val_year=2026)
    3. Load saved v14 model and run predictions
    4. Filter to near-the-money contracts:
       - Primary: BS probability in [0.40, 0.60] (market uncertainty zone)
       - Secondary: moneyness (log S/K) in [-0.105, 0.105] ≈ strike_pct [0.90, 1.10]
    5. Compare accuracy, AUC, Brier, mean edge vs full dataset

Usage:
    uv run python scripts/analyze_crypto_near_money.py
    uv run python scripts/analyze_crypto_near_money.py --model-dir models/crypto_v11
    uv run python scripts/analyze_crypto_near_money.py --quick  # subsample for speed
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd


def _bs_digital_prob(
    spot: float,
    strike: float,
    vol: float,
    tte_years: float,
    r: float = 0.045,
) -> float:
    """Black-Scholes digital option probability P(S > K at T)."""
    if vol <= 0 or tte_years <= 0 or spot <= 0 or strike <= 0:
        return 0.5
    sqrt_t = math.sqrt(tte_years)
    d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (vol * sqrt_t)
    return 0.5 * math.erfc(-d2 / math.sqrt(2.0))


def load_model_config(model_dir: Path) -> dict:
    """Load model configuration."""
    config_path = model_dir / "model_config.json"
    if config_path.exists():
        return json.loads(config_path.read_text())
    return {"target_mode": "outcome", "use_regressor": False}


def load_feature_list(model_dir: Path) -> list[str]:
    """Load the pruned feature list from the model."""
    features_path = model_dir / "features.json"
    if not features_path.exists():
        raise FileNotFoundError(f"No features.json in {model_dir}")
    return json.loads(features_path.read_text())


def load_metrics(model_dir: Path) -> dict:
    """Load training metrics for comparison."""
    metrics_path = model_dir / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text())
    return {}


def generate_samples(
    data_dir: str,
    interval: str,
    val_year: int,
    quick: bool = False,
) -> pd.DataFrame:
    """Generate labeled samples using the trainer's machinery."""
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    store = CryptoDataStore(data_dir)
    extractor = CryptoFeatureExtractor(interval=interval)

    # Same strike grid and expiry horizons as the trainer
    strike_pcts = [0.85, 0.90, 0.95, 0.97, 0.99, 1.01, 1.03, 1.05, 1.10, 1.15]
    expiry_days = [1, 3, 7, 14]
    assets = ["BTC", "ETH"]

    # Load macro data (asset-independent)
    macro_series = ["VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF"]
    macro_data: dict[str, pd.DataFrame] = {}
    for sid in macro_series:
        mdf = store.load_macro(sid)
        if not mdf.empty:
            macro_data[sid] = mdf

    # DeFi data
    defi_data: dict[str, pd.DataFrame] = {}
    stablecoin_df = store.load_stablecoin_supply()
    if not stablecoin_df.empty:
        defi_data["stablecoin_supply"] = stablecoin_df
    tvl_df = store.load_tvl()
    if not tvl_df.empty:
        defi_data["tvl"] = tvl_df

    # Load all asset prices
    all_prices: dict[str, pd.DataFrame] = {}
    for asset in assets:
        df = store.load(asset, interval)
        if not df.empty:
            all_prices[asset] = df.sort_values("timestamp").reset_index(drop=True)

    from sibyl.domains.base import ContractMetadata

    all_rows: list[dict] = []
    val_start = pd.Timestamp(datetime(val_year, 1, 1, tzinfo=UTC))

    for asset in assets:
        if asset not in all_prices:
            print(f"  [skip] No data for {asset}")
            continue

        prices = all_prices[asset]
        n = len(prices)

        cross_asset = "ETH" if asset == "BTC" else "BTC"
        cross_asset_df = all_prices.get(cross_asset)
        funding_df = store.load_funding_rates(asset)
        oi_df = store.load_open_interest(asset)
        iv_df = store.load_iv(asset)

        onchain_data: dict[str, pd.DataFrame] | None = None
        if asset == "BTC":
            onchain_data = {}
            for metric in ["hash-rate", "mempool-size", "n-transactions"]:
                odf = store.load_onchain(metric)
                if not odf.empty:
                    onchain_data[metric] = odf

        start_idx = 90
        min_expiry = min(expiry_days)
        end_idx = n - min_expiry

        # Only generate validation samples (>= val_start) for speed
        # Find the index where timestamp >= val_start
        val_start_idx = start_idx
        for idx in range(start_idx, end_idx):
            ts = prices.iloc[idx]["timestamp"]
            if isinstance(ts, pd.Timestamp):
                ts_dt = ts.to_pydatetime()
            else:
                ts_dt = ts
            if ts_dt.replace(tzinfo=UTC) >= val_start.to_pydatetime():
                val_start_idx = idx
                break

        end_idx - val_start_idx
        if quick:
            # Subsample: every 3rd bar for speed
            indices = list(range(val_start_idx, end_idx, 3))
        else:
            indices = list(range(val_start_idx, end_idx))

        print(
            f"  {asset}: generating {len(indices)} x {len(strike_pcts)} x {len(expiry_days)} "
            f"= {len(indices) * len(strike_pcts) * len(expiry_days)} samples "
            f"(bars {val_start_idx}-{end_idx} of {n})..."
        )

        count = 0
        t0 = time.monotonic()
        for i in indices:
            as_of = prices.iloc[i]["timestamp"].to_pydatetime()
            as_of_ts = pd.Timestamp(as_of)
            current_price = float(prices.iloc[i]["close"])

            if current_price <= 0:
                continue

            # Time-filter supplementary data
            funding_slice = (
                funding_df[funding_df["timestamp"] <= as_of_ts] if not funding_df.empty else None
            )
            oi_slice = oi_df[oi_df["timestamp"] <= as_of_ts] if not oi_df.empty else None
            implied_vol = None
            if not iv_df.empty:
                iv_before = iv_df[iv_df["timestamp"] <= as_of_ts]
                if not iv_before.empty:
                    implied_vol = float(iv_before.iloc[-1]["vol"])
            macro_slice = (
                {k: v[v["timestamp"] <= as_of_ts] for k, v in macro_data.items()}
                if macro_data
                else None
            )

            cross_slice = None
            if cross_asset_df is not None and not cross_asset_df.empty:
                cross_slice = cross_asset_df[cross_asset_df["timestamp"] <= as_of_ts]

            for pct in strike_pcts:
                strike = int(current_price * pct)
                if strike <= 0:
                    continue

                for days in expiry_days:
                    future_idx = i + days
                    if future_idx >= n:
                        continue

                    future_price = float(prices.iloc[future_idx]["close"])
                    label = 1 if future_price > strike else 0

                    from datetime import timedelta

                    expiry_dt = as_of + timedelta(days=days)
                    meta = ContractMetadata(
                        domain="crypto",
                        contract_type="price_above",
                        raw_id=f"EVAL-{asset}-{strike}-{days}d",
                        extra={
                            "asset": asset,
                            "strike": strike,
                            "expiry_year": expiry_dt.year,
                            "expiry_month": expiry_dt.month,
                            "expiry_day": expiry_dt.day,
                        },
                    )

                    features = extractor.extract(
                        prices.iloc[: i + 1],
                        meta,
                        as_of,
                        funding_rates=funding_slice,
                        open_interest=oi_slice,
                        implied_vol=implied_vol,
                        macro=macro_slice,
                        cross_asset_prices=cross_slice,
                        fear_greed=None,
                        defi_data=defi_data,
                        onchain_data=onchain_data,
                    )

                    realized_vol = features.get("realized_vol_30d", 0.65)
                    if realized_vol is None or np.isnan(realized_vol):
                        realized_vol = 0.65
                    tte_years = days / 365.0
                    bs_prob = _bs_digital_prob(current_price, strike, realized_vol, tte_years)

                    row: dict = {**features}
                    row["label"] = label
                    row["bs_prob"] = bs_prob
                    row["as_of"] = as_of
                    row["asset"] = asset
                    row["strike"] = strike
                    row["spot"] = current_price
                    row["expiry_days"] = days
                    row["strike_pct"] = pct

                    all_rows.append(row)
                    count += 1

            # Progress
            bar_num = indices.index(i) + 1
            if bar_num % 20 == 0:
                elapsed = time.monotonic() - t0
                rate = bar_num / elapsed if elapsed > 0 else 0
                eta = (len(indices) - bar_num) / rate if rate > 0 else 0
                print(
                    f"    {asset} bar {bar_num}/{len(indices)} "
                    f"({count} samples, {rate:.1f} bars/s, ETA {eta:.0f}s)"
                )

        elapsed = time.monotonic() - t0
        print(f"  {asset}: {count} samples in {elapsed:.1f}s")

    if not all_rows:
        return pd.DataFrame()

    result = pd.DataFrame(all_rows)

    # Drop rows with NaN in core OHLCV-derived features (same as trainer)
    core_cols = extractor.core_feature_names()
    before = len(result)
    result = result.dropna(subset=core_cols)
    if len(result) < before:
        print(f"  Dropped {before - len(result)} rows with NaN core features")

    return result


def compute_metrics(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    label: str,
) -> dict:
    """Compute classification metrics for a subset."""
    from sklearn.metrics import (
        accuracy_score,
        brier_score_loss,
        log_loss,
        roc_auc_score,
    )

    y_pred = (y_prob >= 0.5).astype(int)
    n = len(y_true)
    if n == 0:
        return {"label": label, "n": 0}

    acc = float(accuracy_score(y_true, y_pred))

    # AUC requires both classes present
    try:
        auc = float(roc_auc_score(y_true, y_prob))
    except ValueError:
        auc = float("nan")

    brier = float(brier_score_loss(y_true, y_prob))
    try:
        ll = float(log_loss(y_true, np.clip(y_prob, 1e-15, 1 - 1e-15)))
    except ValueError:
        ll = float("nan")

    # Mean absolute edge: |model_prob - market_prob(0.5)|
    mean_edge = float(np.mean(np.abs(y_prob - 0.5)))

    # Calibration: mean predicted vs mean actual
    mean_pred = float(np.mean(y_prob))
    mean_actual = float(np.mean(y_true))

    # Base rate
    base_rate = float(np.mean(y_true))

    return {
        "label": label,
        "n": n,
        "accuracy": acc,
        "auc": auc,
        "brier": brier,
        "log_loss": ll,
        "mean_edge": mean_edge,
        "mean_pred": mean_pred,
        "mean_actual": mean_actual,
        "base_rate": base_rate,
    }


def main() -> None:
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.table import Table
    except ImportError:
        print("pip install rich", file=sys.stderr)
        sys.exit(1)

    parser = argparse.ArgumentParser(description="Crypto near-the-money analysis")
    parser.add_argument(
        "--model-dir",
        default="models/crypto_v14",
        help="Path to trained model directory",
    )
    parser.add_argument(
        "--data-dir",
        default="data/crypto",
        help="Path to crypto data directory",
    )
    parser.add_argument(
        "--val-year",
        type=int,
        default=2026,
        help="Validation year for temporal split",
    )
    parser.add_argument(
        "--interval",
        default="1d",
        help="OHLCV bar interval (default: 1d)",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Subsample bars for faster analysis (every 3rd bar)",
    )
    parser.add_argument(
        "--bs-low",
        type=float,
        default=0.40,
        help="Lower bound for BS prob near-money filter (default: 0.40)",
    )
    parser.add_argument(
        "--bs-high",
        type=float,
        default=0.60,
        help="Upper bound for BS prob near-money filter (default: 0.60)",
    )
    args = parser.parse_args()

    console = Console()
    model_dir = Path(args.model_dir)
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    # ── Load model artifacts ──
    console.print(f"\n[bold]Loading model from {model_dir}...[/]")
    model_config = load_model_config(model_dir)
    feature_names = load_feature_list(model_dir)
    training_metrics = load_metrics(model_dir)
    target_mode = model_config.get("target_mode", "outcome")
    use_regressor = model_config.get("use_regressor", False)

    import xgboost as xgb

    if use_regressor:
        xgb_model = xgb.XGBRegressor()
    else:
        xgb_model = xgb.XGBClassifier()
    xgb_model.load_model(str(model_dir / "model.json"))

    console.print(f"  target_mode: [cyan]{target_mode}[/]")
    console.print(f"  features: [cyan]{len(feature_names)}[/]")
    console.print(f"  use_regressor: [cyan]{use_regressor}[/]")

    # Also load ensemble seed models if available
    ensemble_models = []
    for seed in [42, 43, 44, 45, 46]:
        seed_path = model_dir / f"model_seed_{seed}.json"
        meta_path = model_dir / f"model_seed_{seed}.meta.json"
        if seed_path.exists() and meta_path.exists():
            meta = json.loads(meta_path.read_text())
            learner_type = meta.get("learner_type", "xgboost")
            if learner_type == "catboost":
                try:
                    from catboost import CatBoostClassifier, CatBoostRegressor

                    m = CatBoostRegressor() if use_regressor else CatBoostClassifier()
                    m.load_model(str(seed_path), format="json")
                    ensemble_models.append(("catboost", seed, m))
                except Exception:
                    pass
            elif learner_type == "lightgbm":
                try:
                    import lightgbm as lgb

                    m = lgb.Booster(model_file=str(seed_path))
                    ensemble_models.append(("lightgbm", seed, m))
                except Exception:
                    pass
            else:
                m = xgb.XGBRegressor() if use_regressor else xgb.XGBClassifier()
                try:
                    m.load_model(str(seed_path))
                    ensemble_models.append(("xgboost", seed, m))
                except Exception:
                    pass
    if ensemble_models:
        console.print(f"  ensemble: [cyan]{len(ensemble_models)} seed models[/]")

    # ── Generate validation samples ──
    console.print(f"\n[bold]Generating validation samples (val_year={args.val_year})...[/]")
    t0 = time.monotonic()
    samples = generate_samples(
        args.data_dir,
        args.interval,
        args.val_year,
        quick=args.quick,
    )
    gen_time = time.monotonic() - t0
    console.print(f"  Generated [cyan]{len(samples)}[/] samples in [cyan]{gen_time:.1f}s[/]")

    if samples.empty:
        console.print("[red]No samples generated. Check data availability.[/]")
        sys.exit(1)

    # ── Run model predictions ──
    console.print("\n[bold]Running model predictions...[/]")

    # Build feature matrix with same columns the model expects
    missing_cols = [f for f in feature_names if f not in samples.columns]
    if missing_cols:
        console.print(
            f"  [yellow]Warning: {len(missing_cols)} missing features "
            f"(will be NaN): {missing_cols[:5]}...[/]"
        )
        for col in missing_cols:
            samples[col] = np.nan

    X = samples[feature_names].values.astype(np.float32)

    # Replace inf with NaN (XGBoost handles NaN natively)
    X = np.where(np.isinf(X), np.nan, X)

    if use_regressor:
        raw_pred = xgb_model.predict(X)
        # For edge_residual: model predicts residual, add BS baseline
        bs_probs = samples["bs_prob"].values
        y_prob_full = np.clip(raw_pred + bs_probs, 0.01, 0.99)
    else:
        y_prob_full = xgb_model.predict_proba(X)[:, 1]

    y_true_full = samples["label"].values
    bs_probs = samples["bs_prob"].values

    # ── Define near-money filters ──

    # Filter 1: BS probability in [0.40, 0.60] — market uncertainty zone
    bs_near = (bs_probs >= args.bs_low) & (bs_probs <= args.bs_high)

    # Filter 2: moneyness (log S/K) in [-0.105, 0.105] — strike_pct [0.90, 1.10]
    moneyness = (
        samples["moneyness"].values
        if "moneyness" in samples.columns
        else np.full(len(samples), np.nan)
    )
    moneyness_near = (np.abs(moneyness) <= 0.105) & ~np.isnan(moneyness)

    # Filter 3: strike_pct in [0.95, 1.05] — tighter near-money
    strike_pcts = samples["strike_pct"].values
    tight_near = (strike_pcts >= 0.95) & (strike_pcts <= 1.05)

    # Filter 4: deep OTM/ITM for comparison
    deep = ~bs_near  # everything NOT near-money

    # ── Compute metrics for each subset ──
    subsets = [
        ("All Contracts", np.ones(len(samples), dtype=bool)),
        (f"BS Near-Money [{args.bs_low:.0%}-{args.bs_high:.0%}]", bs_near),
        ("Moneyness Near [0.90-1.10]", moneyness_near),
        ("Tight Near [0.95-1.05]", tight_near),
        ("Deep ITM/OTM (complement)", deep),
    ]

    results = []
    for label, mask in subsets:
        if mask.sum() == 0:
            results.append({"label": label, "n": 0})
            continue
        m = compute_metrics(y_true_full[mask], y_prob_full[mask], label)
        # Also compute BS baseline metrics for comparison
        m["bs_accuracy"] = float(np.mean((bs_probs[mask] >= 0.5).astype(int) == y_true_full[mask]))
        try:
            from sklearn.metrics import roc_auc_score

            m["bs_auc"] = float(roc_auc_score(y_true_full[mask], bs_probs[mask]))
        except ValueError:
            m["bs_auc"] = float("nan")
        m["bs_brier"] = float(np.mean((bs_probs[mask] - y_true_full[mask]) ** 2))
        # Model edge over BS
        m["edge_over_bs_acc"] = m["accuracy"] - m["bs_accuracy"]
        m["edge_over_bs_brier"] = m["bs_brier"] - m["brier"]  # positive = model better
        results.append(m)

    # ── Display results ──
    console.print()

    # Main comparison table
    table = Table(
        title=f"Crypto Near-the-Money Analysis -- {now}",
        show_header=True,
        header_style="bold cyan",
        title_style="bold",
    )
    table.add_column("Metric", style="bold", min_width=22)
    for r in results:
        table.add_column(r["label"], justify="right", min_width=14)

    def fmt(val, fmt_str=".4f"):
        if isinstance(val, float):
            if math.isnan(val):
                return "[dim]N/A[/]"
            return f"{val:{fmt_str}}"
        return str(val)

    # Row data
    row_defs = [
        ("Samples", "n", "d"),
        ("── Model ──", None, None),
        ("Accuracy", "accuracy", ".1%"),
        ("AUC", "auc", ".4f"),
        ("Brier Score", "brier", ".4f"),
        ("Log Loss", "log_loss", ".4f"),
        ("Mean |Edge|", "mean_edge", ".4f"),
        ("── BS Baseline ──", None, None),
        ("BS Accuracy", "bs_accuracy", ".1%"),
        ("BS AUC", "bs_auc", ".4f"),
        ("BS Brier", "bs_brier", ".4f"),
        ("── Model vs BS ──", None, None),
        ("Acc Edge", "edge_over_bs_acc", "+.1%"),
        ("Brier Edge", "edge_over_bs_brier", "+.4f"),
        ("── Distribution ──", None, None),
        ("Base Rate", "base_rate", ".1%"),
        ("Mean Predicted", "mean_pred", ".4f"),
        ("Mean Actual", "mean_actual", ".4f"),
    ]

    for label, key, fmt_str in row_defs:
        if key is None:
            table.add_section()
            table.add_row(f"[bold yellow]{label}[/]", *["" for _ in results])
            continue
        vals = []
        for r in results:
            v = r.get(key)
            if v is None:
                vals.append("[dim]--[/]")
            elif fmt_str == "d":
                vals.append(f"{v:,}")
            elif fmt_str.startswith("+"):
                # Signed format
                actual_fmt = fmt_str[1:]
                if isinstance(v, float) and math.isnan(v):
                    vals.append("[dim]N/A[/]")
                elif isinstance(v, float):
                    sign = "+" if v >= 0 else ""
                    formatted = f"{v:{actual_fmt}}"
                    color = "green" if v > 0 else ("red" if v < 0 else "white")
                    vals.append(f"[{color}]{sign}{formatted}[/]")
                else:
                    vals.append(str(v))
            else:
                vals.append(fmt(v, fmt_str))
        table.add_row(label, *vals)

    console.print(table)

    # ── Summary panel ──
    near_money_r = next((r for r in results if "BS Near" in r["label"]), None)
    all_r = results[0]

    if near_money_r and near_money_r.get("n", 0) > 0 and all_r.get("n", 0) > 0:
        nm_pct = near_money_r["n"] / all_r["n"] * 100
        acc_delta = near_money_r["accuracy"] - all_r["accuracy"]
        auc_delta = near_money_r.get("auc", 0) - all_r.get("auc", 0)

        nm_n = near_money_r["n"]
        all_n = all_r["n"]
        all_acc = all_r["accuracy"]
        nm_acc = near_money_r["accuracy"]
        all_auc = all_r.get("auc", 0)
        nm_auc = near_money_r.get("auc", 0)
        edge_acc = near_money_r.get("edge_over_bs_acc", 0)
        edge_brier = near_money_r.get("edge_over_bs_brier", 0)
        lines = [
            f"Near-money contracts: {nm_n:,} / {all_n:,}"
            f" ({nm_pct:.1f}% of validation set)",
            f"Accuracy: {all_acc:.1%} -> {nm_acc:.1%}"
            f" ({acc_delta:+.1%})",
            f"AUC: {all_auc:.4f} -> {nm_auc:.4f}"
            f" ({auc_delta:+.4f})",
            f"Model edge over BS (near-money):"
            f" {edge_acc:+.1%} accuracy,"
            f" {edge_brier:+.4f} Brier",
            "",
            "Interpretation:",
        ]

        # Assess the model's edge
        nm_edge_acc = near_money_r.get("edge_over_bs_acc", 0)
        nm_acc = near_money_r.get("accuracy", 0.5)
        if nm_acc > 0.55 and nm_edge_acc > 0.02:
            lines.append("  Model shows meaningful edge on near-money contracts.")
        elif nm_acc > 0.52:
            lines.append("  Model shows marginal edge on near-money contracts.")
        else:
            lines.append("  Model has no meaningful edge on near-money contracts.")
            lines.append("  Headline metrics are driven by easy deep ITM/OTM predictions.")

        console.print()
        console.print(
            Panel(
                "\n".join(lines),
                title="Near-Money Summary",
                border_style="yellow",
            )
        )

    # ── Per-strike breakdown ──
    console.print()
    strike_table = Table(
        title="Accuracy by Strike Percentage",
        show_header=True,
        header_style="bold cyan",
        title_style="bold",
    )
    strike_table.add_column("Strike %", style="bold", justify="right")
    strike_table.add_column("N", justify="right")
    strike_table.add_column("Model Acc", justify="right")
    strike_table.add_column("BS Acc", justify="right")
    strike_table.add_column("Model AUC", justify="right")
    strike_table.add_column("Edge (Acc)", justify="right")
    strike_table.add_column("Base Rate", justify="right")

    for pct in sorted(samples["strike_pct"].unique()):
        mask = samples["strike_pct"].values == pct
        n_sub = mask.sum()
        if n_sub < 10:
            continue
        y_t = y_true_full[mask]
        y_p = y_prob_full[mask]
        bs_p = bs_probs[mask]

        model_acc = float(np.mean((y_p >= 0.5).astype(int) == y_t))
        bs_acc = float(np.mean((bs_p >= 0.5).astype(int) == y_t))
        try:
            from sklearn.metrics import roc_auc_score

            model_auc = float(roc_auc_score(y_t, y_p))
        except ValueError:
            model_auc = float("nan")
        edge = model_acc - bs_acc
        base_rate = float(np.mean(y_t))

        edge_color = "green" if edge > 0.01 else ("red" if edge < -0.01 else "white")
        # Highlight near-money rows
        pct_style = "[bold]" if 0.90 <= pct <= 1.10 else ""
        pct_end = "[/]" if pct_style else ""

        strike_table.add_row(
            f"{pct_style}{pct:.0%}{pct_end}",
            f"{n_sub:,}",
            f"{model_acc:.1%}",
            f"{bs_acc:.1%}",
            f"{model_auc:.4f}" if not math.isnan(model_auc) else "N/A",
            f"[{edge_color}]{edge:+.1%}[/]",
            f"{base_rate:.1%}",
        )

    console.print(strike_table)

    # ── Per-expiry breakdown ──
    console.print()
    expiry_table = Table(
        title="Accuracy by Expiry Horizon",
        show_header=True,
        header_style="bold cyan",
        title_style="bold",
    )
    expiry_table.add_column("Expiry", style="bold", justify="right")
    expiry_table.add_column("N", justify="right")
    expiry_table.add_column("Model Acc", justify="right")
    expiry_table.add_column("BS Acc", justify="right")
    expiry_table.add_column("Near-$ Acc", justify="right")
    expiry_table.add_column("Near-$ N", justify="right")
    expiry_table.add_column("Edge (All)", justify="right")
    expiry_table.add_column("Edge (Near-$)", justify="right")

    for days in sorted(samples["expiry_days"].unique()):
        exp_mask = samples["expiry_days"].values == days
        nm_exp_mask = exp_mask & bs_near

        for mask, is_nm in [(exp_mask, False)]:
            n_sub = mask.sum()
            if n_sub < 10:
                continue
            y_t = y_true_full[mask]
            y_p = y_prob_full[mask]
            bs_p = bs_probs[mask]

            model_acc = float(np.mean((y_p >= 0.5).astype(int) == y_t))
            bs_acc = float(np.mean((bs_p >= 0.5).astype(int) == y_t))
            edge_all = model_acc - bs_acc

            # Near-money within this expiry
            nm_n = nm_exp_mask.sum()
            if nm_n >= 10:
                nm_y_t = y_true_full[nm_exp_mask]
                nm_y_p = y_prob_full[nm_exp_mask]
                nm_bs_p = bs_probs[nm_exp_mask]
                nm_acc = float(np.mean((nm_y_p >= 0.5).astype(int) == nm_y_t))
                nm_bs_acc = float(np.mean((nm_bs_p >= 0.5).astype(int) == nm_y_t))
                nm_edge = nm_acc - nm_bs_acc
            else:
                nm_acc = float("nan")
                nm_edge = float("nan")

            edge_color = "green" if edge_all > 0.01 else ("red" if edge_all < -0.01 else "white")
            nm_edge_color = (
                "green"
                if not math.isnan(nm_edge) and nm_edge > 0.01
                else ("red" if not math.isnan(nm_edge) and nm_edge < -0.01 else "white")
            )

            expiry_table.add_row(
                f"{days}d",
                f"{n_sub:,}",
                f"{model_acc:.1%}",
                f"{bs_acc:.1%}",
                f"{nm_acc:.1%}" if not math.isnan(nm_acc) else "N/A",
                f"{nm_n:,}",
                f"[{edge_color}]{edge_all:+.1%}[/]",
                f"[{nm_edge_color}]{nm_edge:+.1%}[/]" if not math.isnan(nm_edge) else "[dim]N/A[/]",
            )

    console.print(expiry_table)

    # ── Training metrics comparison ──
    if training_metrics:
        console.print()
        cmp_table = Table(
            title="Training Metrics vs This Analysis",
            show_header=True,
            header_style="bold cyan",
            title_style="bold",
        )
        cmp_table.add_column("Metric", style="bold")
        cmp_table.add_column("Training (val_cal)", justify="right")
        cmp_table.add_column("This Run (full val)", justify="right")
        cmp_table.add_column("This Run (near-$)", justify="right")

        for key, label, fmt_s in [
            ("accuracy", "Accuracy", ".1%"),
            ("auc", "AUC", ".4f"),
            ("brier", "Brier", ".4f"),
        ]:
            train_v = training_metrics.get(key)
            full_v = all_r.get(key)
            nm_v = near_money_r.get(key) if near_money_r else None

            cmp_table.add_row(
                label,
                f"{train_v:{fmt_s}}" if train_v is not None else "--",
                f"{full_v:{fmt_s}}" if full_v is not None else "--",
                f"{nm_v:{fmt_s}}" if nm_v is not None and not math.isnan(nm_v) else "--",
            )

        console.print(cmp_table)

    console.print()


if __name__ == "__main__":
    main()
