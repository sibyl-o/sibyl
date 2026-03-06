"""Crypto volatility bridge for cross-domain spillover signals.

Reads BTC daily OHLCV and Fear & Greed data to compute volatility
spillover signals consumed by equities and economics extractors.

BTC realized vol leads VIX by 1-3 days during risk-off episodes
(Corbet et al. 2020). Extreme Fear & Greed values (<20 or >80)
precede macro regime shifts.

Usage:
    bridge = CryptoVolatilityBridge(data_dir="data/crypto")
    signals = bridge.compute_signals()
    fear_greed = bridge.get_fear_greed()
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_CACHE_TTL = 3600  # 1 hour — vol moves faster than breadth


class CryptoVolatilityBridge:
    """Compute BTC volatility spillover signals for cross-domain use.

    Parameters
    ----------
    data_dir:
        Directory containing ``BTC_1d.parquet`` and ``fear_greed.parquet``.
    """

    def __init__(self, data_dir: str | Path = "data/crypto") -> None:
        self._data_dir = Path(data_dir)
        self._signal_cache: tuple[float, dict[str, float]] | None = None
        self._fg_cache: tuple[float, float | None] | None = None

    def compute_signals(self) -> dict[str, float]:
        """Compute 7 BTC volatility spillover signals.

        Returns dict with keys:
            btc_vol_zscore_30d: BTC 7d vol z-score vs 30d history.
            btc_vol_term_structure: vol_90d / vol_7d (>1 = contango).
            btc_jump_ratio: Jump component ratio (Barndorff-Nielsen).
            btc_regime_conviction: Trend strength from price momentum.
            btc_vol_of_vol: Volatility of volatility (regime uncertainty).
            crypto_vol_spillover: Vol regime interaction signal.
            btc_vol_momentum: (vol_7d - vol_30d) / vol_30d.
        """
        if self._signal_cache is not None:
            ts, cached = self._signal_cache
            if time.monotonic() - ts < _CACHE_TTL:
                return cached

        result: dict[str, float] = {
            "btc_vol_zscore_30d": float("nan"),
            "btc_vol_term_structure": float("nan"),
            "btc_jump_ratio": float("nan"),
            "btc_regime_conviction": float("nan"),
            "btc_vol_of_vol": float("nan"),
            "crypto_vol_spillover": float("nan"),
            "btc_vol_momentum": float("nan"),
        }

        path = self._data_dir / "BTC_1d.parquet"
        if not path.exists():
            return result

        try:
            df = pd.read_parquet(path, columns=["timestamp", "close", "high", "low"])
            df = df.sort_values("timestamp").reset_index(drop=True)

            if len(df) < 100:
                return result

            close = df["close"].values.astype(float)
            _high = df["high"].values.astype(float)  # noqa: F841
            _low = df["low"].values.astype(float)  # noqa: F841

            log_returns = np.diff(np.log(close))

            # Realized vol at different horizons
            vol_7d = float(np.std(log_returns[-7:], ddof=1)) * np.sqrt(365)
            vol_30d = float(np.std(log_returns[-30:], ddof=1)) * np.sqrt(365)
            vol_90d = float(np.std(log_returns[-90:], ddof=1)) * np.sqrt(365)

            # 1. BTC vol z-score: current 7d vol vs 30d rolling history
            rolling_vols = []
            for i in range(30, len(log_returns)):
                rv = float(np.std(log_returns[i - 7:i], ddof=1)) * np.sqrt(365)
                rolling_vols.append(rv)

            if rolling_vols:
                vol_mean = float(np.mean(rolling_vols))
                vol_std = float(np.std(rolling_vols, ddof=1))
                if vol_std > 1e-10:
                    result["btc_vol_zscore_30d"] = (vol_7d - vol_mean) / vol_std

            # 2. Vol term structure: vol_90d / vol_7d
            if vol_7d > 1e-10:
                result["btc_vol_term_structure"] = vol_90d / vol_7d

            # 3. Jump ratio (Barndorff-Nielsen bipower variation)
            abs_ret = np.abs(log_returns[-30:])
            if len(abs_ret) >= 3:
                rv = float(np.sum(log_returns[-30:] ** 2))
                # Bipower variation: sum of |r_t| * |r_{t-1}|
                bv = (np.pi / 2) * float(
                    np.sum(abs_ret[1:] * abs_ret[:-1])
                )
                if bv > 1e-10:
                    # Jump ratio: (RV - BV) / RV, clipped to [0, 1]
                    jump = max(0.0, min(1.0, (rv - bv) / rv))
                    result["btc_jump_ratio"] = jump

            # 4. Regime conviction: momentum-based trend strength
            # 30d return normalized by vol
            if len(close) >= 31 and vol_30d > 1e-10:
                ret_30d = close[-1] / close[-31] - 1.0
                result["btc_regime_conviction"] = ret_30d / vol_30d

            # 5. Vol of vol: std of rolling 7d vols over last 30 periods
            if len(rolling_vols) >= 10:
                recent_vols = rolling_vols[-30:]
                result["btc_vol_of_vol"] = float(np.std(recent_vols, ddof=1))

            # 6. Crypto vol spillover: vol_zscore amplified by vol regime
            # High vol_zscore + high vol_of_vol = stronger spillover
            zscore = result.get("btc_vol_zscore_30d", float("nan"))
            vov = result.get("btc_vol_of_vol", float("nan"))
            if not (np.isnan(zscore) or np.isnan(vov)):
                result["crypto_vol_spillover"] = zscore * (1.0 + vov)

            # 7. Vol momentum: (vol_7d - vol_30d) / vol_30d
            if vol_30d > 1e-10:
                result["btc_vol_momentum"] = (vol_7d - vol_30d) / vol_30d

        except Exception:
            logger.debug("CryptoVolatilityBridge computation failed", exc_info=True)

        self._signal_cache = (time.monotonic(), result)
        return result

    def get_fear_greed(self) -> float | None:
        """Get latest Crypto Fear & Greed index value (0-100).

        Returns normalized 0-1 scale value, or None if unavailable.
        """
        if self._fg_cache is not None:
            ts, cached = self._fg_cache
            if time.monotonic() - ts < _CACHE_TTL:
                return cached

        path = self._data_dir / "fear_greed.parquet"
        if not path.exists():
            return None

        try:
            df = pd.read_parquet(path, columns=["timestamp", "value"])
            df = df.sort_values("timestamp")
            if df.empty:
                return None
            val = float(df["value"].iloc[-1]) / 100.0  # Normalize to 0-1
            self._fg_cache = (time.monotonic(), val)
            return val
        except Exception:
            logger.debug("Fear & Greed loading failed", exc_info=True)
            return None

    def invalidate(self) -> None:
        """Force cache invalidation."""
        self._signal_cache = None
        self._fg_cache = None
