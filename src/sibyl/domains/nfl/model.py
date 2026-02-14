"""
NFL prediction model adapter for Sibyl.

Wraps an external GameOutcomeModel (from nfl-analytics or standalone
model artifacts) as a sibyl PredictionModel. This is the adapter layer
between domain-specific ML models and the generic trading system.

The model produces:
- Win probability: Direct probability for win contracts
- Spread probability: P(home covers line) via normal CDF
- Total probability: P(total > line) via normal CDF

Usage:
    from sibyl.domains.nfl.model import NFLPredictionModel

    model = NFLPredictionModel(model_dir="models/production/game_outcome_v2")
    model.load()
    prob = model.predict("KXNFL-26-WIN-KC", metadata, week=5)
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel

logger = logging.getLogger(__name__)


class NFLPredictionModel(PredictionModel):
    """Adapter wrapping a GameOutcomeModel as a sibyl PredictionModel.

    The actual model loading is optional — if the underlying model isn't
    available (no nfl-analytics dependency), the adapter logs a warning
    and returns None from predict methods.

    For production use, inject the model via set_model() or ensure the
    model artifacts are available at model_dir.
    """

    def __init__(self, model_dir: str = "") -> None:
        self._model_dir = model_dir
        self._model: Any = None  # Will be GameOutcomeModel if available
        self._current_week: int | None = None
        self._current_season: int | None = None

    def set_week(self, season: int, week: int) -> None:
        """Set the current season/week for feature extraction."""
        self._current_season = season
        self._current_week = week

    def set_model(self, model: Any) -> None:
        """Inject a model instance directly (for testing or custom models)."""
        self._model = model

    def load(self) -> None:
        """Load model artifacts from model_dir.

        Attempts to import GameOutcomeModel from nfl-analytics.
        Falls back gracefully if not available.
        """
        if self._model is not None:
            return  # Already loaded or injected

        if not self._model_dir:
            logger.info("NFLPredictionModel: no model_dir specified, model not loaded")
            return

        try:
            # Try to import from nfl-analytics (optional dependency)
            from py.models.game_outcome_model_fixed import GameOutcomeModel

            self._model = GameOutcomeModel(model_dir=self._model_dir)
            self._model.load_models()
            logger.info("Loaded GameOutcomeModel from %s", self._model_dir)
        except ImportError:
            logger.info(
                "GameOutcomeModel not available (nfl-analytics not installed). "
                "Inject a model via set_model() for production use."
            )
        except Exception:
            logger.exception("Failed to load GameOutcomeModel from %s", self._model_dir)

    def unload(self) -> None:
        """Release model resources."""
        self._model = None

    def predict(self, contract_id: str, metadata: ContractMetadata, **context: Any) -> float:
        """Predict probability for an NFL contract.

        Returns 0.5 (no-edge) if the model isn't loaded.
        """
        result = self.predict_full(contract_id, metadata, **context)
        return result.get("probability", 0.5)

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Produce full prediction including spread, total, win_prob, and uncertainty."""
        if self._model is None:
            return {"probability": 0.5, "confidence": 0.0}

        home_team = metadata.extra.get("home_team", "")
        away_team = metadata.extra.get("away_team", "")
        season = metadata.extra.get("season", self._current_season or 2026)
        week = context.get("week", self._current_week)

        if not away_team:
            # Win contracts don't have opponent in the ID
            return {"probability": 0.5, "confidence": 0.0}

        try:
            result = self._model.predict(
                home_team=home_team,
                away_team=away_team,
                season=season,
                week=week,
            )

            # Convert model output to probability for this contract type
            contract_type = metadata.contract_type
            home_win_prob = result["home_win_probability"]
            home_spread = result["home_spread"]
            total_points = result["total_points"]
            spread_std = result.get("spread_std", 3.5)
            total_std = result.get("total_std", 5.0)

            prob = self._contract_probability(
                contract_type, metadata, home_win_prob, home_spread,
                total_points, spread_std, total_std,
            )

            confidence = max(0.1, 1.0 - (spread_std / 20.0))

            return {
                "probability": prob,
                "confidence": confidence,
                "home_spread": home_spread,
                "total_points": total_points,
                "home_win_probability": home_win_prob,
                "spread_std": spread_std,
                "total_std": total_std,
            }

        except Exception:
            logger.exception("NFLPredictionModel.predict_full failed for %s", contract_id)
            return {"probability": 0.5, "confidence": 0.0}

    def _contract_probability(
        self,
        contract_type: str,
        metadata: ContractMetadata,
        home_win_prob: float,
        home_spread: float,
        total_points: float,
        spread_std: float,
        total_std: float,
    ) -> float:
        """Convert model outputs to probability for a specific contract type."""
        if contract_type == "win":
            return home_win_prob

        if contract_type == "spread":
            line = metadata.extra.get("line")
            if line is None:
                return 0.5
            from scipy.stats import norm

            prob = float(norm.cdf(home_spread + line, loc=0, scale=spread_std))
            return max(0.01, min(0.99, prob))

        if contract_type == "total":
            line = metadata.extra.get("line")
            if line is None:
                return 0.5
            from scipy.stats import norm

            prob = 1.0 - float(norm.cdf(line, loc=total_points, scale=total_std))
            return max(0.01, min(0.99, prob))

        return 0.5
