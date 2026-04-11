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
import threading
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
        min_responsibility: float = 0.01,
        alpha_decay: float = 1.0,
        max_alpha: float = 100.0,
    ) -> None:
        self._expert_names = list(expert_names or _DEFAULT_EXPERTS)
        self._alphas: dict[str, float] = {name: prior_alpha for name in self._expert_names}
        self._eta = eta
        self._cache_size = cache_size
        # Minimum responsibility floor to prevent alpha collapse.
        # Without this, a single expert can accumulate all concentration
        # mass while others decay to near-zero, making the stacker
        # degenerate to a single-expert predictor.  A small floor (e.g. 0.01)
        # ensures every expert retains a minimum mixing weight.
        self._min_responsibility = min_responsibility
        # Alpha decay: multiplicative factor applied to alphas before each
        # update to prevent unbounded growth.  1.0 = no decay (legacy).
        # Values like 0.995 give a half-life of ~139 updates.
        self._alpha_decay = alpha_decay
        self._max_alpha = max_alpha
        self._cache: OrderedDict[str, dict[str, float]] = OrderedDict()
        self._n_updates: int = 0
        self._fitted = False
        # Thread safety: lock for on_settlement (called from SettlementBus)
        self._lock = threading.Lock()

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

        contributing = {name: p for name, p in expert_probs.items() if name in self._expert_names}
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
        with self._lock:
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

        Thread-safe: guarded by lock (called from SettlementBus which may
        deliver from multiple threads).
        """
        with self._lock:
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

            # Apply alpha decay before update to prevent unbounded growth
            if self._alpha_decay < 1.0:
                for name in self._alphas:
                    self._alphas[name] *= self._alpha_decay

            # Normalize to responsibilities and update alphas.
            # Apply min_responsibility floor to prevent alpha collapse to a single expert.
            responsibilities = [
                max(self._min_responsibility, ll / total_ll) for ll in likelihoods.values()
            ]
            # Renormalize after flooring so responsibilities still sum to 1.0
            total = sum(responsibilities)
            if total > 0:
                responsibilities = [r / total for r in responsibilities]
            for (name, _ll), responsibility in zip(likelihoods.items(), responsibilities):
                new_alpha = self._alphas.get(name, 0.0) + self._eta * responsibility
                # Cap alpha to prevent unbounded growth
                self._alphas[name] = min(new_alpha, self._max_alpha)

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

            responsibilities = [
                max(self._min_responsibility, ll / total_ll) for ll in likelihoods.values()
            ]
            total_r = sum(responsibilities)
            if total_r > 0:
                responsibilities = [r / total_r for r in responsibilities]
            # Apply alpha decay before update (consistent with on_settlement)
            if self._alpha_decay < 1.0:
                for name in self._alphas:
                    self._alphas[name] *= self._alpha_decay

            for (name, _ll), responsibility in zip(likelihoods.items(), responsibilities):
                new_alpha = self._alphas.get(name, 0.0) + self._eta * responsibility
                # Cap alpha to prevent unbounded growth (consistent with on_settlement)
                self._alphas[name] = min(new_alpha, self._max_alpha)

        self._n_updates += n
        self._fitted = True

    # -- Persistence ----------------------------------------------------------

    def save(self, path: Path) -> None:
        """Save stacker state to JSON (cache is NOT persisted).

        Cache eviction is not atomic (concurrent predict + on_settlement
        could race on the OrderedDict), but this is acceptable: the cache
        is a performance optimization, and worst case is a redundant eviction.
        """
        data = {
            "expert_names": self._expert_names,
            "alphas": self._alphas,
            "eta": self._eta,
            "cache_size": self._cache_size,
            "n_updates": self._n_updates,
            "fitted": self._fitted,
            "min_responsibility": self._min_responsibility,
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
        stacker._min_responsibility = data.get("min_responsibility", stacker._min_responsibility)
        return stacker

    # -- Properties -----------------------------------------------------------

    @property
    def n_updates(self) -> int:
        return self._n_updates

    @property
    def fitted(self) -> bool:
        return self._fitted


class ShiftAwareDirichletStacker(DirichletStacker):
    """Reweight experts when calibration drift is detected.

    When ``CalibrationDriftDetector.is_drifting`` fires, boosts the Bayesian
    expert's alpha and dampens ML experts, on the premise that structural
    Bayesian priors degrade more gracefully under distribution shift than
    data-fit models.

    In normal (non-drifting) mode, behaves identically to the base stacker.

    Parameters
    ----------
    bayesian_idx:
        Index (in ``expert_names``) of the Bayesian expert to boost.
        If None, drift reweighting is disabled (identity pass-through).
    drift_boost:
        Multiplicative factor applied to the Bayesian expert's alpha
        during drift.
    drift_dampen:
        Multiplicative factor applied to all other experts' alphas
        during drift.
    """

    def __init__(
        self,
        expert_names: list[str] | None = None,
        prior_alpha: float = 1.0,
        eta: float = 1.0,
        cache_size: int = 10_000,
        bayesian_idx: int | None = None,
        drift_boost: float = 2.0,
        drift_dampen: float = 0.5,
    ) -> None:
        super().__init__(
            expert_names=expert_names,
            prior_alpha=prior_alpha,
            eta=eta,
            cache_size=cache_size,
        )
        self._bayesian_idx = bayesian_idx
        self._drift_boost = drift_boost
        self._drift_dampen = drift_dampen

    def combine(
        self,
        expert_probs: dict[str, float],
        contract_id: str,
        *,
        is_drifting: bool = False,
    ) -> float:
        """Weighted combination with optional drift-aware reweighting.

        When *is_drifting* is True and a bayesian_idx is configured, the
        Bayesian expert's weight is boosted while all other experts are
        dampened before combining.
        """
        if not is_drifting or self._bayesian_idx is None:
            return super().combine(expert_probs, contract_id)

        return self._combine_with_drift(expert_probs, contract_id)

    def _combine_with_drift(
        self,
        expert_probs: dict[str, float],
        contract_id: str,
    ) -> float:
        """Combine using drift-adjusted weights."""
        base_weights = self.weights()
        adjusted: dict[str, float] = {}

        for i, name in enumerate(self._expert_names):
            w = base_weights[name]
            if i == self._bayesian_idx:
                adjusted[name] = w * self._drift_boost
            else:
                adjusted[name] = w * self._drift_dampen

        # Renormalize
        total_adj = sum(adjusted.values())
        if total_adj <= 0:
            return super().combine(expert_probs, contract_id)
        adjusted = {k: v / total_adj for k, v in adjusted.items()}

        # Weighted combination using adjusted weights
        total_weight = 0.0
        combined = 0.0
        cached_entry: dict[str, float] = {}

        for name in self._expert_names:
            if name not in expert_probs:
                continue
            p = expert_probs[name]
            cached_entry[name] = p
            combined += adjusted[name] * p
            total_weight += adjusted[name]

        if total_weight <= 0:
            return 0.5

        combined /= total_weight

        # Cache for settlement lookup (uses parent's OrderedDict cache)
        self._cache[contract_id] = cached_entry
        self._cache.move_to_end(contract_id)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

        return max(0.01, min(0.99, combined))
