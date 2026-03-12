"""Active learning query strategies for binary classification.

Selects the most informative unlabeled samples for human annotation based
on model uncertainty.  Three pool-based strategies are supported:

- **entropy**: Binary entropy ``-p log p - (1-p) log(1-p)``.
- **margin**: ``1 - |2p - 1|`` — highest near decision boundary.
- **least_confident**: ``1 - max(p, 1-p)`` — simplest uncertainty measure.

Usage:
    from sibyl.learning.active_learning import ActiveLearner, ActiveLearnerConfig

    learner = ActiveLearner(ActiveLearnerConfig(strategy="margin", query_budget=20))
    result = learner.query(model_probabilities)
    # result.indices  — sample indices to label next
    # result.uncertainties — corresponding uncertainty scores
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import numpy as np

logger = logging.getLogger(__name__)

_EPSILON = 1e-10


@dataclass
class ActiveLearnerConfig:
    """Configuration for pool-based active learning."""

    strategy: Literal["entropy", "margin", "least_confident"] = "entropy"
    query_budget: int = 50
    min_uncertainty: float = 0.3

    def __post_init__(self) -> None:
        if self.query_budget < 1:
            raise ValueError(f"query_budget must be >= 1, got {self.query_budget}")
        if self.min_uncertainty < 0.0:
            raise ValueError(f"min_uncertainty must be >= 0, got {self.min_uncertainty}")


@dataclass(frozen=True)
class QueryResult:
    """Result of an active learning query — selected sample indices and scores."""

    indices: list[int]
    uncertainties: list[float]
    strategy_used: str


class ActiveLearner:
    """Pool-based active learning for binary classification.

    Given an array of predicted P(class=1), ranks samples by uncertainty
    and returns the top-K most informative indices for labeling.
    """

    _STRATEGIES = ("entropy", "margin", "least_confident")

    def __init__(self, config: ActiveLearnerConfig | None = None) -> None:
        self.config = config or ActiveLearnerConfig()
        if self.config.strategy not in self._STRATEGIES:
            raise ValueError(
                f"Unknown strategy '{self.config.strategy}', must be one of {self._STRATEGIES}"
            )

    # -- Public API -----------------------------------------------------------

    def query(
        self,
        probabilities: np.ndarray,
        budget: int | None = None,
    ) -> QueryResult:
        """Select the most uncertain samples from a pool of predictions.

        Args:
            probabilities: 1-D array of P(class=1) values in [0, 1].
            budget: Override ``config.query_budget`` for this call.

        Returns:
            QueryResult with selected indices sorted by descending uncertainty.
        """
        probs = np.asarray(probabilities, dtype=float).ravel()
        if probs.size == 0:
            return QueryResult(indices=[], uncertainties=[], strategy_used=self.config.strategy)

        k = budget if budget is not None else self.config.query_budget

        # Compute uncertainty scores via the configured strategy
        uncertainties = self._compute_uncertainty(probs)

        # Filter by minimum uncertainty threshold
        mask = uncertainties >= self.config.min_uncertainty
        eligible_indices = np.where(mask)[0]
        eligible_scores = uncertainties[mask]

        # Sort descending by uncertainty, take top-K
        order = np.argsort(-eligible_scores)
        n_select = min(k, len(order))
        selected_order = order[:n_select]

        indices = eligible_indices[selected_order].tolist()
        scores = eligible_scores[selected_order].tolist()

        logger.debug(
            "ActiveLearner(%s): selected %d/%d samples (budget=%d, eligible=%d)",
            self.config.strategy,
            len(indices),
            probs.size,
            k,
            len(eligible_indices),
        )

        return QueryResult(
            indices=indices,
            uncertainties=scores,
            strategy_used=self.config.strategy,
        )

    # -- Strategy implementations ---------------------------------------------

    def entropy_sampling(self, probs: np.ndarray) -> np.ndarray:
        """Binary entropy: ``-p log(p) - (1-p) log(1-p)``.

        Returns 0 for p=0 and p=1, maximum ln(2) ~ 0.693 at p=0.5.
        """
        p = np.clip(probs, _EPSILON, 1.0 - _EPSILON)
        return -(p * np.log(p) + (1.0 - p) * np.log(1.0 - p))  # type: ignore[no-any-return]

    def margin_sampling(self, probs: np.ndarray) -> np.ndarray:
        """Margin uncertainty: ``1 - |2p - 1|``.

        Returns 1.0 at p=0.5 (maximum uncertainty), 0.0 at p=0 or p=1.
        """
        return 1.0 - np.abs(2.0 * probs - 1.0)

    def least_confident_sampling(self, probs: np.ndarray) -> np.ndarray:
        """Least confident: ``1 - max(p, 1-p)``.

        Returns 0.5 at p=0.5 (maximum uncertainty), 0.0 at p=0 or p=1.
        """
        return 1.0 - np.maximum(probs, 1.0 - probs)  # type: ignore[no-any-return]

    # -- Internal -------------------------------------------------------------

    def _compute_uncertainty(self, probs: np.ndarray) -> np.ndarray:
        """Dispatch to the configured strategy method."""
        if self.config.strategy == "entropy":
            return self.entropy_sampling(probs)
        elif self.config.strategy == "margin":
            return self.margin_sampling(probs)
        elif self.config.strategy == "least_confident":
            return self.least_confident_sampling(probs)
        else:
            raise ValueError(f"Unknown strategy: {self.config.strategy}")
