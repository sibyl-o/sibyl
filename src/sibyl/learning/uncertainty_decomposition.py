"""Uncertainty decomposition for ensemble predictions.

Decomposes ensemble predictions into epistemic (model disagreement) and
aleatoric (irreducible noise) uncertainty using the law of total variance,
with a Kelly sizing scaler that penalizes epistemic uncertainty.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UncertaintyEstimate:
    """Per-prediction uncertainty decomposition."""

    aleatoric: float  # Average predictive variance: mean(p_k * (1 - p_k))
    epistemic: float  # Inter-expert variance: mean((p_k - p_bar)^2)
    total: float  # aleatoric + epistemic
    epistemic_ratio: float  # epistemic / total (0-1, what fraction is model uncertainty)
    kelly_scale: float  # Sizing multiplier in [min_scale, 1.0]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class UncertaintyConfig:
    """Configuration for uncertainty decomposition."""

    epistemic_weight: float = 2.0  # How much to penalize epistemic uncertainty
    min_scale: float = 0.3  # Never reduce Kelly by more than 70%

    def __post_init__(self) -> None:
        if self.epistemic_weight < 0:
            raise ValueError(
                f"epistemic_weight must be >= 0, got {self.epistemic_weight}"
            )
        if not 0.0 < self.min_scale <= 1.0:
            raise ValueError(f"min_scale must be in (0, 1], got {self.min_scale}")


# ---------------------------------------------------------------------------
# Decomposer
# ---------------------------------------------------------------------------


class UncertaintyDecomposer:
    """Decompose ensemble predictions into epistemic and aleatoric uncertainty.

    Uses the law of total variance:
        Var[Y|X] = E[Var[Y|X,θ]] + Var[E[Y|X,θ]]
                  = aleatoric       + epistemic

    where θ indexes the ensemble experts. Aleatoric is the average within-expert
    variance (how uncertain each expert is individually), while epistemic is
    the between-expert variance (how much the experts disagree).

    The kelly_scale output adjusts position sizing:
        kelly_scale = max(min_scale, 1.0 - epistemic_weight * epistemic_ratio)

    When experts disagree (high epistemic), sizing shrinks. When experts agree
    but the problem is hard (high aleatoric, low epistemic), sizing is maintained.

    Usage::

        decomposer = UncertaintyDecomposer()
        estimate = decomposer.decompose({"xgb": 0.7, "tft": 0.65, "tabpfn": 0.72})
        adjusted_kelly = base_kelly * estimate.kelly_scale
    """

    def __init__(self, config: UncertaintyConfig | None = None) -> None:
        self._config = config or UncertaintyConfig()

    def decompose(
        self, expert_predictions: dict[str, float]
    ) -> UncertaintyEstimate:
        """Decompose expert predictions into uncertainty components.

        Parameters
        ----------
        expert_predictions : dict[str, float]
            Mapping of expert_name -> P(Y=1) prediction. Must have >= 1 expert.
            Predictions should be in [0, 1].

        Returns
        -------
        UncertaintyEstimate
        """
        preds = np.array(list(expert_predictions.values()), dtype=np.float64)

        if len(preds) == 0:
            raise ValueError("Need at least 1 expert prediction")

        # Clamp to valid probability range
        preds = np.clip(preds, 0.0, 1.0)

        # Aleatoric: average predictive variance (within-expert)
        aleatoric = float(np.mean(preds * (1.0 - preds)))

        # Epistemic: inter-expert variance (between-expert)
        if len(preds) == 1:
            epistemic = 0.0  # Single expert: no disagreement possible
        else:
            p_bar = np.mean(preds)
            epistemic = float(np.mean((preds - p_bar) ** 2))

        total = aleatoric + epistemic

        # Epistemic ratio
        if total == 0.0:
            epistemic_ratio = 0.0  # All experts predict 0 or 1 unanimously
        else:
            epistemic_ratio = epistemic / total

        # Kelly scale: penalize epistemic uncertainty
        kelly_scale = max(
            self._config.min_scale,
            1.0 - self._config.epistemic_weight * epistemic_ratio,
        )

        return UncertaintyEstimate(
            aleatoric=aleatoric,
            epistemic=epistemic,
            total=total,
            epistemic_ratio=epistemic_ratio,
            kelly_scale=kelly_scale,
        )

    def decompose_batch(
        self,
        expert_predictions_batch: list[dict[str, float]],
    ) -> list[UncertaintyEstimate]:
        """Decompose a batch of predictions."""
        return [self.decompose(preds) for preds in expert_predictions_batch]

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Persist config to path as JSON."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "epistemic_weight": self._config.epistemic_weight,
            "min_scale": self._config.min_scale,
        }
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> UncertaintyDecomposer:
        """Load from JSON config."""
        raw = json.loads(Path(path).read_text())
        config = UncertaintyConfig(
            epistemic_weight=raw["epistemic_weight"],
            min_scale=raw["min_scale"],
        )
        return cls(config=config)
