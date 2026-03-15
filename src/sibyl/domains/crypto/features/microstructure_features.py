"""Market microstructure features adapted from execution-layer models.

Computes 8 features from OHLCV bar data that capture informed trading
activity, order flow clustering, and liquidity toxicity — signals that
the execution layer models (Kyle Lambda, Hawkes, Huang-Stoll, VPIN)
estimate from tick data, here approximated at bar-level granularity.

Features:
    micro_kyle_lambda        — Price impact per unit signed volume (OLS slope)
    micro_kyle_lambda_zscore — Z-score of lambda vs 30-bar rolling mean
    micro_hawkes_intensity   — Clustered activity intensity from volume spikes
    micro_hawkes_branching   — Branching ratio (self-excitation strength)
    micro_trade_imbalance    — Buy volume / total volume (tick test proxy)
    micro_spread_info_share  — Information component of spread (Huang-Stoll)
    micro_vpin               — Volume-synchronized informed trading probability
    micro_order_flow_toxicity — Composite toxicity score

Academic references:
    Kyle (1985) — Continuous Auctions and Insider Trading
    Hawkes (1971) — Spectra of some self-exciting point processes
    Huang & Stoll (1997) — The components of the bid-ask spread
    Easley, López de Prado & O'Hara (2012) — VPIN

Usage:
    extractor = MicrostructureFeatureExtractor(interval="1h")
    features = extractor.extract(close, high, low, volume)
"""

from __future__ import annotations

import math

import numpy as np

_BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}

# Minimum bars required for any microstructure feature
_MIN_BARS = 30


