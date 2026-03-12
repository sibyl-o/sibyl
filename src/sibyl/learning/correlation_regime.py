"""Cross-asset correlation regime detection via Gaussian HMM.

3-state HMM trained on mean absolute pairwise correlation:
  - State 0 (low-corr): assets are loosely coupled
  - State 1 (normal): typical correlation structure
  - State 2 (high-corr): contagion / risk-off herding

The model is fit once on a historical series of mean |rho| values and then
used for online inference via a sliding window of recent observations.

State labels are sorted by ascending mean correlation so they remain
consistent across refits.

Dependency: hmmlearn (optional -- deferred import, graceful fallback)
"""

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional dependency
# ---------------------------------------------------------------------------
try:
    from hmmlearn.hmm import GaussianHMM as _GaussianHMM  # noqa: N811

    _HAS_HMMLEARN = True
except ImportError:
    _GaussianHMM = None  # type: ignore[assignment,misc]
    _HAS_HMMLEARN = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
REGIME_LOW_CORR = 0
REGIME_NORMAL_CORR = 1
REGIME_HIGH_CORR = 2


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CorrelationRegimeConfig:
    """Configuration for :class:`CorrelationRegimeDetector`."""

    n_components: int = 3
    window: int = 30
    min_observations: int = 10
    n_iter: int = 100
    random_state: int = 42


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------
def compute_mean_abs_correlation(
    returns_matrix: np.ndarray,
    window: int = 20,
) -> float:
    """Compute mean |rho| across unique asset pairs.

    Args:
        returns_matrix: (T, N) array of returns for N assets over T periods.
        window: Number of most-recent rows to use for the correlation estimate.

    Returns:
        Mean absolute pairwise correlation (scalar). Returns 0.0 when there
        is insufficient data (T < 3 or N < 2).
    """
    if returns_matrix.ndim != 2:
        return 0.0

    t, n = returns_matrix.shape
    if t < 3 or n < 2:
        return 0.0

    # Use last `window` rows
    recent = returns_matrix[-window:]

    # np.corrcoef expects (N, T) — each row is a variable
    corr = np.corrcoef(recent, rowvar=False)  # (N, N)

    # Extract upper triangle (excluding diagonal)
    triu_idx = np.triu_indices(n, k=1)
    pairwise = corr[triu_idx]

    # Filter NaN (can occur if an asset has zero variance in the window)
    pairwise = pairwise[~np.isnan(pairwise)]
    if len(pairwise) == 0:
        return 0.0

    return float(np.mean(np.abs(pairwise)))


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------
class CorrelationRegimeDetector:
    """3-state Gaussian HMM for cross-asset correlation regime detection.

    Uses a single 1-D observation feature: the mean absolute pairwise
    correlation across assets.  States are sorted by ascending mean
    correlation:

    - 0 = low correlation (diversified)
    - 1 = normal correlation
    - 2 = high correlation (contagion)
    """

    def __init__(self, config: CorrelationRegimeConfig | None = None) -> None:
        self._config = config or CorrelationRegimeConfig()
        self._history: deque[float] = deque(maxlen=self._config.window)
        self._model: Any = None  # GaussianHMM instance (optional dep)
        self._state_order: list[int] | None = None
        self._fitted = False

    # -- online feed --------------------------------------------------------

    def update(self, mean_abs_correlation: float) -> None:
        """Append a new mean |rho| observation to the history buffer."""
        self._history.append(float(mean_abs_correlation))

    # -- fitting ------------------------------------------------------------

    def fit(self, correlation_series: np.ndarray) -> CorrelationRegimeDetector:
        """Fit HMM on historical series of mean |rho| values.

        Args:
            correlation_series: 1-D array of mean absolute correlation values.

        Returns:
            self for chaining.
        """
        if not _HAS_HMMLEARN:
            logger.warning(
                "hmmlearn not installed — CorrelationRegimeDetector.fit() is a no-op. "
                "Install with: pip install hmmlearn"
            )
            return self

        series = np.asarray(correlation_series, dtype=np.float64).ravel()

        if len(series) < self._config.min_observations:
            logger.warning(
                "Insufficient data for HMM fit: %d < %d",
                len(series),
                self._config.min_observations,
            )
            return self

        # Reshape to (n_samples, 1) — single feature
        X = series.reshape(-1, 1)

        self._model = _GaussianHMM(
            n_components=self._config.n_components,
            covariance_type="full",
            n_iter=self._config.n_iter,
            random_state=self._config.random_state,
        )
        self._model.fit(X)

        # Sort states by ascending mean correlation:
        # state 0 = lowest mean corr (low-corr), state 2 = highest (high-corr)
        mean_corrs = self._model.means_[:, 0]
        self._state_order = [int(x) for x in np.argsort(mean_corrs)]  # ascending

        self._fitted = True
        logger.info(
            "CorrelationRegimeDetector fitted: %d states, %d observations, mean_corr_per_state=%s",
            self._config.n_components,
            len(X),
            [f"{self._model.means_[s, 0]:.4f}" for s in self._state_order],
        )
        return self

    # -- prediction ---------------------------------------------------------

    def predict(self) -> int:
        """Predict current correlation regime from recent history.

        Returns:
            Regime label (0=low, 1=normal, 2=high).  Defaults to
            REGIME_NORMAL_CORR when the model is not fitted or data is
            insufficient.
        """
        if not self._fitted or self._model is None or self._state_order is None:
            return REGIME_NORMAL_CORR

        if len(self._history) < self._config.min_observations:
            return REGIME_NORMAL_CORR

        try:
            X = np.array(list(self._history), dtype=np.float64).reshape(-1, 1)
            hidden_states = self._model.predict(X)
            raw_state = int(hidden_states[-1])
            # Map raw HMM state → semantic label via state_order
            semantic = self._state_order.index(raw_state)
            return semantic
        except Exception:
            logger.debug("CorrelationRegimeDetector.predict() failed", exc_info=True)
            return REGIME_NORMAL_CORR

    # -- properties ---------------------------------------------------------

    @property
    def fitted(self) -> bool:
        """Whether the model has been fitted."""
        return self._fitted

    @property
    def config(self) -> CorrelationRegimeConfig:
        return self._config

    @property
    def history(self) -> list[float]:
        """Current history buffer as a plain list."""
        return list(self._history)

    # -- persistence --------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save fitted model to JSON."""
        if not self._fitted or self._model is None:
            raise ValueError("Model not fitted — nothing to save")

        data: dict[str, Any] = {
            "config": {
                "n_components": self._config.n_components,
                "window": self._config.window,
                "min_observations": self._config.min_observations,
                "n_iter": self._config.n_iter,
                "random_state": self._config.random_state,
            },
            "state_order": self._state_order,
            "history": list(self._history),
            "hmm": {
                "means": self._model.means_.tolist(),
                "covars": self._model.covars_.tolist(),
                "transmat": self._model.transmat_.tolist(),
                "startprob": self._model.startprob_.tolist(),
            },
        }

        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> CorrelationRegimeDetector:
        """Restore a previously saved detector from JSON.

        If hmmlearn is not installed, returns an unfitted detector with
        the original config and history preserved.
        """
        data = json.loads(Path(path).read_text())

        cfg = CorrelationRegimeConfig(**data["config"])
        detector = cls(config=cfg)

        # Restore history
        for val in data.get("history", []):
            detector._history.append(float(val))

        if not _HAS_HMMLEARN:
            logger.warning(
                "hmmlearn not installed — loaded config/history but model is unavailable"
            )
            return detector

        # Rebuild HMM model from saved parameters
        model = _GaussianHMM(
            n_components=cfg.n_components,
            covariance_type="full",
        )
        hmm_data = data["hmm"]
        model.means_ = np.array(hmm_data["means"])
        model.covars_ = np.array(hmm_data["covars"])
        model.transmat_ = np.array(hmm_data["transmat"])
        model.startprob_ = np.array(hmm_data["startprob"])

        detector._model = model
        detector._state_order = data["state_order"]
        detector._fitted = True

        return detector


