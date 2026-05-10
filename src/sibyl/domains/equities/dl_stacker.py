"""Rank-IC-weighted convex combiner for equities DL expert outputs.

The :class:`EquitiesDLStacker` aggregates predictions from the v7 LightGBM
LambdaRank baseline and the 5 DL experts (TFT/PatchTST/Mamba/KAN/ChronosLite)
into a single continuous score that downstream cross-sectional portfolio
construction can rank tickers by.

Why not reuse :class:`sibyl.learning.dirichlet_stacker.DirichletStacker`:

- Dirichlet stacker maintains per-expert α posteriors under a Bernoulli
  likelihood model — appropriate when all experts emit probabilities and
  outcomes are binary.
- Equities experts emit *continuous* predicted forward returns; outcomes
  are continuous realized returns. There's no clean Bernoulli reduction
  that doesn't throw away signal magnitude.
- The natural quality measure here is **rank correlation**: how well does
  each expert's predicted ranking match the realized return ranking? This
  is exactly what v7's tournament gate measures (Spearman rank IC), so
  using the same metric to allocate stacker weight gives a coherent story
  end-to-end.

Algorithm:

- Each expert maintains an exponentially-decayed rolling rank-IC.
- ``weights()`` softmaxes the rank-IC vector (with a temperature factor
  to amplify differentiation), then floors at ``min_weight`` and
  renormalizes — so a perpetually-bad expert keeps a non-zero weight (we
  don't want to nuke its signal entirely; even a constant prediction
  carries information about uncertainty).
- ``combine(expert_scores)`` returns the weighted sum of inputs.
- ``fit(predictions, realized)`` initializes from a validation set
  (one-shot rank-IC, no decay).
- ``update(predictions, realized)`` blends new rank-IC into existing via
  exponential decay. Used by online recalibration loops or weekly
  refit jobs.

Persistence is JSON; mirrors the ``DirichletStacker.save/load`` shape so
the equities loader at ``model.py`` can load this from
``models/equities_v8d/dl_stacker.json``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.domains.equities.dl_experts._shared import rank_ic

logger = logging.getLogger(__name__)


# Softmax temperature on rolling rank-IC. Calibrated so that an expert
# with rank_ic=0.15 (roughly v7-quality) gets ~3x the weight of an expert
# with rank_ic=0.05 (mediocre) when no floor is applied.
_SOFTMAX_TEMPERATURE = 10.0


class EquitiesDLStacker:
    """Rank-IC-weighted convex combiner over (v7 + 5 DL experts).

    The stacker is *expert-name agnostic* — any iterable of names works,
    including just one. Empty names are rejected at construction.

    Thread-safety: not synchronized. The expected use is single-writer
    (training loop or daily update job) + many-reader (inference). For
    multi-writer scenarios, wrap calls in an external lock.
    """

    def __init__(
        self,
        expert_names: list[str],
        *,
        decay: float = 0.95,
        min_weight: float = 0.01,
        window_days: int = 60,
    ) -> None:
        if not expert_names:
            msg = "expert_names must be non-empty"
            raise ValueError(msg)
        if not (0.0 < decay <= 1.0):
            msg = f"decay must be in (0, 1]; got {decay}"
            raise ValueError(msg)
        if not (0.0 <= min_weight <= 1.0 / len(expert_names)):
            msg = (
                f"min_weight must be in [0, 1/n_experts={1.0 / len(expert_names):.4f}]; "
                f"got {min_weight}"
            )
            raise ValueError(msg)

        self.expert_names: list[str] = list(expert_names)
        self.decay = float(decay)
        self.min_weight = float(min_weight)
        self.window_days = int(window_days)

        self._rank_ic: dict[str, float] = {n: 0.0 for n in self.expert_names}
        self._n_updates = 0
        self._fitted = False

    @property
    def n_updates(self) -> int:
        """Number of times :meth:`fit` or :meth:`update` has been called."""
        return self._n_updates

    @property
    def fitted(self) -> bool:
        """Whether the stacker has been initialized with at least one batch."""
        return self._fitted

    def rank_ics(self) -> dict[str, float]:
        """Return the per-expert rolling rank-IC currently held by the stacker."""
        return dict(self._rank_ic)

    def weights(self) -> dict[str, float]:
        """Compute current convex weights via softmax(rank-IC) with a floor.

        Pre-fit, returns equal weights. Post-fit, allocates ``min_weight``
        to each expert first (the floor), then distributes the remaining
        ``1 - n * min_weight`` budget proportional to softmax(rank-IC).
        This guarantees ``weight >= min_weight`` for every expert *and*
        that weights sum to exactly 1 — naive ``max(soft, floor)`` followed
        by renormalization can violate the floor for nearly-zero soft values.
        """
        n = len(self.expert_names)
        if not self._fitted:
            return {name: 1.0 / n for name in self.expert_names}

        floor_total = self.min_weight * n
        if floor_total >= 1.0 - 1e-12:
            # Floor budget exhausts the convex hull — fall back to uniform.
            return {name: 1.0 / n for name in self.expert_names}
        remaining = 1.0 - floor_total

        ic_vec = np.array(
            [self._rank_ic[name] for name in self.expert_names],
            dtype=np.float64,
        )
        # Numerical-stable softmax: subtract max before exp.
        scaled = (ic_vec - ic_vec.max()) * _SOFTMAX_TEMPERATURE
        exp_ic = np.exp(scaled)
        soft = exp_ic / exp_ic.sum()  # sums to 1.0

        # Floor + softmax-weighted remainder.
        final = self.min_weight + remaining * soft
        return {name: float(w) for name, w in zip(self.expert_names, final, strict=True)}

    def combine(self, expert_scores: dict[str, float]) -> float:
        """Weighted sum of expert outputs.

        Args:
            expert_scores: ``{expert_name: score}`` mapping.  Missing
                experts contribute 0 (their weight still counts toward
                normalization, so this dilutes the combined output —
                callers should usually pass scores for all known experts).

        Returns:
            Combined continuous score in v7's units. Not bounded — caller
            decides whether to clamp/rank/etc.
        """
        weights = self.weights()
        out = 0.0
        for name in self.expert_names:
            score = expert_scores.get(name, 0.0)
            if not np.isfinite(score):
                score = 0.0
            out += weights[name] * float(score)
        return float(out)

    def fit(
        self,
        expert_predictions: dict[str, list[float]],
        realized_returns: list[float],
    ) -> None:
        """Initialize per-expert rank-IC from a held-out validation batch.

        One-shot: replaces existing rank-IC entirely (no decay blend).
        Use :meth:`update` for online refresh against new realized data.
        """
        for name in self.expert_names:
            preds = expert_predictions.get(name, [])
            if len(preds) < 2 or len(preds) != len(realized_returns):
                logger.warning(
                    "Cannot fit rank-IC for expert %s: %d preds vs %d realized",
                    name,
                    len(preds),
                    len(realized_returns),
                )
                self._rank_ic[name] = 0.0
                continue
            self._rank_ic[name] = rank_ic(np.asarray(preds), np.asarray(realized_returns))
        self._n_updates = 1
        self._fitted = True

    def update(
        self,
        expert_predictions: dict[str, list[float]],
        realized_returns: list[float],
    ) -> None:
        """Exponentially blend a new batch's rank-IC into the running estimate.

        Call this from a daily/weekly recalibration job after a new
        chunk of validator outcomes is available. Pre-fit, behaves like
        :meth:`fit` (initializes from the first batch).
        """
        if not self._fitted:
            self.fit(expert_predictions, realized_returns)
            return

        for name in self.expert_names:
            preds = expert_predictions.get(name, [])
            if len(preds) < 2 or len(preds) != len(realized_returns):
                continue
            new_ic = rank_ic(np.asarray(preds), np.asarray(realized_returns))
            old_ic = self._rank_ic[name]
            self._rank_ic[name] = self.decay * old_ic + (1.0 - self.decay) * new_ic
        self._n_updates += 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict (for JSON persistence)."""
        return {
            "expert_names": list(self.expert_names),
            "decay": self.decay,
            "min_weight": self.min_weight,
            "window_days": self.window_days,
            "rank_ic": dict(self._rank_ic),
            "n_updates": self._n_updates,
            "fitted": self._fitted,
        }

    def save(self, path: str | Path) -> None:
        """Persist the stacker to a JSON file."""
        Path(path).write_text(json.dumps(self.to_dict(), indent=2))

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> EquitiesDLStacker:
        """Reconstruct a stacker from :meth:`to_dict` output."""
        stacker = cls(
            expert_names=list(payload["expert_names"]),
            decay=float(payload.get("decay", 0.95)),
            min_weight=float(payload.get("min_weight", 0.01)),
            window_days=int(payload.get("window_days", 60)),
        )
        stacker._rank_ic = {n: float(v) for n, v in payload.get("rank_ic", {}).items()}
        # Defensive: ensure every expert has an entry, even if the file
        # was written before that expert was added to the spec.
        for name in stacker.expert_names:
            stacker._rank_ic.setdefault(name, 0.0)
        stacker._n_updates = int(payload.get("n_updates", 0))
        stacker._fitted = bool(payload.get("fitted", False))
        return stacker

    @classmethod
    def load(cls, path: str | Path) -> EquitiesDLStacker:
        """Load a stacker from a JSON file."""
        return cls.from_dict(json.loads(Path(path).read_text()))