class MicrostructureFeatureExtractor:
    """Extract market microstructure features from OHLCV data."""

    def __init__(self, *, interval: str = "1d") -> None:
        self._interval = interval
        self._bpd = _BARS_PER_DAY.get(interval, 1)

    def _bars(self, days: int) -> int:
        return max(1, days * self._bpd)

    def extract(
        self,
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        volume: np.ndarray,
    ) -> dict[str, float]:
        """Compute 8 microstructure features from OHLCV arrays.

        Args:
            close: 1-D close prices, oldest-first.
            high: 1-D high prices.
            low: 1-D low prices.
            volume: 1-D trading volumes.

        Returns:
            Dict of feature_name -> value. NaN if insufficient data.
        """
        nan = float("nan")
        features: dict[str, float] = {n: nan for n in self.feature_names()}

        if len(close) < _MIN_BARS:
            return features

        features.update(self._kyle_lambda_features(close, volume))
        features.update(self._hawkes_features(volume))
        features.update(self._trade_imbalance(close, volume))
        features.update(self._spread_info_features(close, high, low))
        features.update(self._vpin_features(close, volume))
        features.update(self._toxicity_composite(features))

        return features

    def feature_names(self) -> list[str]:
        return [
            "micro_kyle_lambda",
            "micro_kyle_lambda_zscore",
            "micro_hawkes_intensity",
            "micro_hawkes_branching",
            "micro_trade_imbalance",
            "micro_spread_info_share",
            "micro_vpin",
            "micro_order_flow_toxicity",
        ]

    # ------------------------------------------------------------------
    # Kyle Lambda from OHLCV (approximate signed volume)
    # ------------------------------------------------------------------

    def _kyle_lambda_features(
        self,
        close: np.ndarray,
        volume: np.ndarray,
    ) -> dict[str, float]:
        """Kyle's Lambda from bar-level price impact.

        Approximates signed volume from close-vs-open direction:
            signed_vol = volume * sign(close - prev_close)
        Then regresses price_change ~ signed_vol via OLS.
        """
        nan = float("nan")
        window = self._bars(30)
        n = len(close)

        if n < window + 1:
            return {"micro_kyle_lambda": nan, "micro_kyle_lambda_zscore": nan}

        price_changes = np.diff(close)
        # Sign volume by bar direction (Lee-Ready tick test approximation)
        signs = np.sign(price_changes)
        signs[signs == 0] = 1.0  # Tie-break: treat zero-change as buy
        signed_vol = volume[1:] * signs

        # Rolling lambda estimates
        lambdas = []
        for i in range(max(0, len(price_changes) - window), len(price_changes)):
            start = max(0, i - window + 1)
            dp = price_changes[start : i + 1]
            sv = signed_vol[start : i + 1]
            lam = self._ols_slope(dp, sv)
            if lam is not None:
                lambdas.append(lam)

        if not lambdas:
            return {"micro_kyle_lambda": nan, "micro_kyle_lambda_zscore": nan}

        current_lambda = lambdas[-1]

        # Z-score vs rolling history
        if len(lambdas) >= 10:
            mean_lam = np.mean(lambdas)
            std_lam = np.std(lambdas)
            zscore = (current_lambda - mean_lam) / std_lam if std_lam > 0 else 0.0
        else:
            zscore = 0.0

        return {
            "micro_kyle_lambda": float(current_lambda),
            "micro_kyle_lambda_zscore": float(zscore),
        }

    @staticmethod
    def _ols_slope(y: np.ndarray, x: np.ndarray) -> float | None:
        """Ridge-regularised OLS slope (matches execution KyleLambda)."""
        n = len(y)
        if n < 10:
            return None
        reg = 1e-8
        x_mean = np.mean(x)
        y_mean = np.mean(y)
        xc = x - x_mean
        yc = y - y_mean
        denom = float(np.dot(xc, xc)) + reg
        if denom <= 0:
            return None
        return float(np.dot(xc, yc)) / denom

    # ------------------------------------------------------------------
    # Hawkes-like clustering from volume bursts
    # ------------------------------------------------------------------

    def _hawkes_features(self, volume: np.ndarray) -> dict[str, float]:
        """Hawkes-inspired clustering from volume spike arrivals.

        Rather than fitting a full Hawkes MLE on tick data, we use volume
        spikes (> 2x median) as proxy "events" and compute:
        - intensity: rate of recent spikes (exponentially weighted)
        - branching: autocorrelation of spike indicator (self-excitation proxy)
        """
        nan = float("nan")
        window = self._bars(30)
        n = len(volume)

        if n < window:
            return {"micro_hawkes_intensity": nan, "micro_hawkes_branching": nan}

        vol_window = volume[-window:]
        median_vol = np.median(vol_window)
        if median_vol <= 0:
            return {"micro_hawkes_intensity": nan, "micro_hawkes_branching": nan}

        # Spike indicator: volume > 2x median
        spikes = (vol_window > 2.0 * median_vol).astype(float)
        _ = float(np.mean(spikes))  # spike_rate reserved for future use

        # Exponentially weighted intensity (recent spikes count more)
        # Decay = exp(-0.1 * bars_ago)
        weights = np.exp(-0.1 * np.arange(window)[::-1])
        intensity = float(np.dot(spikes, weights) / np.sum(weights))

        # Branching ratio proxy: lag-1 autocorrelation of spike indicator
        if len(spikes) >= 3 and np.std(spikes) > 0:
            s_t = spikes[1:]
            s_t1 = spikes[:-1]
            autocorr = float(np.corrcoef(s_t, s_t1)[0, 1])
            if not math.isfinite(autocorr):
                autocorr = 0.0
            branching = max(0.0, min(autocorr, 0.99))  # Clamp to [0, 0.99]
        else:
            branching = 0.0

        return {
            "micro_hawkes_intensity": intensity,
            "micro_hawkes_branching": branching,
        }

    # ------------------------------------------------------------------
    # Trade imbalance (Lee-Ready tick test on bars)
    # ------------------------------------------------------------------

    def _trade_imbalance(
        self,
        close: np.ndarray,
        volume: np.ndarray,
    ) -> dict[str, float]:
        """Buy volume / total volume using tick test classification.

        Close > prev_close → buy bar, else sell bar.
        """
        window = self._bars(14)
        n = len(close)

        if n < window + 1:
            return {"micro_trade_imbalance": float("nan")}

        changes = np.diff(close[-window - 1 :])
        vol_window = volume[-window:]

        buy_vol = float(np.sum(vol_window[changes > 0]))
        sell_vol = float(np.sum(vol_window[changes < 0]))
        total = buy_vol + sell_vol

        if total <= 0:
            return {"micro_trade_imbalance": 0.5}

        return {"micro_trade_imbalance": buy_vol / total}

    # ------------------------------------------------------------------
    # Spread information share (Huang-Stoll from OHLCV)
    # ------------------------------------------------------------------

    def _spread_info_features(
        self,
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
    ) -> dict[str, float]:
        """Information component of spread (Huang-Stoll proxy from OHLCV).

        Uses the Corwin-Schultz (2012) high-low spread estimator, then
        decomposes using return autocorrelation (adverse selection proxy).

        High adverse selection = informed traders picking off stale quotes.
        """
        nan = float("nan")
        window = self._bars(20)
        n = len(close)

        if n < window:
            return {"micro_spread_info_share": nan}

        h = high[-window:]
        lo = low[-window:]
        c = close[-window:]

        # Corwin-Schultz spread from high-low ratio
        with np.errstate(divide="ignore", invalid="ignore"):
            beta = np.log(h / lo) ** 2
        # 2-bar high-low estimator
        beta_sum = beta[:-1] + beta[1:]
        gamma = np.log(np.maximum(h[:-1], h[1:]) / np.minimum(lo[:-1], lo[1:])) ** 2

        valid = np.isfinite(beta_sum) & np.isfinite(gamma) & (beta_sum > 0)
        if not np.any(valid):
            return {"micro_spread_info_share": nan}

        # Average of consecutive single-bar betas (the formula expects mean beta, not sum)
        beta_avg = beta_sum[valid] / 2.0
        alpha_cs = (np.sqrt(2 * beta_avg) - np.sqrt(beta_avg)) / (3 - 2 * np.sqrt(2))
        alpha_cs = np.maximum(alpha_cs, 0)

        # Median spread estimate
        spread_est = float(np.median(alpha_cs))

        # Adverse selection proxy: fraction of spread explained by
        # permanent price impact (mean absolute return / spread)
        returns = np.abs(np.diff(np.log(c)))
        mean_abs_return = float(np.mean(returns[np.isfinite(returns)]))

        if spread_est > 0:
            info_share = min(1.0, mean_abs_return / spread_est)
        else:
            info_share = 0.0

        return {"micro_spread_info_share": info_share}

    # ------------------------------------------------------------------
    # VPIN (Volume-Synchronized Probability of Informed Trading)
    # ------------------------------------------------------------------

    def _vpin_features(
        self,
        close: np.ndarray,
        volume: np.ndarray,
    ) -> dict[str, float]:
        """VPIN from bar-level volume bucketing.

        Easley, López de Prado & O'Hara (2012):
        1. Classify each bar as buy/sell using tick test
        2. Bucket into volume bars of size V_bucket
        3. VPIN = mean(|buy_vol - sell_vol|) / V_bucket across recent buckets
        """
        nan = float("nan")
        n = len(close)
        window = self._bars(30)

        if n < window + 1:
            return {"micro_vpin": nan}

        changes = np.diff(close[-window - 1 :])
        vol_window = volume[-window:]

        total_vol = float(np.sum(vol_window))
        if total_vol <= 0:
            return {"micro_vpin": nan}

        # Target 10 volume buckets
        n_buckets = 10
        v_bucket = total_vol / n_buckets

        if v_bucket <= 0:
            return {"micro_vpin": nan}

        # Accumulate volume into buckets, tracking buy/sell per bucket
        buy_cum = 0.0
        sell_cum = 0.0
        vol_cum = 0.0
        bucket_imbalances: list[float] = []

        for i in range(len(changes)):
            v = vol_window[i]
            if changes[i] > 0:
                buy_cum += v
            elif changes[i] < 0:
                sell_cum += v
            else:
                buy_cum += v / 2
                sell_cum += v / 2
            vol_cum += v

            while vol_cum >= v_bucket and v_bucket > 0:
                imbalance = abs(buy_cum - sell_cum)
                bucket_imbalances.append(imbalance / v_bucket)
                vol_cum -= v_bucket
                # Carry over excess volume proportionally into the next bucket
                # rather than discarding it.
                if buy_cum + sell_cum > 0:
                    carry_ratio = vol_cum / (buy_cum + sell_cum) if vol_cum > 0 else 0.0
                    carry_ratio = min(carry_ratio, 1.0)
                    buy_cum *= carry_ratio
                    sell_cum *= carry_ratio
                else:
                    buy_cum = 0.0
                    sell_cum = 0.0

        if not bucket_imbalances:
            return {"micro_vpin": nan}

        return {"micro_vpin": float(np.mean(bucket_imbalances))}

    # ------------------------------------------------------------------
    # Composite toxicity
    # ------------------------------------------------------------------

    def _toxicity_composite(self, features: dict[str, float]) -> dict[str, float]:
        """Composite order flow toxicity score.

        Combines VPIN, spread information share, and Hawkes intensity
        into a single [0, 1] composite. High values = toxic flow regime.
        """
        vpin = features.get("micro_vpin", float("nan"))
        info = features.get("micro_spread_info_share", float("nan"))
        hawkes = features.get("micro_hawkes_intensity", float("nan"))

        components = []
        if math.isfinite(vpin):
            components.append(min(vpin, 1.0))
        if math.isfinite(info):
            components.append(info)
        if math.isfinite(hawkes):
            components.append(min(hawkes, 1.0))

        if not components:
            return {"micro_order_flow_toxicity": float("nan")}

        return {"micro_order_flow_toxicity": float(np.mean(components))}