# ---------------------------------------------------------------------------
# VIX × COR quadrant classifier (Item 2.1)
# ---------------------------------------------------------------------------
QUADRANT_CALM = 0  # Low VIX + Low COR
QUADRANT_HERDING = 1  # Low VIX + High COR
QUADRANT_IDIO_STRESS = 2  # High VIX + Low COR
QUADRANT_PANIC = 3  # High VIX + High COR


@dataclass(frozen=True)
class VixCorQuadrantConfig:
    """Thresholds for VIX × COR quadrant classification."""

    vix_threshold: float = 20.0
    cor_threshold: float = 0.5


def classify_vix_cor_quadrant(
    vix: float,
    mean_abs_corr: float,
    config: VixCorQuadrantConfig | None = None,
) -> int:
    """Classify VIX × COR1M regime matrix into quadrant 0-3.

    2×2 matrix:
                    Low COR             High COR
        Low VIX     0 (calm)            1 (herding)
        High VIX    2 (idio stress)     3 (panic)

    Args:
        vix: Current VIX level.
        mean_abs_corr: Mean absolute pairwise correlation.
        config: Optional threshold configuration.

    Returns:
        Quadrant integer 0-3.
    """
    cfg = config or VixCorQuadrantConfig()
    high_vix = vix >= cfg.vix_threshold
    high_cor = mean_abs_corr >= cfg.cor_threshold

    if high_vix and high_cor:
        return QUADRANT_PANIC
    elif high_vix:
        return QUADRANT_IDIO_STRESS
    elif high_cor:
        return QUADRANT_HERDING
    else:
        return QUADRANT_CALM


