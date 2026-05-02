"""Conformal prediction with finite-sample coverage guarantees.

Provides four predictors:
1. **SplitConformalPredictor** — standard split conformal with fixed alpha.
2. **AdaptiveConformalPredictor** — online alpha adjustment via ACI
   (Gibbs & Candès 2021) for non-exchangeable data streams.
3. **RegimeConformalPredictor** — regime-routed ensemble (bear/neutral/bull).
4. **LoBoostConformalPredictor** — leaf-conditioned conformal using XGBoost
   tree structure for locally-valid prediction intervals.

All coexist with Venn-ABERS — the strategy can use the narrower of the
intervals, or combine them (e.g., intersect for tighter sizing).

Nonconformity scores: |p - y| for binary classification.
Quantile: ceil((n+1)(1-alpha)) / n (finite-sample valid).

Pure numpy.  No external dependencies beyond stdlib + xgboost (optional).

Usage:
    scp = SplitConformalPredictor(alpha=0.1)
    scp.fit(cal_scores, cal_labels)
    interval = scp.predict_interval(0.73)
    # interval.lower, interval.upper — 90% coverage guarantee

    acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
    acp.fit(cal_scores, cal_labels)
    for score, label in stream:
        interval = acp.predict_interval(score)
        acp.update(score, label)  # online alpha adjustment

    lcp = LoBoostConformalPredictor(alpha=0.1, resolution=5, min_samples=30)
    lcp.fit(booster, X_cal, y_cal)
    interval = lcp.predict_interval(booster, x_new)
    # interval uses leaf-group-specific quantile (tighter where model is confident)
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConformalInterval:
    """Prediction interval from conformal prediction.

    Attributes:
        lower: Lower bound of the interval.
        upper: Upper bound of the interval.
        alpha: Miscoverage level used to compute this interval.
        quantile: The nonconformity score quantile threshold.
    """

    lower: float
    upper: float
    alpha: float
    quantile: float

    @property
    def width(self) -> float:
        return self.upper - self.lower

    @property
    def midpoint(self) -> float:
        return (self.lower + self.upper) / 2.0


class SplitConformalPredictor:
    """Split conformal predictor with finite-sample coverage guarantees.

    Given a calibration set of (score, label) pairs, computes the
    nonconformity quantile and produces prediction intervals for new scores.

    The coverage guarantee holds for any exchangeable data distribution:
        P(y ∈ C(x)) >= 1 - alpha
    """

    def __init__(self, alpha: float = 0.1) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        self._alpha = alpha
        self._residuals: np.ndarray | None = None
        self._quantile: float = 0.0
        self._fitted = False

    @property
    def alpha(self) -> float:
        return self._alpha

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def quantile(self) -> float:
        """The nonconformity score quantile threshold."""
        return self._quantile

    def fit(self, scores: list[float], labels: list[int]) -> None:
        """Fit on a calibration set of (score, label) pairs.

        Args:
            scores: Model output probabilities.
            labels: Binary labels (0 or 1).

        Raises:
            ValueError: If inputs are invalid.
        """
        if len(scores) != len(labels):
            raise ValueError("scores and labels must have the same length")
        if len(scores) == 0:
            raise ValueError("calibration set must not be empty")

        scores_arr = np.array(scores, dtype=np.float64)
        labels_arr = np.array(labels, dtype=np.float64)

        # Nonconformity scores: |p - y|
        self._residuals = np.abs(scores_arr - labels_arr)

        # Finite-sample quantile: ceil((n+1)(1-alpha)) / n
        n = len(self._residuals)
        quantile_level = math.ceil((n + 1) * (1 - self._alpha)) / n
        quantile_level = min(quantile_level, 1.0)

        self._quantile = float(np.quantile(self._residuals, quantile_level))
        self._fitted = True

        logger.info(
            "SplitConformal fitted: n=%d, alpha=%.3f, quantile=%.4f",
            n,
            self._alpha,
            self._quantile,
        )

    def predict_interval(self, score: float) -> ConformalInterval:
        """Produce a prediction interval for a new score.

        Args:
            score: Model output probability.

        Returns:
            ConformalInterval with [score - q, score + q] clipped to [0, 1].
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")

        lower = max(0.0, score - self._quantile)
        upper = min(1.0, score + self._quantile)

        return ConformalInterval(
            lower=lower,
            upper=upper,
            alpha=self._alpha,
            quantile=self._quantile,
        )

    def predict_set(self, score: float) -> set[int]:
        """Produce a prediction set for a new score.

        Returns {0}, {1}, or {0, 1} based on whether each label falls
        within the conformal region.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_set()")

        result: set[int] = set()
        # Check if label=0 is conforming: |score - 0| <= quantile
        if abs(score) <= self._quantile:
            result.add(0)
        # Check if label=1 is conforming: |score - 1| <= quantile
        if abs(score - 1.0) <= self._quantile:
            result.add(1)

        # If empty (shouldn't happen with proper calibration), return both.
        # This fallback fires when the score is too far from both 0 and 1,
        # indicating severe miscalibration or an adversarial input.
        if not result:
            logger.warning(
                "Conformal predict_set: empty set (score=%.4f, quantile=%.4f) — "
                "falling back to {0, 1}",
                score,
                self._quantile,
            )
            result = {0, 1}

        return result

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._residuals is not None
        data = {
            "type": "split_conformal",
            "alpha": self._alpha,
            "residuals": self._residuals.tolist(),
            "quantile": self._quantile,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> SplitConformalPredictor:
        data = json.loads(path.read_text())
        pred = cls(alpha=data["alpha"])
        pred._residuals = np.array(data["residuals"])
        pred._quantile = data["quantile"]
        pred._fitted = True
        return pred


class AdaptiveConformalPredictor:
    """Adaptive Conformal Inference (ACI) for non-exchangeable streams.

    Adjusts alpha online so empirical coverage tracks the target rate
    even under distribution shift:

        alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target)

    where err_t = 1 if y_t ∉ C_t(x_t), else 0.

    Implements the SettlementSubscriber protocol for integration with
    Sibyl's SettlementBus.
    """

    def __init__(
        self,
        alpha_target: float = 0.1,
        gamma: float = 0.01,
        alpha_min: float = 0.01,
        alpha_max: float = 0.50,
    ) -> None:
        if not 0.0 < alpha_target < 1.0:
            raise ValueError("alpha_target must be in (0, 1)")
        if gamma <= 0:
            raise ValueError("gamma must be > 0")
        if not 0.0 < alpha_min < alpha_max < 1.0:
            raise ValueError("need 0 < alpha_min < alpha_max < 1")

        self._alpha_target = alpha_target
        self._gamma = gamma
        self._alpha_min = alpha_min
        self._alpha_max = alpha_max

        # Current adaptive alpha (starts at target)
        self._alpha: float = alpha_target

        # Calibration state (from fit)
        self._residuals: np.ndarray | None = None
        self._fitted = False

        # Online tracking
        self._n_updates: int = 0
        self._n_errors: int = 0

    @property
    def alpha(self) -> float:
        """Current adaptive alpha level."""
        return self._alpha

    @property
    def alpha_target(self) -> float:
        return self._alpha_target

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def empirical_coverage(self) -> float:
        """Empirical coverage rate from online updates."""
        if self._n_updates == 0:
            return 1.0 - self._alpha_target
        return 1.0 - (self._n_errors / self._n_updates)

    def fit(self, scores: list[float], labels: list[int]) -> None:
        """Fit on a calibration set (same as SplitConformal).

        Args:
            scores: Model output probabilities.
            labels: Binary labels (0 or 1).
        """
        if len(scores) != len(labels):
            raise ValueError("scores and labels must have the same length")
        if len(scores) == 0:
            raise ValueError("calibration set must not be empty")

        scores_arr = np.array(scores, dtype=np.float64)
        labels_arr = np.array(labels, dtype=np.float64)

        self._residuals = np.abs(scores_arr - labels_arr)
        self._fitted = True
        self._alpha = self._alpha_target

        logger.info(
            "AdaptiveConformal fitted: n=%d, alpha_target=%.3f, gamma=%.4f",
            len(scores),
            self._alpha_target,
            self._gamma,
        )

    def predict_interval(self, score: float) -> ConformalInterval:
        """Produce a prediction interval using current adaptive alpha.

        Args:
            score: Model output probability.

        Returns:
            ConformalInterval with adaptive coverage.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")
        assert self._residuals is not None

        # Compute quantile at current alpha
        n = len(self._residuals)
        quantile_level = math.ceil((n + 1) * (1 - self._alpha)) / n
        quantile_level = min(quantile_level, 1.0)
        q = float(np.quantile(self._residuals, quantile_level))

        lower = max(0.0, score - q)
        upper = min(1.0, score + q)

        return ConformalInterval(
            lower=lower,
            upper=upper,
            alpha=self._alpha,
            quantile=q,
        )

    def update(self, score: float, label: int) -> None:
        """Update alpha based on whether the prediction interval covered y.

        Call this AFTER observing the true label for a prediction.

        Args:
            score: The predicted probability.
            label: The true binary label (0 or 1).
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before update()")

        # Check if the interval would have covered the true label
        interval = self.predict_interval(score)
        err = 1 if (label < interval.lower or label > interval.upper) else 0

        # ACI update: alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target)
        self._alpha += self._gamma * (err - self._alpha_target)
        self._alpha = max(self._alpha_min, min(self._alpha_max, self._alpha))

        self._n_updates += 1
        self._n_errors += err

        # Also update residuals with new observation (sliding calibration).
        # Uses deque-style append+trim to avoid np.append fragmentation.
        assert self._residuals is not None
        new_residual = abs(score - label)
        _MAX_RESIDUALS = 10_000
        if len(self._residuals) >= _MAX_RESIDUALS:
            # Drop oldest, append newest — single allocation
            self._residuals = np.concatenate([self._residuals[1:], [new_residual]])
        else:
            self._residuals = np.concatenate([self._residuals, [new_residual]])

    def on_settlement(self, event: Any) -> None:
        """SettlementBus subscriber protocol.

        Extracts predicted probability and outcome from settlement event
        and calls update().
        """
        predicted_prob = getattr(event, "predicted_prob", None)
        outcome = getattr(event, "outcome", None)

        if predicted_prob is None or outcome is None:
            return

        # Clip probability to valid [0, 1] range before passing to update
        prob = max(0.0, min(1.0, float(predicted_prob)))
        self.update(prob, int(outcome))

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._residuals is not None
        data = {
            "type": "adaptive_conformal",
            "alpha_target": self._alpha_target,
            "gamma": self._gamma,
            "alpha_min": self._alpha_min,
            "alpha_max": self._alpha_max,
            "alpha_current": self._alpha,
            "residuals": self._residuals.tolist(),
            "n_updates": self._n_updates,
            "n_errors": self._n_errors,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> AdaptiveConformalPredictor:
        data = json.loads(path.read_text())
        pred = cls(
            alpha_target=data["alpha_target"],
            gamma=data["gamma"],
            alpha_min=data["alpha_min"],
            alpha_max=data["alpha_max"],
        )
        pred._residuals = np.array(data["residuals"])
        pred._alpha = data["alpha_current"]
        pred._n_updates = data.get("n_updates", 0)
        pred._n_errors = data.get("n_errors", 0)
        pred._fitted = True
        return pred


# -- Regime-Routed Conformal ------------------------------------------------


@dataclass
class RegimeConformalConfig:
    """Config for regime-aware conformal prediction.

    Bear regime (0): wider intervals (alpha=0.15) — high uncertainty.
    Neutral regime (1): standard intervals (alpha=0.10).
    Bull regime (2): tighter intervals (alpha=0.05) — low uncertainty.
    """

    regime_alphas: dict[int, float] = field(default_factory=lambda: {0: 0.15, 1: 0.10, 2: 0.05})
    regime_gammas: dict[int, float] = field(default_factory=lambda: {0: 0.015, 1: 0.01, 2: 0.005})
    global_alpha: float = 0.10
    min_samples_per_regime: int = 20


class RegimeConformalPredictor:
    """Regime-routed conformal prediction ensemble.

    Wraps 3 per-regime AdaptiveConformalPredictors with regime-tuned
    alpha/gamma plus a global SplitConformalPredictor fallback.

    Bull regime (2): tighter intervals (alpha=0.05) — low uncertainty in trends.
    Neutral regime (1): standard intervals (alpha=0.10).
    Bear regime (0): wider intervals (alpha=0.15) — high uncertainty in volatility.
    """

    def __init__(self, config: RegimeConformalConfig | None = None) -> None:
        self._config = config or RegimeConformalConfig()
        self._regime_predictors: dict[int, AdaptiveConformalPredictor] = {}
        self._global_predictor: SplitConformalPredictor | None = None
        self._fitted = False

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def regime_predictors(self) -> dict[int, AdaptiveConformalPredictor]:
        return self._regime_predictors

    def fit(
        self,
        scores: list[float],
        labels: list[int],
        regime_labels: np.ndarray,
    ) -> None:
        """Fit per-regime + global predictors.

        Args:
            scores: Model output probabilities.
            labels: Binary labels (0 or 1).
            regime_labels: HMM regime per sample (0=bear, 1=neutral, 2=bull).
        """
        scores_arr = np.array(scores)
        labels_arr = np.array(labels)
        regime_arr = np.array(regime_labels, dtype=float)
        # Learning C4: Validate alignment
        if len(scores_arr) != len(regime_arr):
            raise ValueError(
                f"regime_labels length ({len(regime_arr)}) != scores length ({len(scores_arr)})"
            )
        cfg = self._config

        # Global fallback (all samples)
        self._global_predictor = SplitConformalPredictor(alpha=cfg.global_alpha)
        self._global_predictor.fit(scores, labels)

        # Per-regime predictors
        self._regime_predictors = {}
        for regime_id in [0, 1, 2]:
            mask = regime_arr == regime_id
            n_regime = int(mask.sum())
            if n_regime < cfg.min_samples_per_regime:
                logger.info(
                    "Regime %d conformal: %d < %d min, skipping",
                    regime_id,
                    n_regime,
                    cfg.min_samples_per_regime,
                )
                continue
            alpha = cfg.regime_alphas.get(regime_id, cfg.global_alpha)
            gamma = cfg.regime_gammas.get(regime_id, 0.01)
            pred = AdaptiveConformalPredictor(
                alpha_target=alpha,
                gamma=gamma,
            )
            pred.fit(
                scores_arr[mask].tolist(),
                labels_arr[mask].tolist(),
            )
            self._regime_predictors[regime_id] = pred

        self._fitted = True

    def predict_interval(
        self,
        score: float,
        regime: int | None = None,
    ) -> ConformalInterval:
        """Predict interval, routing to regime-specific or global predictor."""
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")
        if regime is not None and regime in self._regime_predictors:
            return self._regime_predictors[regime].predict_interval(score)
        assert self._global_predictor is not None
        return self._global_predictor.predict_interval(score)

    def update(
        self,
        score: float,
        label: int,
        regime: int | None = None,
    ) -> None:
        """Online alpha update for the appropriate regime predictor."""
        if regime is not None and regime in self._regime_predictors:
            self._regime_predictors[regime].update(score, label)

    # -- Persistence ----------------------------------------------------------

    def save(self, path: Path) -> None:
        """Save all predictors to a single JSON file."""
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._global_predictor is not None
        assert self._global_predictor._residuals is not None

        data: dict[str, Any] = {
            "type": "regime_conformal",
            "config": {
                "regime_alphas": {str(k): v for k, v in self._config.regime_alphas.items()},
                "regime_gammas": {str(k): v for k, v in self._config.regime_gammas.items()},
                "global_alpha": self._config.global_alpha,
                "min_samples_per_regime": self._config.min_samples_per_regime,
            },
            "global": {
                "alpha": self._global_predictor._alpha,
                "residuals": self._global_predictor._residuals.tolist(),
                "quantile": self._global_predictor._quantile,
            },
            "regimes": {},
        }

        for regime_id, pred in self._regime_predictors.items():
            assert pred._residuals is not None
            data["regimes"][str(regime_id)] = {
                "alpha_target": pred._alpha_target,
                "gamma": pred._gamma,
                "alpha_min": pred._alpha_min,
                "alpha_max": pred._alpha_max,
                "alpha_current": pred._alpha,
                "residuals": pred._residuals.tolist(),
                "n_updates": pred._n_updates,
                "n_errors": pred._n_errors,
            }

        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> RegimeConformalPredictor:
        """Load from JSON file."""
        data = json.loads(path.read_text())

        cfg_data = data.get("config", {})
        config = RegimeConformalConfig(
            regime_alphas={int(k): v for k, v in cfg_data.get("regime_alphas", {}).items()},
            regime_gammas={int(k): v for k, v in cfg_data.get("regime_gammas", {}).items()},
            global_alpha=cfg_data.get("global_alpha", 0.10),
            min_samples_per_regime=cfg_data.get("min_samples_per_regime", 20),
        )

        pred = cls(config=config)

        # Restore global predictor
        g = data["global"]
        pred._global_predictor = SplitConformalPredictor(alpha=g["alpha"])
        pred._global_predictor._residuals = np.array(g["residuals"])
        pred._global_predictor._quantile = g["quantile"]
        pred._global_predictor._fitted = True

        # Restore per-regime predictors
        pred._regime_predictors = {}
        for regime_str, r_data in data.get("regimes", {}).items():
            regime_id = int(regime_str)
            r_pred = AdaptiveConformalPredictor(
                alpha_target=r_data["alpha_target"],
                gamma=r_data["gamma"],
                alpha_min=r_data["alpha_min"],
                alpha_max=r_data["alpha_max"],
            )
            r_pred._residuals = np.array(r_data["residuals"])
            r_pred._alpha = r_data["alpha_current"]
            r_pred._n_updates = r_data.get("n_updates", 0)
            r_pred._n_errors = r_data.get("n_errors", 0)
            r_pred._fitted = True
            pred._regime_predictors[regime_id] = r_pred

        pred._fitted = True
        return pred


# -- LoBoost Leaf-Conditioned Conformal -----------------------------------------


class LoBoostConformalPredictor:
    """Leaf-conditioned conformal prediction using XGBoost tree structure.

    Groups calibration samples by their leaf assignments across the first
    ``resolution`` trees, then computes per-group nonconformity quantiles.
    At prediction time, the new point's leaf assignment determines which
    local quantile to use, producing **locally-valid** intervals that are
    tighter where the model is confident and wider where it's uncertain.

    Fallback hierarchy: leaf-group → global quantile (when group has fewer
    than ``min_samples`` calibration points).

    Parameters
    ----------
    alpha:
        Miscoverage level (e.g. 0.1 for 90% coverage).
    resolution:
        Number of leading trees to use for leaf grouping.
        More trees = finer groups = tighter intervals but fewer samples/group.
    min_samples:
        Minimum calibration samples in a leaf group. Below this, fall back
        to global quantile.
    """

    def __init__(
        self,
        alpha: float = 0.1,
        resolution: int = 5,
        min_samples: int = 30,
    ) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        if resolution < 1:
            raise ValueError("resolution must be >= 1")
        if min_samples < 1:
            raise ValueError("min_samples must be >= 1")

        self._alpha = alpha
        self._resolution = resolution
        self._min_samples = min_samples

        # Per-group quantiles: leaf_key -> quantile
        self._group_quantiles: dict[str, float] = {}
        # Global fallback quantile
        self._global_quantile: float = 0.0
        self._fitted = False

    @property
    def alpha(self) -> float:
        return self._alpha

    @property
    def resolution(self) -> int:
        return self._resolution

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def n_groups(self) -> int:
        """Number of leaf groups with enough samples."""
        return len(self._group_quantiles)

    @property
    def global_quantile(self) -> float:
        return self._global_quantile

    @staticmethod
    def _leaf_key(leaf_indices: np.ndarray, resolution: int) -> str:
        """Convert leaf index array to a hashable group key.

        Uses the first ``resolution`` tree leaf indices as the key.
        """
        prefix = leaf_indices[:resolution]
        return ",".join(str(int(x)) for x in prefix)

    def fit(self, booster: Any, X_cal: Any, y_cal: Any) -> None:
        """Fit on calibration data using XGBoost leaf assignments.

        Parameters
        ----------
        booster:
            XGBoost Booster or model with ``predict(data, pred_leaf=True)``.
            Can also be an xgboost.XGBClassifier/XGBRegressor (uses
            ``.get_booster()`` internally).
        X_cal:
            Calibration features (array-like or DMatrix).
        y_cal:
            Calibration labels (binary 0/1).
        """
        try:
            import xgboost as xgb
        except ImportError:
            raise ImportError("LoBoostConformalPredictor requires xgboost")

        # Extract raw booster if wrapped in sklearn API
        raw_booster = booster
        if hasattr(booster, "get_booster"):
            raw_booster = booster.get_booster()

        # Get leaf indices: (n_samples, n_trees)
        if isinstance(X_cal, xgb.DMatrix):
            dmat = X_cal
        else:
            dmat = xgb.DMatrix(np.asarray(X_cal))

        leaf_indices = raw_booster.predict(dmat, pred_leaf=True)
        if leaf_indices.ndim == 1:
            # Single tree — expand to 2D
            leaf_indices = leaf_indices.reshape(-1, 1)

        n_trees = leaf_indices.shape[1]
        effective_resolution = min(self._resolution, n_trees)

        # Get prediction probabilities for nonconformity scores
        preds = raw_booster.predict(dmat)
        y_arr = np.asarray(y_cal, dtype=np.float64)

        # Nonconformity scores: |p - y|
        residuals = np.abs(preds - y_arr)

        # Group by leaf prefix
        groups: dict[str, list[float]] = {}
        for i in range(len(y_arr)):
            key = self._leaf_key(leaf_indices[i], effective_resolution)
            if key not in groups:
                groups[key] = []
            groups[key].append(float(residuals[i]))

        # Compute per-group quantiles
        self._group_quantiles = {}
        for key, group_residuals in groups.items():
            if len(group_residuals) >= self._min_samples:
                arr = np.array(group_residuals)
                n = len(arr)
                q_level = math.ceil((n + 1) * (1 - self._alpha)) / n
                q_level = min(q_level, 1.0)
                self._group_quantiles[key] = float(np.quantile(arr, q_level))

        # Global quantile (all samples)
        n_total = len(residuals)
        g_level = math.ceil((n_total + 1) * (1 - self._alpha)) / n_total
        g_level = min(g_level, 1.0)
        self._global_quantile = float(np.quantile(residuals, g_level))

        self._fitted = True
        logger.info(
            "LoBoost fitted: n=%d, resolution=%d (eff=%d), groups=%d/%d, global_q=%.4f, alpha=%.3f",
            n_total,
            self._resolution,
            effective_resolution,
            len(self._group_quantiles),
            len(groups),
            self._global_quantile,
            self._alpha,
        )

    def predict_interval(self, booster: Any, x: Any) -> ConformalInterval:
        """Produce a leaf-conditioned prediction interval.

        Parameters
        ----------
        booster:
            Same booster used in fit().
        x:
            Single sample features (1D array or 2D with shape (1, n_features)).

        Returns
        -------
        ConformalInterval with leaf-group-specific or global quantile.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")

        try:
            import xgboost as xgb
        except ImportError:
            raise ImportError("LoBoostConformalPredictor requires xgboost")

        raw_booster = booster
        if hasattr(booster, "get_booster"):
            raw_booster = booster.get_booster()

        x_arr = np.asarray(x)
        if x_arr.ndim == 1:
            x_arr = x_arr.reshape(1, -1)

        dmat = xgb.DMatrix(x_arr)
        leaf_indices = raw_booster.predict(dmat, pred_leaf=True)
        if leaf_indices.ndim == 1:
            leaf_indices = leaf_indices.reshape(1, -1)

        n_trees = leaf_indices.shape[1]
        effective_resolution = min(self._resolution, n_trees)
        key = self._leaf_key(leaf_indices[0], effective_resolution)

        # Look up leaf-group quantile, fall back to global
        q = self._group_quantiles.get(key, self._global_quantile)

        # Get point prediction
        score = float(raw_booster.predict(dmat)[0])

        lower = max(0.0, score - q)
        upper = min(1.0, score + q)

        return ConformalInterval(
            lower=lower,
            upper=upper,
            alpha=self._alpha,
            quantile=q,
        )

    # -- Persistence ----------------------------------------------------------

    def save(self, path: Path) -> None:
        """Save leaf-group quantile lookup table to JSON."""
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        data = {
            "type": "loboost_conformal",
            "alpha": self._alpha,
            "resolution": self._resolution,
            "min_samples": self._min_samples,
            "global_quantile": self._global_quantile,
            "group_quantiles": self._group_quantiles,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> LoBoostConformalPredictor:
        """Load from JSON file."""
        data = json.loads(path.read_text())
        pred = cls(
            alpha=data["alpha"],
            resolution=data.get("resolution", 5),
            min_samples=data.get("min_samples", 30),
        )
        pred._global_quantile = data["global_quantile"]
        pred._group_quantiles = data.get("group_quantiles", {})
        pred._fitted = True
        return pred


# ---------------------------------------------------------------------------
# Cross-domain loader (May 2 audit P2F)
# ---------------------------------------------------------------------------


def load_conformal_for_model_dir(model_dir: Path | str) -> Any | None:
    """Load whichever conformal predictor variant the model_dir ships.

    Tries in priority order:
        <model_dir>/regime_conformal.json    -> RegimeConformalPredictor
        <model_dir>/adaptive_conformal.json  -> AdaptiveConformalPredictor
        <model_dir>/conformal.json           -> SplitConformalPredictor

    Returns the loaded predictor or ``None`` if no artifact is present.
    Errors loading a present artifact are logged and the function still
    returns ``None`` so callers can fall back to point predictions
    without crashing.

    Per-domain ``model.py`` callers wire this into ``load()`` once and
    don't have to know which conformal variant was used at training
    time. The matching ``predict_interval(point_prob)`` API is
    consistent across all three classes.
    """
    model_dir = Path(model_dir)
    candidates = (
        ("regime_conformal.json", RegimeConformalPredictor),
        ("adaptive_conformal.json", AdaptiveConformalPredictor),
        ("conformal.json", SplitConformalPredictor),
    )
    for filename, cls in candidates:
        path = model_dir / filename
        if not path.exists():
            continue
        try:
            return cls.load(path)
        except Exception:  # noqa: BLE001 — fall back to None on any load failure
            logger.warning(
                "Conformal load failed for %s (class %s); skipping",
                path,
                cls.__name__,
                exc_info=True,
            )
            return None
    return None
