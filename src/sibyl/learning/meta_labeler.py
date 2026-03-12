"""Meta-labeling classifier: predicts P(trade profitable after costs).

2nd-level binary classifier trained on trade-level meta-features rather
than raw market data.  The idea (De Prado, *Advances in Financial Machine
Learning*, Ch. 3) is that a primary model produces directional signals
while the meta-labeler decides *which* of those signals are worth acting on.

Meta-features are domain-agnostic signals derived from the primary model's
output dict:

- model_confidence: |prob - 0.5| * 2 (how decisive the model is)
- edge_magnitude: |model_prob - market_price| in cents
- prob_lower, prob_upper: Venn-ABERS interval bounds
- interval_width: prob_upper - prob_lower (uncertainty)
- ensemble_std: standard deviation across ensemble members
- vol: realized vol level
- hmm_regime: 0/1/2 (bull/neutral/bear) if available
- funding_rate: crypto-specific, NaN for other domains
- tte_days: time to expiry in days
- market_price_cents: contract price (proxy for implied prob)
- spot_strike_ratio: spot / strike (moneyness)

XGBoost is a deferred (optional) import, consistent with other model code.
NaN features are handled natively by XGBoost's learned split directions.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Ordered list of meta-features — used as column order for training/inference.
_META_FEATURE_NAMES = [
    "model_confidence",
    "edge_magnitude",
    "prob_lower",
    "prob_upper",
    "interval_width",
    "ensemble_std",
    "vol",
    "hmm_regime",
    "funding_rate",
    "tte_days",
    "market_price_cents",
    "spot_strike_ratio",
]


class MetaLabeler:
    """2nd-level classifier: predicts P(trade is profitable after costs).

    Parameters
    ----------
    n_estimators:
        Number of boosting rounds for the XGBoost classifier.
    max_depth:
        Maximum tree depth (shallow to avoid overfitting on few meta-features).
    random_state:
        Seed for reproducibility.
    """

    def __init__(
        self,
        n_estimators: int = 100,
        max_depth: int = 3,
        random_state: int = 42,
    ) -> None:
        self._n_estimators = n_estimators
        self._max_depth = max_depth
        self._random_state = random_state
        self._model: Any = None
        self._feature_names: list[str] = list(_META_FEATURE_NAMES)
        self._fitted = False

    # -- Properties ------------------------------------------------------------

    @property
    def fitted(self) -> bool:
        """Whether the meta-labeler has been trained."""
        return self._fitted

    @property
    def feature_names(self) -> list[str]:
        """Ordered list of meta-feature names."""
        return list(self._feature_names)

    # -- Meta-feature extraction -----------------------------------------------

    @staticmethod
    def extract_meta_features(
        full_output: dict[str, Any],
        market_price_cents: int,
    ) -> dict[str, float]:
        """Extract domain-agnostic meta-features from a model's full_output.

        Works with any domain's prediction dict.  Missing keys yield NaN,
        which XGBoost handles natively via learned split directions.

        Args:
            full_output: Dict returned by ``PredictionModel.predict_full()``.
            market_price_cents: Current contract price in cents (1-99).

        Returns:
            Dict mapping feature name to float value.
        """
        prob = full_output.get("probability", 0.5)
        prob_lower = full_output.get("prob_lower")
        prob_upper = full_output.get("prob_upper")

        # Interval width: NaN if either bound is missing
        if prob_lower is not None and prob_upper is not None:
            interval_width = float(prob_upper) - float(prob_lower)
        else:
            interval_width = float("nan")

        # Spot/strike ratio (moneyness)
        spot = full_output.get("spot", 0)
        strike = full_output.get("strike", 0)
        if strike is not None and strike > 0 and spot is not None:
            spot_strike_ratio = float(spot) / float(strike)
        else:
            spot_strike_ratio = float("nan")

        # TTE in days
        tte_years = full_output.get("tte_years")
        if tte_years is not None:
            tte_days = float(tte_years) * 365.25
        else:
            tte_days = float("nan")

        return {
            "model_confidence": abs(float(prob) - 0.5) * 2.0,
            "edge_magnitude": abs(float(prob) * 100.0 - float(market_price_cents)),
            "prob_lower": float(prob_lower) if prob_lower is not None else float("nan"),
            "prob_upper": float(prob_upper) if prob_upper is not None else float("nan"),
            "interval_width": interval_width,
            "ensemble_std": float(full_output.get("ensemble_std", float("nan"))),
            "vol": float(full_output.get("vol", float("nan"))),
            "hmm_regime": float(full_output.get("hmm_regime", float("nan"))),
            "funding_rate": float(full_output.get("funding_rate", float("nan"))),
            "tte_days": tte_days,
            "market_price_cents": float(market_price_cents),
            "spot_strike_ratio": spot_strike_ratio,
        }

    # -- Training --------------------------------------------------------------

    def fit(
        self,
        meta_features_df: Any,  # pd.DataFrame
        labels: Any,  # np.ndarray
    ) -> MetaLabeler:
        """Train the XGBoost binary classifier on trade outcomes.

        Args:
            meta_features_df: DataFrame with columns from ``_META_FEATURE_NAMES``.
                Extra columns are ignored; missing columns become NaN.
            labels: Binary array (1 = trade was profitable, 0 = not).

        Returns:
            self (for chaining).
        """
        import numpy as np
        import xgboost as xgb

        # Ensure correct column order, filling missing columns with NaN
        X = np.column_stack(
            [
                meta_features_df[col].values
                if col in meta_features_df.columns
                else np.full(len(meta_features_df), np.nan)
                for col in self._feature_names
            ]
        )

        y = np.asarray(labels, dtype=np.float64)

        self._model = xgb.XGBClassifier(
            n_estimators=self._n_estimators,
            max_depth=self._max_depth,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            eval_metric="logloss",
            random_state=self._random_state,
        )
        self._model.fit(X, y, verbose=False)
        self._fitted = True

        logger.info(
            "MetaLabeler fitted on %d samples (%d positive, %d features)",
            len(y),
            int(y.sum()),
            len(self._feature_names),
        )
        return self

    # -- Inference -------------------------------------------------------------

    def predict_proba(self, meta_features: dict[str, float]) -> float:
        """Return P(trade profitable) for a single trade opportunity.

        Args:
            meta_features: Dict from ``extract_meta_features()``.

        Returns:
            Probability in [0, 1].

        Raises:
            RuntimeError: If the model has not been fitted or loaded.
        """
        if not self._fitted or self._model is None:
            raise RuntimeError("MetaLabeler has not been fitted or loaded")

        import numpy as np

        X = np.array([[meta_features.get(f, float("nan")) for f in self._feature_names]])

        prob = float(self._model.predict_proba(X)[0, 1])
        return prob

    # -- Persistence -----------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save the meta-labeler to disk.

        Creates two files:
        - ``<path>``  : XGBoost model in JSON format.
        - ``<path>_meta.json`` : feature names + hyperparameters.

        Args:
            path: Base path for the model file (e.g. ``models/crypto_v6/meta_labeler.json``).
        """
        if not self._fitted or self._model is None:
            raise RuntimeError("Cannot save an unfitted MetaLabeler")

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Save XGBoost model
        self._model.save_model(str(path))

        # Save metadata alongside
        meta_path = path.parent / f"{path.stem}_meta.json"
        meta = {
            "feature_names": self._feature_names,
            "n_estimators": self._n_estimators,
            "max_depth": self._max_depth,
            "random_state": self._random_state,
        }
        meta_path.write_text(json.dumps(meta, indent=2))

        logger.info("MetaLabeler saved to %s", path)

    @classmethod
    def load(cls, path: str | Path) -> MetaLabeler:
        """Load a saved meta-labeler from disk.

        Args:
            path: Path to the XGBoost model file.
                Expects a companion ``<stem>_meta.json`` in the same directory.

        Returns:
            Loaded and ready-to-predict MetaLabeler instance.
        """
        import xgboost as xgb

        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"MetaLabeler model not found: {path}")

        # Load metadata
        meta_path = path.parent / f"{path.stem}_meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
            feature_names = meta.get("feature_names", list(_META_FEATURE_NAMES))
            n_estimators = meta.get("n_estimators", 100)
            max_depth = meta.get("max_depth", 3)
            random_state = meta.get("random_state", 42)
        else:
            feature_names = list(_META_FEATURE_NAMES)
            n_estimators = 100
            max_depth = 3
            random_state = 42
            logger.warning(
                "MetaLabeler metadata not found at %s, using defaults",
                meta_path,
            )

        labeler = cls(
            n_estimators=n_estimators,
            max_depth=max_depth,
            random_state=random_state,
        )
        labeler._feature_names = feature_names
        labeler._model = xgb.XGBClassifier()
        labeler._model.load_model(str(path))
        labeler._fitted = True

        logger.info("MetaLabeler loaded from %s (%d features)", path, len(feature_names))
        return labeler