# ---------------------------------------------------------------------------
# 2D Character Classification: VIX level × Correlation state → Character
# ---------------------------------------------------------------------------
CHARACTER_CALM = "calm"  # Low VIX + Low COR → standard sizing
CHARACTER_TRENDING = "trending"  # Low VIX + High COR → allow mean reversion
CHARACTER_VOLATILE = "volatile"  # High VIX + Low COR → widen stops, reduce size
CHARACTER_CRISIS = "crisis"  # High VIX + High COR → minimum sizing, widen edge


@dataclass(frozen=True)
class CharacterRegimeConfig:
    """Configuration for VIX × Correlation character regime classification.

    VIX levels are defined by percentile thresholds on a rolling window
    of VIX observations.  Correlation states come from the existing
    :class:`CorrelationRegimeDetector` (0=low, 1=normal, 2=high).

    The 4 character states map to trading behaviour:
    - **calm**: low vol, low corr → standard sizing
    - **trending**: low vol, high corr → allow mean reversion, moderate sizing
    - **volatile**: high vol, low corr → widen stops, reduce sizing
    - **crisis**: high vol, high corr → minimum sizing, widen edge thresholds
    """

    # VIX percentile thresholds (rolling window)
    vix_low_percentile: float = 33.0  # Below P33 → low VIX
    vix_high_percentile: float = 67.0  # Above P67 → high VIX
    vix_window: int = 252  # ~1 year of daily VIX for percentile calculation

    # Execution multipliers per character
    calm_edge_mult: float = 1.0
    calm_kelly_scale: float = 1.0
    trending_edge_mult: float = 0.9  # Slightly lower threshold (more opportunity)
    trending_kelly_scale: float = 0.9
    volatile_edge_mult: float = 1.3  # Require more edge
    volatile_kelly_scale: float = 0.6  # Reduce sizing
    crisis_edge_mult: float = 1.5  # Maximum edge requirement
    crisis_kelly_scale: float = 0.3  # Minimum sizing


class CharacterRegimeDetector:
    """2D VIX × Correlation character regime classifier.

    Combines a rolling VIX percentile bucket (low/normal/high) with the
    correlation regime state (low/normal/high) to classify into 4 named
    character states.

    The mapping:
        VIX low + COR low/normal  → calm
        VIX low/normal + COR high → trending
        VIX high + COR low/normal → volatile
        VIX high + COR high       → crisis

    VIX "normal" maps to calm for COR low/normal, and trending for COR high.
    """

    def __init__(self, config: CharacterRegimeConfig | None = None) -> None:
        self._config = config or CharacterRegimeConfig()
        self._vix_history: deque[float] = deque(maxlen=self._config.vix_window)

    @property
    def config(self) -> CharacterRegimeConfig:
        return self._config

    @property
    def vix_history(self) -> list[float]:
        return list(self._vix_history)

    def update_vix(self, vix: float) -> None:
        """Append a VIX observation to the rolling window."""
        self._vix_history.append(float(vix))

    def _vix_bucket(self, vix: float) -> str:
        """Classify VIX into low/normal/high using percentile thresholds."""
        if len(self._vix_history) < 10:
            # Insufficient history for percentiles — use fixed thresholds
            if vix < 15.0:
                return "low"
            elif vix > 25.0:
                return "high"
            return "normal"

        arr = np.array(self._vix_history)
        p_low = float(np.percentile(arr, self._config.vix_low_percentile))
        p_high = float(np.percentile(arr, self._config.vix_high_percentile))

        if vix < p_low:
            return "low"
        elif vix > p_high:
            return "high"
        return "normal"

    def classify(
        self,
        vix: float | None,
        corr_regime: int,
    ) -> str:
        """Classify into a character state.

        Parameters
        ----------
        vix:
            Current VIX level, or None if unavailable. When None, the
            character defaults to calm for low/normal COR and trending
            for high COR.
        corr_regime:
            Correlation regime from CorrelationRegimeDetector
            (0=low, 1=normal, 2=high).

        Returns
        -------
        Character string: "calm", "trending", "volatile", or "crisis".
        """
        high_cor = corr_regime == REGIME_HIGH_CORR

        if vix is None:
            return CHARACTER_TRENDING if high_cor else CHARACTER_CALM

        vix_level = self._vix_bucket(vix)

        if vix_level == "high" and high_cor:
            return CHARACTER_CRISIS
        elif vix_level == "high":
            return CHARACTER_VOLATILE
        elif high_cor:
            return CHARACTER_TRENDING
        else:
            return CHARACTER_CALM

    def get_multipliers(self, character: str) -> tuple[float, float]:
        """Return (edge_multiplier, kelly_scale) for a character state."""
        cfg = self._config
        mapping = {
            CHARACTER_CALM: (cfg.calm_edge_mult, cfg.calm_kelly_scale),
            CHARACTER_TRENDING: (cfg.trending_edge_mult, cfg.trending_kelly_scale),
            CHARACTER_VOLATILE: (cfg.volatile_edge_mult, cfg.volatile_kelly_scale),
            CHARACTER_CRISIS: (cfg.crisis_edge_mult, cfg.crisis_kelly_scale),
        }
        return mapping.get(character, (1.0, 1.0))
