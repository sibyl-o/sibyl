"""Walk-forward backtesting for crypto binary contracts.

Trains on months 1..N, tests on month N+1, sliding forward.
Compares ML model vs implied-vol baseline.

Usage:
    backtester = CryptoBacktester(data_dir="data/crypto")
    results = backtester.run(assets=["BTC"], start_year=2022, end_year=2025)
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.model import _normal_cdf
from sibyl.learning.dirichlet_stacker import DirichletStacker

logger = logging.getLogger(__name__)


def _calibration_bins(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    n_bins: int = 10,
) -> list[tuple[float, float, int]]:
    """Compute calibration bins: (predicted_mean, observed_freq, count).

    For a perfectly calibrated model, predicted_mean ≈ observed_freq
    in each bin.
    """
    bins: list[tuple[float, float, int]] = []
    edges = np.linspace(0.0, 1.0, n_bins + 1)

    for i in range(n_bins):
        lo, hi = edges[i], edges[i + 1]
        mask = (y_pred >= lo) & (y_pred < hi) if i < n_bins - 1 else (y_pred >= lo)
        count = int(mask.sum())
        if count == 0:
            bins.append((float((lo + hi) / 2), 0.0, 0))
        else:
            pred_mean = float(y_pred[mask].mean())
            obs_freq = float(y_true[mask].mean())
            bins.append((pred_mean, obs_freq, count))

    return bins


# Default parameters
_STRIKE_PCTS = [0.90, 0.95, 0.97, 1.03, 1.05, 1.10]
_EXPIRY_DAYS = [1, 3, 7]
_TRAIN_MONTHS = 12
_KELLY_FRACTIONS = [0.05, 0.10, 0.15, 0.25]


@dataclass
class BacktestPeriod:
    """Results for a single test period."""

    start: datetime
    end: datetime
    n_samples: int = 0
    accuracy: float = 0.0
    brier: float = 0.0
    log_loss_val: float = 0.0
    kelly_roi: dict[float, float] = field(default_factory=dict)


@dataclass
class BacktestResult:
    """Full backtest results."""

    periods: list[BacktestPeriod] = field(default_factory=list)
    baseline_accuracy: float = 0.0
    baseline_brier: float = 0.0
    ml_accuracy: float = 0.0
    ml_brier: float = 0.0
    ml_auc: float = 0.0
    kelly_roi: dict[float, float] = field(default_factory=dict)
    n_total: int = 0
    # Aggregated predictions for calibration analysis
    all_ml_preds: list[float] = field(default_factory=list)
    all_labels: list[int] = field(default_factory=list)
    # Combined (Dirichlet stacker) predictions
    all_combined_preds: list[float] = field(default_factory=list)
    all_baseline_preds: list[float] = field(default_factory=list)
    combined_brier: float = 0.0
    combined_accuracy: float = 0.0
    combined_auc: float = 0.0
    combined_kelly_roi: dict[float, float] = field(default_factory=dict)

    @property
    def ml_beats_baseline(self) -> bool:
        return self.ml_brier < self.baseline_brier

    def calibration_analysis(self) -> dict[str, Any]:
        """Compute calibration metrics: ECE and per-bin breakdown.

        Returns:
            {"ece": float, "bins": [{"bin_lo": float, "bin_hi": float,
             "predicted": float, "observed": float, "count": int}, ...]}
        """
        if not self.all_labels:
            return {"ece": 0.0, "bins": []}

        y_true = np.array(self.all_labels)
        y_pred = np.array(self.all_ml_preds)
        raw_bins = _calibration_bins(y_true, y_pred)

        total = sum(c for _, _, c in raw_bins)
        ece = 0.0
        if total > 0:
            ece = sum(abs(pred - obs) * count / total for pred, obs, count in raw_bins if count > 0)

        edges = np.linspace(0.0, 1.0, 11)
        bins_out = []
        for i, (pred_mean, obs_freq, count) in enumerate(raw_bins):
            bins_out.append(
                {
                    "bin_lo": float(edges[i]),
                    "bin_hi": float(edges[i + 1]),
                    "predicted": pred_mean,
                    "observed": obs_freq,
                    "count": count,
                }
            )

        return {"ece": float(ece), "bins": bins_out}


class CryptoBacktester:
    """Walk-forward backtester for crypto binary contracts."""

    def __init__(
        self,
        data_dir: str = "data/crypto",
        interval: str = "1d",
    ) -> None:
        self._store = CryptoDataStore(data_dir)
        self._interval = interval
        self._extractor = CryptoFeatureExtractor(interval=interval)

    def run(
        self,
        assets: list[str] | None = None,
        start_year: int = 2022,
        end_year: int = 2025,
        *,
        train_months: int = _TRAIN_MONTHS,
        strike_pcts: list[float] | None = None,
        expiry_days: list[int] | None = None,
        kelly_fractions: list[float] | None = None,
        cost_per_round_trip_cents: int = 4,
    ) -> BacktestResult:
        """Run walk-forward backtest.

        Args:
            assets: Assets to backtest. Default: ["BTC"].
            start_year: First year to test (train window precedes this).
            end_year: Last year to include in test windows.
            train_months: Number of months in training window.
            strike_pcts: Strike grid as fractions of spot.
            expiry_days: Expiry horizons in days.
            kelly_fractions: Kelly fractions for ROI calculation.
            cost_per_round_trip_cents: Round-trip transaction cost in cents
                (entry + exit). Default 4 = Kalshi 2×(1¢ slippage + 1¢ fee).

        Returns:
            BacktestResult with per-period and aggregate metrics.
        """
        import xgboost as xgb
        from sklearn.metrics import (
            accuracy_score,
            brier_score_loss,
            log_loss,
            roc_auc_score,
        )

        assets = assets or ["BTC"]
        strike_pcts = strike_pcts or _STRIKE_PCTS
        expiry_days = expiry_days or _EXPIRY_DAYS
        kelly_fractions = kelly_fractions or _KELLY_FRACTIONS

        # Load all price data
        all_prices: dict[str, pd.DataFrame] = {}
        for asset in assets:
            df = self._store.load(asset, self._interval)
            if not df.empty:
                all_prices[asset] = df.sort_values("timestamp").reset_index(drop=True)

        if not all_prices:
            raise ValueError("No price data available for backtesting")

        # Generate all labeled samples
        all_samples = self._generate_all_samples(all_prices, strike_pcts, expiry_days)
        if all_samples.empty:
            raise ValueError("No samples generated for backtesting")

        feature_cols = self._extractor.feature_names()

        # Walk-forward: test each month
        result = BacktestResult()
        all_ml_preds: list[float] = []
        all_baseline_preds: list[float] = []
        all_combined_preds: list[float] = []
        all_labels: list[int] = []

        test_start = datetime(start_year, 1, 1, tzinfo=UTC)
        test_end = datetime(end_year + 1, 1, 1, tzinfo=UTC)

        current = test_start
        while current < test_end:
            next_month = _add_months(current, 1)
            train_start = _add_months(current, -train_months)

            train_mask = (all_samples["as_of"] >= pd.Timestamp(train_start)) & (
                all_samples["as_of"] < pd.Timestamp(current)
            )
            test_mask = (all_samples["as_of"] >= pd.Timestamp(current)) & (
                all_samples["as_of"] < pd.Timestamp(next_month)
            )

            train_df = all_samples[train_mask]
            test_df = all_samples[test_mask]

            if len(train_df) < 50 or len(test_df) < 10:
                current = next_month
                continue

            X_train = train_df[feature_cols].values
            y_train = train_df["label"].values
            X_test = test_df[feature_cols].values
            y_test = test_df["label"].values

            # M11: Train model for this window. Note: walk-forward backtest
            # uses simplified hyperparams (fixed n_estimators=200, max_depth=5)
            # compared to the trainer's Optuna/grid search results. This is
            # intentional: backtests measure strategy-level performance, not
            # model-level optimality. Using simpler params avoids overfitting
            # the backtest to specific hyperparameter regimes.
            _testing = os.environ.get("SIBYL_TEST_MODE", "").lower() in ("1", "true")
            model = xgb.XGBClassifier(
                n_estimators=10 if _testing else 200,
                max_depth=3 if _testing else 5,
                learning_rate=0.3 if _testing else 0.05,
                subsample=0.8,
                colsample_bytree=0.8,
                min_child_weight=5,
                eval_metric="logloss",
                random_state=42,
            )
            model.fit(X_train, y_train, verbose=False)

            # ML predictions
            ml_probs = model.predict_proba(X_test)[:, 1]

            # Compute per-asset 30d realized vol at test window start
            window_vols = self._realized_vols_at(all_prices, current)

            # Baseline predictions (Black-Scholes with dynamic vol)
            baseline_probs = np.array(
                [
                    self._baseline_predict(
                        row,
                        realized_vol=window_vols.get(row.get("asset", "BTC")),
                    )
                    for _, row in test_df.iterrows()
                ]
            )

            # Dirichlet stacker: fit on training data, evaluate on test data
            stacker = DirichletStacker(expert_names=["ml", "bs"])
            train_ml_probs = model.predict_proba(X_train)[:, 1]
            train_vols = self._realized_vols_at(all_prices, current)
            train_bs_probs = np.array(
                [
                    self._baseline_predict(
                        row,
                        realized_vol=train_vols.get(row.get("asset", "BTC")),
                    )
                    for _, row in train_df.iterrows()
                ]
            )
            stacker.fit(
                {"ml": train_ml_probs.tolist(), "bs": train_bs_probs.tolist()},
                y_train.tolist(),
            )

            combined_probs = np.array(
                [
                    stacker.combine(
                        {"ml": float(ml_p), "bs": float(bs_p)},
                        f"bt-{current.strftime('%Y%m')}-{idx}",
                    )
                    for idx, (ml_p, bs_p) in enumerate(zip(ml_probs, baseline_probs))
                ]
            )

            # Period metrics
            period = BacktestPeriod(
                start=current,
                end=next_month,
                n_samples=len(test_df),
                accuracy=float(accuracy_score(y_test, (ml_probs >= 0.5).astype(int))),
                brier=float(brier_score_loss(y_test, ml_probs)),
                log_loss_val=float(log_loss(y_test, ml_probs)),
            )

            # Kelly ROI for this period (cost-aware: use BS as market price proxy)
            for frac in kelly_fractions:
                roi = self._kelly_roi(
                    ml_probs,
                    y_test,
                    frac,
                    market_probs=baseline_probs,
                    cost_per_round_trip_cents=cost_per_round_trip_cents,
                )
                period.kelly_roi[frac] = roi

            result.periods.append(period)

            all_ml_preds.extend(ml_probs.tolist())
            all_baseline_preds.extend(baseline_probs.tolist())
            all_combined_preds.extend(combined_probs.tolist())
            all_labels.extend(y_test.tolist())

            logger.info(
                "Period %s: %d samples, acc=%.3f, brier=%.4f",
                current.strftime("%Y-%m"),
                len(test_df),
                period.accuracy,
                period.brier,
            )

            current = next_month

        # Aggregate metrics
        if all_labels:
            y_all = np.array(all_labels)
            ml_all = np.array(all_ml_preds)
            bl_all = np.array(all_baseline_preds)
            cb_all = np.array(all_combined_preds)

            result.n_total = len(y_all)
            result.all_ml_preds = all_ml_preds
            result.all_labels = all_labels
            result.all_baseline_preds = all_baseline_preds
            result.all_combined_preds = all_combined_preds
            result.ml_accuracy = float(accuracy_score(y_all, (ml_all >= 0.5).astype(int)))
            result.ml_brier = float(brier_score_loss(y_all, ml_all))
            result.ml_auc = float(roc_auc_score(y_all, ml_all))
            result.baseline_accuracy = float(accuracy_score(y_all, (bl_all >= 0.5).astype(int)))
            result.baseline_brier = float(brier_score_loss(y_all, bl_all))

            # Combined (Dirichlet stacker) aggregate metrics
            result.combined_accuracy = float(accuracy_score(y_all, (cb_all >= 0.5).astype(int)))
            result.combined_brier = float(brier_score_loss(y_all, cb_all))
            result.combined_auc = float(roc_auc_score(y_all, cb_all))

            for frac in kelly_fractions:
                result.kelly_roi[frac] = self._kelly_roi(
                    ml_all,
                    y_all,
                    frac,
                    market_probs=bl_all,
                    cost_per_round_trip_cents=cost_per_round_trip_cents,
                )
                result.combined_kelly_roi[frac] = self._kelly_roi(
                    cb_all,
                    y_all,
                    frac,
                    market_probs=bl_all,
                    cost_per_round_trip_cents=cost_per_round_trip_cents,
                )

        logger.info(
            "Backtest complete: %d periods, %d samples, "
            "ML brier=%.4f, BS brier=%.4f, combined brier=%.4f",
            len(result.periods),
            result.n_total,
            result.ml_brier,
            result.baseline_brier,
            result.combined_brier,
        )
        return result

    def _generate_all_samples(
        self,
        all_prices: dict[str, pd.DataFrame],
        strike_pcts: list[float],
        expiry_days: list[int],
    ) -> pd.DataFrame:
        """Generate labeled samples from all price data."""
        from sibyl.domains.base import ContractMetadata

        rows: list[dict[str, Any]] = []
        max_expiry = max(expiry_days)

        for asset, prices in all_prices.items():
            n = len(prices)
            for i in range(90, n - max_expiry):
                as_of = prices.iloc[i]["timestamp"].to_pydatetime()
                spot = float(prices.iloc[i]["close"])
                if spot <= 0:
                    continue

                for pct in strike_pcts:
                    strike = int(spot * pct)
                    if strike <= 0:
                        continue

                    for days in expiry_days:
                        future_idx = i + days
                        if future_idx >= n:
                            continue

                        future_price = float(prices.iloc[future_idx]["close"])
                        label = 1 if future_price > strike else 0

                        expiry_dt = as_of + timedelta(days=days)
                        meta = ContractMetadata(
                            domain="crypto",
                            contract_type="price_above",
                            raw_id=f"BT-{asset}-{strike}-{days}d",
                            extra={
                                "asset": asset,
                                "strike": strike,
                                "expiry_year": expiry_dt.year,
                                "expiry_month": expiry_dt.month,
                                "expiry_day": expiry_dt.day,
                            },
                        )

                        features = self._extractor.extract(
                            prices.iloc[: i + 1],
                            meta,
                            as_of,
                        )
                        row: dict[str, Any] = {**features}
                        row["label"] = label
                        row["as_of"] = as_of
                        row["asset"] = asset
                        row["strike"] = strike
                        row["spot"] = spot
                        row["expiry_days"] = days

                        rows.append(row)

        if not rows:
            return pd.DataFrame()

        result = pd.DataFrame(rows)
        core_cols = self._extractor.core_feature_names()
        return result.dropna(subset=core_cols).reset_index(drop=True)

    @staticmethod
    def _realized_vols_at(
        all_prices: dict[str, pd.DataFrame],
        as_of: datetime,
    ) -> dict[str, float]:
        """Compute 30d annualized realized vol per asset at a point in time."""
        vols: dict[str, float] = {}
        as_of_ts = pd.Timestamp(as_of)

        for asset, prices in all_prices.items():
            ts_col = prices["timestamp"]
            if hasattr(ts_col.dt, "tz") and ts_col.dt.tz is not None:
                if as_of_ts.tzinfo is None:
                    as_of_ts = as_of_ts.tz_localize("UTC")
            mask = prices["timestamp"] <= as_of_ts
            hist = prices[mask]
            if len(hist) >= 31:
                close = hist["close"].values[-31:]
                log_returns = np.diff(np.log(close.astype(float)))
                daily_vol = float(np.std(log_returns))
                if daily_vol > 0:
                    vols[asset] = daily_vol * math.sqrt(365)

        return vols

    def _baseline_predict(
        self,
        row: pd.Series,
        realized_vol: float | None = None,
    ) -> float:
        """Black-Scholes baseline prediction for a sample.

        Uses realized_vol when provided, else falls back to asset-specific
        default.
        """
        from sibyl.domains.crypto.model import (
            DEFAULT_BTC_VOL,
            DEFAULT_ETH_VOL,
            DEFAULT_RISK_FREE,
        )

        spot = row.get("spot", 0)
        strike = row.get("strike", 0)
        days = row.get("expiry_days", 7)
        asset = row.get("asset", "BTC")

        if spot <= 0 or strike <= 0 or days <= 0:
            return 0.5

        tte = days / 365.25
        default_vols = {"BTC": DEFAULT_BTC_VOL, "ETH": DEFAULT_ETH_VOL}
        vol = realized_vol if realized_vol is not None else default_vols.get(asset, DEFAULT_BTC_VOL)
        r = DEFAULT_RISK_FREE

        d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte) / (vol * math.sqrt(tte))
        return max(0.01, min(0.99, _normal_cdf(d2)))

    def _kelly_roi(
        self,
        probs: np.ndarray,
        labels: np.ndarray,
        fraction: float,
        *,
        market_probs: np.ndarray | None = None,
        cost_per_round_trip_cents: int = 4,
    ) -> float:
        """Compute Kelly ROI over a set of bets.

        Uses market_probs (BS baseline) as the implied market price instead
        of a fixed 50¢ assumption. Deducts round-trip transaction costs from
        each bet's P&L.

        Args:
            probs: Model predicted probabilities.
            labels: Actual outcomes (0 or 1).
            fraction: Kelly fraction to bet.
            market_probs: Market-implied probabilities (BS baseline).
                Falls back to 0.50 if not provided (legacy behavior).
            cost_per_round_trip_cents: Round-trip cost in cents (default 4).
        """
        bankroll = 1.0  # Normalized
        cost_frac = cost_per_round_trip_cents / 100.0  # Cost as fraction of $1

        for i, (prob, label) in enumerate(zip(probs, labels)):
            market_p = float(market_probs[i]) if market_probs is not None else 0.5
            # Clamp market price to tradeable range
            market_p = max(0.01, min(0.99, market_p))

            # Edge vs market price (not vs 50¢)
            edge = prob - market_p
            if abs(edge) < 0.02:
                continue  # Skip low-edge bets

            # Bet size as fraction of bankroll, scaled by edge magnitude
            bet = bankroll * fraction * abs(edge)
            bet = min(bet, bankroll * 0.10)  # Cap at 10% per bet

            # P&L calculation with costs
            if edge > 0:
                # Bet YES at market_p: win pays (1 - market_p), lose costs market_p
                if label == 1:
                    bankroll += bet * (1.0 - market_p) / market_p - bet * cost_frac
                else:
                    bankroll -= bet + bet * cost_frac
            else:
                # Bet NO at (1 - market_p): win pays market_p, lose costs (1 - market_p)
                no_price = 1.0 - market_p
                if label == 0:
                    bankroll += bet * market_p / no_price - bet * cost_frac
                else:
                    bankroll -= bet + bet * cost_frac

            if bankroll <= 0:
                return -1.0

        return bankroll - 1.0  # ROI


def _add_months(dt: datetime, months: int) -> datetime:
    """Add months to a datetime, handling year rollover.

    L3: Uses min(dt.day, 28) to avoid invalid dates when adding months
    to dates like Jan 31 (which would otherwise produce Feb 31). This
    means all dates are clamped to the 28th, losing 1-3 days for
    months with 29-31 days. This is acceptable for monthly walk-forward
    windows where the exact day boundary doesn't affect results.
    """
    month = dt.month + months
    year = dt.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    day = min(dt.day, 28)  # Safe day — see docstring
    return datetime(year, month, day, tzinfo=UTC)
