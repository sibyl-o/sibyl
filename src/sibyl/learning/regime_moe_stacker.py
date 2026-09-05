"""Regime Mixture-of-Experts CatBoost stacker.

Routes predictions to regime-specific CatBoostMetaStackers trained on
per-regime subsets of calibration data.  Falls back to a global stacker
when the regime is unknown (NaN) or when a regime has too few training
samples.

Per-regime stackers use 7 meta-features (hmm_regime REMOVED — the regime
determines which stacker runs, so including it as a feature is redundant).
The global stacker retains all 8 meta-features.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)

# 7 features for per-regime stackers (hmm_regime removed)
_REGIME_FEATURES = [
    "ml_prob",
    "bs_prob",
    "options_prob",
    "ensemble_std",
    "interval_width",
    "time_to_expiry",
    "vol",
]

# 8 features for global fallback (includes hmm_regime)
_GLOBAL_FEATURES = [
    "ml_prob",
    "bs_prob",
    "options_prob",
    "ensemble_std",
    "interval_width",
    "time_to_expiry",
    "vol",
    "hmm_regime",
]


@dataclass
class RegimeMOEConfig:
    """Configuration for Regime-MOE stacker."""

    min_samples_per_regime: int = 20
    n_estimators: int = 200
    max_depth: int = 4
    lr: float = 0.03
    seed: int = 42
    l2_leaf_reg: float = 3.0
    regime_alphas: dict[int, float] = field(default_factory=lambda: {0: 1.0, 1: 1.0, 2: 1.0})


class RegimeMOEStacker:
    """Regime-routed CatBoost meta-stacker ensemble.

    Trains 3 per-regime CatBoostMetaStackers (7 features each) plus
    1 global fallback (8 features).  At inference, routes by hmm_regime.
    """

    def __init__(self, config: RegimeMOEConfig | None = None) -> None:
        self._config = config or RegimeMOEConfig()
        self._regime_stackers: dict[int, Any] = {}
        self._global_stacker: Any = None
        self._fitted = False

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def regime_stackers(self) -> dict[int, Any]:
        return self._regime_stackers

    @property
    def global_stacker(self) -> Any:
        return self._global_stacker

    @property
    def _regime_features(self) -> list[str]:
        return list(_REGIME_FEATURES)

    @property
    def _global_features(self) -> list[str]:
        return list(_GLOBAL_FEATURES)

    def fit(
        self,
        meta_features_df: Any,
        labels: Any,
        regime_labels: np.ndarray,
    ) -> RegimeMOEStacker:
        """Train per-regime + global stackers.

        Args:
            meta_features_df: DataFrame with 8 _GLOBAL_FEATURES columns.
            labels: Binary labels (0/1).
            regime_labels: HMM regime per sample (0=bear, 1=neutral, 2=bull).
        """
        import pandas as pd

        from sibyl.learning.catboost_stacker import CatBoostMetaStacker

        if not isinstance(meta_features_df, pd.DataFrame):
            meta_features_df = pd.DataFrame(
                meta_features_df,
                columns=_GLOBAL_FEATURES,
            )
        labels_arr = np.array(labels, dtype=int)
        regime_arr = np.array(regime_labels, dtype=float)

        cfg = self._config

        # Train global stacker (all 8 features, all samples)
        self._global_stacker = CatBoostMetaStacker(
            n_estimators=cfg.n_estimators,
            max_depth=cfg.max_depth,
            lr=cfg.lr,
            seed=cfg.seed,
            l2_leaf_reg=cfg.l2_leaf_reg,
        )
        self._global_stacker.fit(meta_features_df[_GLOBAL_FEATURES], labels_arr)

        # Train per-regime stackers (7 features, regime subset)
        self._regime_stackers = {}
        for regime_id in [0, 1, 2]:
            mask = regime_arr == regime_id
            n_regime = int(mask.sum())
            if n_regime < cfg.min_samples_per_regime:
                logger.info(
                    "Regime %d: %d samples < %d min, skipping specialist",
                    regime_id,
                    n_regime,
                    cfg.min_samples_per_regime,
                )
                continue

            regime_df = meta_features_df.loc[mask, _REGIME_FEATURES].reset_index(drop=True)
            regime_labels_subset = labels_arr[mask]

            stacker = CatBoostMetaStacker(
                n_estimators=cfg.n_estimators,
                max_depth=cfg.max_depth,
                lr=cfg.lr,
                seed=cfg.seed,
                l2_leaf_reg=cfg.l2_leaf_reg,
                feature_names=list(_REGIME_FEATURES),
            )
            stacker.fit(regime_df, regime_labels_subset.tolist())
            self._regime_stackers[regime_id] = stacker
            logger.info(
                "Regime %d specialist trained on %d samples",
                regime_id,
                n_regime,
            )

        self._fitted = True
        return self

    def predict(self, meta_features: dict[str, float]) -> float:
        """Predict, routing to regime-specific or global stacker."""
        if not self._fitted:
            raise RuntimeError("must call fit() before predict()")

        hmm_regime = meta_features.get("hmm_regime", float("nan"))

        # Route to regime specialist if available
        if not (isinstance(hmm_regime, float) and math.isnan(hmm_regime)):
            regime_id = int(hmm_regime)
            if regime_id in self._regime_stackers:
                regime_feats = {k: meta_features.get(k, float("nan")) for k in _REGIME_FEATURES}
                return float(self._regime_stackers[regime_id].predict(regime_feats))

        # Fallback to global stacker
        global_feats = {k: meta_features.get(k, float("nan")) for k in _GLOBAL_FEATURES}
        return float(self._global_stacker.predict(global_feats))

    # -- Persistence ----------------------------------------------------------

    def save(self, base_path: Path) -> None:
        """Save all stackers to a directory.

        Creates:
            base_path/regime_moe_config.json
            base_path/global_stacker.cbm + .meta.json
            base_path/regime_{0,1,2}_stacker.cbm + .meta.json (per specialist)
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")

        base_path = Path(base_path)
        base_path.mkdir(parents=True, exist_ok=True)

        # Save config + regime roster
        config_data = {
            "min_samples_per_regime": self._config.min_samples_per_regime,
            "n_estimators": self._config.n_estimators,
            "max_depth": self._config.max_depth,
            "lr": self._config.lr,
            "seed": self._config.seed,
            "l2_leaf_reg": self._config.l2_leaf_reg,
            "regime_ids": sorted(self._regime_stackers.keys()),
        }
        # No torch weights here — the per-specialist CatBoost saves below own
        # their own artifacts (out of scope for this sweep; see module note).
        # Just making THIS json write crash-safe: a truncated write here
        # can't corrupt a specialist's model files, but it can leave the
        # roster unreadable, so it still gets an atomic write.
        atomic_write_text(base_path / "regime_moe_config.json", json.dumps(config_data, indent=2))

        # Save global stacker
        self._global_stacker.save(base_path / "global_stacker")

        # Save per-regime stackers
        for regime_id, stacker in self._regime_stackers.items():
            stacker.save(base_path / f"regime_{regime_id}_stacker")

        logger.info(
            "RegimeMOEStacker saved: global + %d regime specialists",
            len(self._regime_stackers),
        )

    @classmethod
    def load(cls, base_path: Path) -> RegimeMOEStacker:
        """Load all stackers from a directory."""
        from sibyl.learning.catboost_stacker import CatBoostMetaStacker

        base_path = Path(base_path)
        config_path = base_path / "regime_moe_config.json"
        config_data = json.loads(config_path.read_text())

        config = RegimeMOEConfig(
            min_samples_per_regime=config_data.get("min_samples_per_regime", 20),
            n_estimators=config_data.get("n_estimators", 200),
            max_depth=config_data.get("max_depth", 4),
            lr=config_data.get("lr", 0.03),
            seed=config_data.get("seed", 42),
            l2_leaf_reg=config_data.get("l2_leaf_reg", 3.0),
        )

        moe = cls(config=config)

        # Load global stacker
        moe._global_stacker = CatBoostMetaStacker.load(base_path / "global_stacker")

        # Load per-regime stackers
        regime_ids = config_data.get("regime_ids", [])
        moe._regime_stackers = {}
        for regime_id in regime_ids:
            moe._regime_stackers[regime_id] = CatBoostMetaStacker.load(
                base_path / f"regime_{regime_id}_stacker"
            )

        moe._fitted = True
        logger.info(
            "RegimeMOEStacker loaded: global + %d regime specialists",
            len(moe._regime_stackers),
        )
        return moe
