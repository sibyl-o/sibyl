"""Crypto-specific 4H HMM regime detection with volume confirmation.

3-state Gaussian HMM trained on 4-hour crypto data with asymmetric
transition priors (bull→bear harder than bear→bull) and volume-confirmed
regime changes.

Confirmation logic:
    A regime switch is "confirmed" when the HMM holds the new state for
    N consecutive bars AND volume exceeds the 20-bar median. This filters
    out noisy single-bar flips common in crypto.

Reference:
    Hamilton (1989) — Regime-switching models.
    Bulla & Bulla (2006) — HMM for financial returns.
"""

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CryptoHMMConfig:
    """Configuration for crypto 4H HMM regime detection."""

    n_states: int = 3
    confirmation_bars: int = 3
    volume_median_window: int = 20
    n_iter: int = 100
    random_state: int = 42
    bull_to_bear_prior: float = 0.02
    bear_to_bull_prior: float = 0.02


class CryptoHMMRegime:
    """3-state HMM for crypto regime detection on 4-hour bars.

    Features: [log_return_4h, rolling_vol_28bar, log_volume]

    States sorted by descending mean return:
      - 0 = bull
      - 1 = neutral
      - 2 = bear

    Volume-confirmed transitions require N consecutive bars in the
    new state with above-median volume.
    """

    def __init__(self, config: CryptoHMMConfig | None = None) -> None:
        self._config = config or CryptoHMMConfig()
        self._model: Any = None
        self._state_order: list[int] | None = None
        self._fitted = False
        # Confirmation tracking
        self._recent_states: deque[int] = deque(maxlen=self._config.confirmation_bars)
        self._confirmed_regime: int | None = None

    @property
    def config(self) -> CryptoHMMConfig:
        return self._config

    @property
    def fitted(self) -> bool:
        return self._fitted

    def fit(self, prices_4h: pd.DataFrame) -> CryptoHMMRegime:
        """Fit HMM on 4-hour OHLCV data.

        Args:
            prices_4h: DataFrame with columns [close, volume].
                Must have at least 200 rows.

        Returns:
            self for chaining.
        """
        try:
            from hmmlearn.hmm import GaussianHMM
        except ImportError:
            raise ImportError(
                "hmmlearn is required for CryptoHMMRegime. Install with: pip install hmmlearn"
            )

        close = prices_4h["close"].values.astype(np.float64)
        volume = prices_4h["volume"].values.astype(np.float64)
        n = len(close)

        if n < 200:
            raise ValueError(f"Need at least 200 bars, got {n}")

        # Features
        log_ret = np.diff(np.log(close))
        # Rolling 28-bar vol (~ 7 days on 4H bars)
        rolling_vol = np.array(
            [np.std(log_ret[max(0, i - 27) : i + 1]) for i in range(len(log_ret))]
        )
        log_vol = np.log1p(volume[1:])  # align with returns

        X = np.column_stack([log_ret, rolling_vol, log_vol])

        # Remove rows with NaN/inf
        valid = np.all(np.isfinite(X), axis=1)
        X = X[valid]

        if len(X) < 100:
            raise ValueError(f"Insufficient valid data after cleaning: {len(X)}")

        cfg = self._config

        # Asymmetric transition prior
        n_s = cfg.n_states
        transmat_init = np.full((n_s, n_s), 1.0 / n_s)
        # Make bull→bear and bear→bull transitions low-probability
        for i in range(n_s):
            for j in range(n_s):
                if abs(i - j) == n_s - 1:
                    transmat_init[i, j] = cfg.bull_to_bear_prior
            # Renormalize row
            transmat_init[i] /= transmat_init[i].sum()

        model = GaussianHMM(
            n_components=n_s,
            covariance_type="full",
            n_iter=cfg.n_iter,
            random_state=cfg.random_state,
            init_params="mc",  # init means and covars from data, not transmat
        )
        model.transmat_ = transmat_init
        model.fit(X)

        # Sort by descending mean return (state 0 = bull)
        mean_returns = model.means_[:, 0]
        self._state_order = [int(x) for x in np.argsort(-mean_returns)]
        self._model = model
        self._fitted = True

        logger.info(
            "CryptoHMMRegime fitted: %d states, %d bars, mean_ret=%s",
            n_s,
            len(X),
            [f"{model.means_[s, 0]:.6f}" for s in self._state_order],
        )
        return self

    def predict(self, prices_4h: pd.DataFrame) -> dict[str, float | bool]:
        """Predict current crypto regime with volume confirmation.

        Args:
            prices_4h: Recent 4H OHLCV DataFrame (at least 30 rows).

        Returns:
            Dict with crypto_hmm_regime, crypto_hmm_confirmed, crypto_hmm_raw.
        """
        result: dict[str, Any] = {
            "crypto_hmm_regime": float("nan"),
            "crypto_hmm_confirmed": False,
            "crypto_hmm_raw": float("nan"),
        }

        if not self._fitted or self._model is None or self._state_order is None:
            return result

        close = prices_4h["close"].values.astype(np.float64)
        volume = prices_4h["volume"].values.astype(np.float64)

        if len(close) < 30:
            return result

        try:
            log_ret = np.diff(np.log(close))
            rolling_vol = np.array(
                [np.std(log_ret[max(0, i - 27) : i + 1]) for i in range(len(log_ret))]
            )
            log_vol = np.log1p(volume[1:])

            X = np.column_stack([log_ret, rolling_vol, log_vol])
            valid = np.all(np.isfinite(X), axis=1)
            X = X[valid]

            if len(X) < 10:
                return result

            hidden = self._model.predict(X)
            raw_state = int(hidden[-1])
            semantic = self._state_order.index(raw_state)
            result["crypto_hmm_raw"] = float(semantic)

            # Volume confirmation
            cfg = self._config
            self._recent_states.append(semantic)

            vol_median = float(np.median(volume[-cfg.volume_median_window :]))
            current_vol = float(volume[-1])
            vol_above_median = current_vol > vol_median

            confirmed = (
                len(self._recent_states) >= cfg.confirmation_bars
                and len(set(self._recent_states)) == 1
                and vol_above_median
            )

            if confirmed:
                self._confirmed_regime = semantic

            regime = self._confirmed_regime if self._confirmed_regime is not None else semantic
            result["crypto_hmm_regime"] = float(regime)
            result["crypto_hmm_confirmed"] = confirmed

        except Exception:
            logger.debug("CryptoHMMRegime.predict() failed", exc_info=True)

        return result

    @staticmethod
    def aggregate_to_4h(df_1h: pd.DataFrame) -> pd.DataFrame:
        """Resample 1-hour OHLCV to 4-hour bars.

        Args:
            df_1h: DataFrame with columns [open, high, low, close, volume]
                and a DatetimeIndex.

        Returns:
            4-hour resampled DataFrame.
        """
        return (
            df_1h.resample("4h")
            .agg(
                {
                    "open": "first",
                    "high": "max",
                    "low": "min",
                    "close": "last",
                    "volume": "sum",
                }
            )
            .dropna()
        )

    def save(self, path: str | Path) -> None:
        """Save fitted model to JSON."""
        if not self._fitted or self._model is None:
            raise ValueError("Model not fitted")

        data: dict[str, Any] = {
            "config": {
                "n_states": self._config.n_states,
                "confirmation_bars": self._config.confirmation_bars,
                "volume_median_window": self._config.volume_median_window,
                "n_iter": self._config.n_iter,
                "random_state": self._config.random_state,
                "bull_to_bear_prior": self._config.bull_to_bear_prior,
                "bear_to_bull_prior": self._config.bear_to_bull_prior,
            },
            "state_order": self._state_order,
            "means": self._model.means_.tolist(),
            "covars": self._model.covars_.tolist(),
            "transmat": self._model.transmat_.tolist(),
            "startprob": self._model.startprob_.tolist(),
        }
        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> CryptoHMMRegime:
        """Load a previously fitted model."""
        try:
            from hmmlearn.hmm import GaussianHMM
        except ImportError:
            raise ImportError("hmmlearn is required to load CryptoHMMRegime")

        data = json.loads(Path(path).read_text())
        cfg = CryptoHMMConfig(**data["config"])
        detector = cls(config=cfg)

        model = GaussianHMM(
            n_components=cfg.n_states,
            covariance_type="full",
        )
        model.means_ = np.array(data["means"])
        model.covars_ = np.array(data["covars"])
        model.transmat_ = np.array(data["transmat"])
        model.startprob_ = np.array(data["startprob"])

        detector._model = model
        detector._state_order = data["state_order"]
        detector._fitted = True
        return detector
