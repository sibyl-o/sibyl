"""ML-based proactive drawdown prediction.

Trains an XGBClassifier on daily trading metrics to estimate the probability
of a significant drawdown (> target%) over the next H days.  This is NOT a
risk layer in the 6-layer hierarchy -- it operates alongside it, scaling
Kelly fractions via the strategy integration point.

Usage::

    predictor = DrawdownPredictor(DrawdownPredictorConfig(enabled=True))

    # Feed daily snapshots
    predictor.update(DrawdownMetrics(
        win_rate_30d=0.55, realized_vol_30d=0.12, consecutive_losses=2,
        vpin_toxicity=0.0, hmm_regime=1, max_dd_7d=0.03,
        sharpe_7d=1.2, sortino_7d=1.5, daily_pnl_pct=0.005,
    ))

    # Scale Kelly sizing
    scale = predictor.kelly_scale()  # 1.0 = no adjustment, 0.3 = defensive
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class DrawdownPredictorConfig:
    """Configuration for the ML drawdown predictor."""

    enabled: bool = False
    target_drawdown_pct: float = 0.05  # Predict P(DD > 5%)
    forecast_horizon_days: int = 7
    min_training_days: int = 30  # Don't predict until we have 30 days of data
    retrain_interval_days: int = 7  # Retrain weekly
    threshold: float = 0.5  # P > 0.5 -> scale Kelly
    max_kelly_scale: float = 1.0  # Scale when P <= threshold
    min_kelly_scale: float = 0.3  # Floor when P is high

    def __post_init__(self) -> None:
        if self.target_drawdown_pct <= 0:
            raise ValueError(f"target_drawdown_pct must be > 0, got {self.target_drawdown_pct}")
        if self.forecast_horizon_days < 1:
            raise ValueError(
                f"forecast_horizon_days must be >= 1, got {self.forecast_horizon_days}"
            )
        if self.min_training_days < 1:
            raise ValueError(f"min_training_days must be >= 1, got {self.min_training_days}")
        if not (0 < self.threshold <= 1):
            raise ValueError(f"threshold must be in (0, 1], got {self.threshold}")
        if self.min_kelly_scale < 0:
            raise ValueError(f"min_kelly_scale must be >= 0, got {self.min_kelly_scale}")
        if self.max_kelly_scale < self.min_kelly_scale:
            raise ValueError(
                f"max_kelly_scale ({self.max_kelly_scale}) must be "
                f">= min_kelly_scale ({self.min_kelly_scale})"
            )


@dataclass
class DrawdownMetrics:
    """Feature snapshot for drawdown prediction (one per day)."""

    win_rate_30d: float
    realized_vol_30d: float
    consecutive_losses: int
    vpin_toxicity: float  # 0.0 if VPIN not enabled
    hmm_regime: int  # 0=bull, 1=neutral, 2=bear
    max_dd_7d: float  # Max drawdown over trailing 7 days
    sharpe_7d: float
    sortino_7d: float
    daily_pnl_pct: float  # Daily P&L as percentage of equity


# Feature names matching the order in _metrics_to_array
FEATURE_NAMES = [
    "win_rate_30d",
    "realized_vol_30d",
    "consecutive_losses",
    "vpin_toxicity",
    "hmm_regime",
    "max_dd_7d",
    "sharpe_7d",
    "sortino_7d",
    "daily_pnl_pct",
]


class DrawdownPredictor:
    """XGBoost-based drawdown probability estimator.

    Accumulates daily :class:`DrawdownMetrics` snapshots, periodically
    retrains an ``XGBClassifier`` with look-ahead drawdown labels, and
    provides a Kelly scaling factor that reduces position sizing when the
    predicted probability of a significant drawdown is high.
    """

    def __init__(self, config: DrawdownPredictorConfig | None = None) -> None:
        self._config = config or DrawdownPredictorConfig()
        self._history: list[DrawdownMetrics] = []
        self._model: Any = None  # XGBClassifier, lazily imported
        self._last_train_day: int = 0

    @property
    def config(self) -> DrawdownPredictorConfig:
        """Current configuration."""
        return self._config

    @property
    def history_length(self) -> int:
        """Number of accumulated daily snapshots."""
        return len(self._history)

    @property
    def is_trained(self) -> bool:
        """Whether a model has been fitted."""
        return self._model is not None

    def update(self, metrics: DrawdownMetrics) -> None:
        """Append daily feature snapshot. Auto-retrains when interval reached.

        Args:
            metrics: Today's trading metrics snapshot.
        """
        self._history.append(metrics)
        if len(self._history) >= self._config.min_training_days:
            days_since = len(self._history) - self._last_train_day
            if self._model is None or days_since >= self._config.retrain_interval_days:
                self.train()

    def predict(self) -> float:
        """P(drawdown > target in next H days).

        Returns 0.0 if model not trained or insufficient history.
        """
        if self._model is None or len(self._history) < self._config.min_training_days:
            return 0.0
        X = self._metrics_to_array(self._history[-1])
        proba = self._model.predict_proba(X)
        # Single-class model returns (n, 1) shape — treat as 0.0 drawdown risk
        if proba.shape[1] < 2:
            return 0.0
        return float(proba[0, 1])

    def kelly_scale(self) -> float:
        """Scaling factor for Kelly fraction. 1.0 = no adjustment.

        When disabled, always returns 1.0.  Otherwise:
        - P <= threshold: max_kelly_scale (full sizing)
        - P > threshold: linear interpolation down to min_kelly_scale at P=1.0
        """
        if not self._config.enabled:
            return 1.0
        p = self.predict()
        if p <= self._config.threshold:
            return self._config.max_kelly_scale
        # Linear interpolation from max_scale to min_scale as p goes threshold -> 1.0
        denominator = 1.0 - self._config.threshold
        if denominator <= 0:
            return self._config.min_kelly_scale
        t = (p - self._config.threshold) / denominator
        return self._config.max_kelly_scale - t * (
            self._config.max_kelly_scale - self._config.min_kelly_scale
        )

    def train(self) -> None:
        """Fit XGBClassifier on accumulated history with look-ahead labels.

        For each day t in ``range(len(history) - H)``:
        - Build cumulative returns from ``daily_pnl_pct`` over ``[t+1..t+H]``
        - Compute max drawdown from peak over that window
        - ``y[t] = 1`` if ``max_dd >= target_drawdown_pct`` else ``0``
        """
        from xgboost import XGBClassifier

        H = self._config.forecast_horizon_days
        n = len(self._history)

        if n <= H:
            logger.debug(
                "Not enough history for training: %d days, need > %d",
                n,
                H,
            )
            return

        X_list: list[np.ndarray] = []
        y_list: list[int] = []

        for t in range(n - H):
            # Look-ahead window: [t+1 .. t+H]
            window_pnls = [self._history[t + 1 + i].daily_pnl_pct for i in range(H)]
            # Cumulative returns
            cum = np.cumsum(window_pnls)
            # Running max (peak) of cumulative returns
            running_max = np.maximum.accumulate(cum)
            # Drawdown from peak
            drawdowns = running_max - cum
            max_dd = float(np.max(drawdowns))

            label = 1 if max_dd >= self._config.target_drawdown_pct else 0
            X_list.append(self._metrics_to_array(self._history[t]).ravel())
            y_list.append(label)

        X = np.array(X_list)
        y = np.array(y_list)

        # Handle degenerate cases (all same class)
        n_pos = int(np.sum(y))
        n_neg = len(y) - n_pos

        if n_pos == 0 or n_neg == 0:
            # Single-class: still train, but XGBoost needs at least 2 classes
            # Use a dummy classifier that predicts the observed class
            scale_pos_weight = 1.0
        else:
            scale_pos_weight = n_neg / n_pos

        model = XGBClassifier(
            n_estimators=50,
            max_depth=3,
            scale_pos_weight=scale_pos_weight,
            eval_metric="logloss",
            verbosity=0,
        )

        try:
            model.fit(X, y)
            self._model = model
            self._last_train_day = len(self._history)
            logger.info(
                "DrawdownPredictor trained: %d samples, %d positive (%.1f%%), "
                "horizon=%dd, target=%.1f%%",
                len(y),
                n_pos,
                100 * n_pos / len(y) if len(y) > 0 else 0,
                H,
                self._config.target_drawdown_pct * 100,
            )
        except Exception:
            logger.error("DrawdownPredictor training failed", exc_info=True)

    def save(self, path: str) -> None:
        """Save model and config to a directory.

        Creates ``drawdown_predictor_model.json`` (XGBoost)
        and ``drawdown_predictor_config.json`` in the directory.

        Args:
            path: Directory path to save artifacts.
        """
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        # Save config
        config_path = save_dir / "drawdown_predictor_config.json"
        config_path.write_text(json.dumps(asdict(self._config), indent=2))

        # Save model
        if self._model is not None:
            model_path = save_dir / "drawdown_predictor_model.json"
            self._model.save_model(str(model_path))

        # Save history length for reference
        meta_path = save_dir / "drawdown_predictor_meta.json"
        meta_path.write_text(
            json.dumps(
                {
                    "history_length": len(self._history),
                    "last_train_day": self._last_train_day,
                    "is_trained": self._model is not None,
                },
                indent=2,
            )
        )

        logger.info("DrawdownPredictor saved to %s", save_dir)

    def load(self, path: str) -> None:
        """Load model and config from a directory.

        Args:
            path: Directory path containing saved artifacts.

        Raises:
            FileNotFoundError: If path does not exist.
        """
        load_dir = Path(path)
        if not load_dir.is_dir():
            raise FileNotFoundError(f"DrawdownPredictor directory not found: {path}")

        # Load config
        config_path = load_dir / "drawdown_predictor_config.json"
        if config_path.is_file():
            cfg_dict = json.loads(config_path.read_text())
            self._config = DrawdownPredictorConfig(**cfg_dict)

        # Load model
        model_path = load_dir / "drawdown_predictor_model.json"
        if model_path.is_file():
            from xgboost import XGBClassifier

            model = XGBClassifier()
            model.load_model(str(model_path))
            self._model = model

        # Load meta
        meta_path = load_dir / "drawdown_predictor_meta.json"
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text())
            self._last_train_day = meta.get("last_train_day", 0)

        logger.info("DrawdownPredictor loaded from %s", load_dir)

    @staticmethod
    def _metrics_to_array(m: DrawdownMetrics) -> np.ndarray:
        """Convert DrawdownMetrics to 2D array for XGBoost.

        Returns shape ``(1, 9)`` — one sample with 9 features.
        """
        return np.array(
            [
                [
                    m.win_rate_30d,
                    m.realized_vol_30d,
                    m.consecutive_losses,
                    m.vpin_toxicity,
                    m.hmm_regime,
                    m.max_dd_7d,
                    m.sharpe_7d,
                    m.sortino_7d,
                    m.daily_pnl_pct,
                ]
            ]
        )
