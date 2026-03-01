"""Settlement subscriber that feeds outcomes to the economics Bayesian expert.

Bridges the SettlementBus → EconomicsBayesianExpert.on_observation() gap so
regime probabilities update online after each settlement.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.learning.settlement_bus import SettlementEvent, SettlementSubscriber

logger = logging.getLogger(__name__)


class BayesianUpdateSubscriber:
    """Receives settlement events and updates the Bayesian expert's regime probs.

    Parses the contract via EconomicsContractParser to extract indicator,
    threshold, and direction.  Retrieves cached features from the prediction
    model (cached at predict_full time).

    Parameters
    ----------
    plugin:
        The economics domain plugin (for parser access).
    model:
        The EconomicsPredictionModel (for feature cache access).
    expert:
        The EconomicsBayesianExpert to update.
    """

    def __init__(
        self,
        plugin: Any,
        model: Any,
        expert: Any,
    ) -> None:
        self._plugin = plugin
        self._model = model
        self._expert = expert

    def on_settlement(self, event: SettlementEvent) -> None:
        """Handle a settlement event by updating Bayesian regime probs."""
        if event.domain != "economics":
            return

        if self._expert is None or not self._expert.is_fitted:
            return

        # Parse contract to get indicator/threshold/direction
        parser = self._plugin.get_parser()
        metadata = parser.parse(event.contract_id)
        if metadata is None:
            logger.debug(
                "BayesianUpdateSubscriber: could not parse %s",
                event.contract_id,
            )
            return

        indicator = metadata.extra.get("indicator", "")
        threshold = metadata.extra.get("threshold")
        direction = metadata.extra.get("direction")

        # Retrieve cached features from prediction time
        features = self._model.get_cached_features(event.contract_id)

        observed = 1.0 if event.outcome else 0.0

        self._expert.on_observation(
            observed=observed,
            predicted=event.predicted_prob,
            features=features,
            indicator=indicator,
            threshold=threshold,
            direction=direction,
        )

        logger.info(
            "Bayesian regime update for %s: obs=%s pred=%.3f ind=%s thr=%s → probs=%s",
            event.contract_id,
            event.outcome,
            event.predicted_prob,
            indicator,
            threshold,
            self._expert.regime_probs.tolist(),
        )
