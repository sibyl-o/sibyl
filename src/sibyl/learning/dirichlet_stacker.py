"""Dirichlet stacker — responsibility-weighted expert combination.

Combines predictions from multiple experts (e.g. ML model + Black-Scholes
baseline) using Dirichlet-distributed mixing weights.  Weights update
online via the SettlementSubscriber protocol: after each settlement, each
expert receives credit proportional to how well it predicted the outcome
(its *responsibility*).

Batch fitting from validation data is also supported for backtest use.
"""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from pathlib import Path

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)

_DEFAULT_EXPERTS = ["ml", "bs"]


class DirichletStacker:
    """Responsibility-weighted combination of expert predictions.

    Parameters
    ----------
    expert_names:
        Names of the experts being combined.
    prior_alpha:
        Symmetric Dirichlet prior concentration for each expert.
    eta:
        Learning rate for responsibility updates.
    cache_size:
        Maximum cached predictions (bounded LRU).
    """

    def __init__(
        self,
        expert_names: list[str] | None = None,
        prior_alpha: float = 1.0,
        eta: float = 1.0,
        cache_size: int = 10_000,
    ) -> None:
        self._expert_names = list(expert_names or _DEFAULT_EXPERTS)
        self._alphas: dict[str, float] = {name: prior_alpha for name in self._expert_names}
        self._eta = eta
        self._cache_size = cache_size
        self._cache: OrderedDict[str, dict[str, float]] = OrderedDict()
        self._n_updates: int = 0
        self._fitted = False

    # -- Weights --------------------------------------------------------------

    def weights(self) -> dict[str, float]:
        """Current mixing weights (posterior mean of the Dirichlet)."""
        total = sum(self._alphas.values())
        if total <= 0:
            n = len(self._expert_names)
            return {name: 1.0 / n for name in self._expert_names}
        return {name: self._alphas[name] / total for name in self._expert_names}

    # -- Consensus filter -----------------------------------------------------

    def consensus_filter(
        self,
        expert_probs: dict[str, float],
        min_agreement: float = 0.6,
    ) -> tuple[dict[str, float], float, bool]:
        """Pre-filter expert predictions by directional agreement.

        Requires that a minimum fraction of contributing experts agree on the
        direction (probability > 0.5 vs < 0.5) before combining.

        Parameters
        ----------
        expert_probs:
            ``{expert_name: probability}`` — same format as ``combine()``.
        min_agreement:
            Minimum fraction of experts that must agree on direction.
            0.0 = disabled (no filtering), 1.0 = unanimous required.

        Returns
        -------
        filtered_probs:
            Same as input if agreement met, empty dict if rejected.
        agreement_ratio:
            Fraction of experts agreeing on the majority direction.
        rejected:
            True if agreement was below threshold.
        """
        if min_agreement <= 0.0:
            return expert_probs, 1.0, False

        contributing = {
            name: p for name, p in expert_probs.items() if name in self._expert_names
        }
        if len(contributing) <= 1:
            return expert_probs, 1.0, False

        n_yes = sum(1 for p in contributing.values() if p > 0.5)
        n_no = len(contributing) - n_yes
        majority = max(n_yes, n_no)
        agreement_ratio = majority / len(contributing)

        rejected = agreement_ratio < min_agreement
        if rejected:
            logger.debug(
                "Consensus rejected: %d/%d agree (%.1f%% < %.1f%% threshold)",
                majority,
                len(contributing),
                agreement_ratio * 100,
                min_agreement * 100,
            )
            return {}, agreement_ratio, True

        return expert_probs, agreement_ratio, False

    # -- Combine --------------------------------------------------------------

    def combine(
        self,
        expert_probs: dict[str, float],
        contract_id: str,
    ) -> float:
        """Weighted combination of expert predictions.

        Caches per-expert predictions keyed by *contract_id* so that
        ``on_settlement`` can look them up later for responsibility updates.
        """
        w = self.weights()
        total_weight = 0.0
        combined = 0.0

        cached_entry: dict[str, float] = {}
        for name in self._expert_names:
            if name not in expert_probs:
                continue
            p = expert_probs[name]
            cached_entry[name] = p
            combined += w[name] * p
            total_weight += w[name]

        if total_weight <= 0:
            return 0.5

        combined /= total_weight

        # Cache for settlement lookup (LRU eviction)
        self._cache[contract_id] = cached_entry
        self._cache.move_to_end(contract_id)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

        return max(0.01, min(0.99, combined))

    # -- SettlementSubscriber protocol ----------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        """Update Dirichlet alphas from a settlement outcome.

        Computes each expert's likelihood of the observed outcome (its
        *responsibility*), then adds ``eta * r_k`` to the corresponding
        alpha.
        """
        cached = self._cache.pop(event.contract_id, None)
        if cached is None:
            return  # No cached predictions for this contract

        outcome = 1 if event.outcome else 0

        # Expert likelihoods: f_k = p_k^y * (1-p_k)^(1-y)
        likelihoods: dict[str, float] = {}
        for name, p in cached.items():
            p_clamped = max(1e-10, min(1.0 - 1e-10, p))
            if outcome == 1:
                likelihoods[name] = p_clamped
            else:
                likelihoods[name] = 1.0 - p_clamped

        total_ll = sum(likelihoods.values())
        if total_ll <= 0:
            return

        # Normalize to responsibilities and update alphas
        for name, ll in likelihoods.items():
            responsibility = ll / total_ll
            self._alphas[name] = self._alphas.get(name, 0.0) + self._eta * responsibility

        self._n_updates += 1

    # -- Batch fit ------------------------------------------------------------

    def fit(
        self,
        expert_predictions: dict[str, list[float]],
        labels: list[int],
    ) -> None:
        """Batch fit from validation data.

        Simulates online updates over the entire validation set, equivalent
        to the posterior from observing all outcomes at once.

        Args:
            expert_predictions: ``{expert_name: [p1, p2, ...]}``
            labels: Binary labels (0 or 1), same length as prediction lists.
        """
        if not labels:
            raise ValueError("labels must not be empty")

        for name, preds in expert_predictions.items():
            if len(preds) != len(labels):
                raise ValueError(
                    f"Expert '{name}' has {len(preds)} predictions but {len(labels)} labels"
                )

        n = len(labels)
        for i in range(n):
            outcome = labels[i]
            likelihoods: dict[str, float] = {}
            for name, preds in expert_predictions.items():
                p = max(1e-10, min(1.0 - 1e-10, preds[i]))
                if outcome == 1:
                    likelihoods[name] = p
                else:
                    likelihoods[name] = 1.0 - p

            total_ll = sum(likelihoods.values())
            if total_ll <= 0:
                continue

            for name, ll in likelihoods.items():
                responsibility = ll / total_ll
                self._alphas[name] = self._alphas.get(name, 0.0) + self._eta * responsibility

        self._n_updates += n
        self._fitted = True

    # -- Persistence ----------------------------------------------------------

    def save(self, path: Path) -> None:
        """Save stacker state to JSON (cache is NOT persisted)."""
        data = {
            "expert_names": self._expert_names,
            "alphas": self._alphas,
            "eta": self._eta,
            "cache_size": self._cache_size,
            "n_updates": self._n_updates,
            "fitted": self._fitted,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> DirichletStacker:
        """Load stacker state from JSON."""
        data = json.loads(path.read_text())
        stacker = cls(
            expert_names=data["expert_names"],
            eta=data.get("eta", 1.0),
            cache_size=data.get("cache_size", 10_000),
        )
        stacker._alphas = data["alphas"]
        stacker._n_updates = data.get("n_updates", 0)
        stacker._fitted = data.get("fitted", False)
        return stacker

    # -- Properties -----------------------------------------------------------

    @property
    def n_updates(self) -> int:
        return self._n_updates

    @property
    def fitted(self) -> bool:
        return self._fitted
