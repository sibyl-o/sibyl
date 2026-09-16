"""Settlement subscriber that feeds outcomes to the economics Bayesian expert.

Bridges the SettlementBus → EconomicsBayesianExpert.on_observation() gap so
regime probabilities update online after each settlement.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.economics.targets import BINARY_UPDATE_UNSUPPORTED
from sibyl.learning.settlement_bus import SettlementEvent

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
    save_dir:
        Directory to persist the evolved posterior to. Defaults to the expert's
        own load directory (``expert.model_dir``). ``None`` (and no model_dir)
        ⇒ in-memory only.
    save_every:
        Persist after this many updates. Default 0 disables persistence, which
        is byte-identical to the historical in-memory-only behaviour.
    """

    def __init__(
        self,
        plugin: Any,
        model: Any,
        expert: Any,
        *,
        save_dir: Any | None = None,
        save_every: int = 0,
    ) -> None:
        self._plugin = plugin
        self._model = model
        self._expert = expert
        self._save_dir = save_dir
        self._save_every = max(0, int(save_every))
        self._since_save = 0

    def on_settlement(self, event: SettlementEvent) -> None:
        """Handle a settlement event by updating Bayesian regime probs."""
        if event.domain != "economics":
            return

        if self._expert is None or not self._expert.is_fitted:
            return

        # Outcomes are YES-space; position publishers carry side-relative
        # confidence. Unknown-side history cannot support a statistical update.
        predicted_yes = event.prob_yes
        if predicted_yes is None:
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
        if (
            indicator in BINARY_UPDATE_UNSUPPORTED
            or getattr(self._expert, "indicator", "") in BINARY_UPDATE_UNSUPPORTED
            or bool(getattr(self._expert, "target_contract", ""))
        ):
            # Never update an original-release target from binary per-contract
            # events. A future scalar path needs verified source lineage and
            # one update per release, neither of which this bus payload carries.
            return
        if metadata.extra.get("target_error"):
            return
        threshold = metadata.extra.get("threshold")
        direction = metadata.extra.get("direction")

        # Retrieve cached features from prediction time
        features = self._model.get_cached_features(event.contract_id)

        observed = 1.0 if event.outcome else 0.0

        self._expert.on_observation(
            observed=observed,
            predicted=predicted_yes,
            features=features,
            indicator=indicator,
            threshold=threshold,
            direction=direction,
        )
        self._since_save += 1

        logger.info(
            "Bayesian regime update for %s: obs=%s pred=%.3f ind=%s thr=%s → probs=%s",
            event.contract_id,
            event.outcome,
            predicted_yes,
            indicator,
            threshold,
            self._expert.regime_probs.tolist(),
        )
        self._maybe_persist()

    def _maybe_persist(self) -> None:
        """Throttled persistence of the evolved posterior (fail-soft)."""
        if self._save_every <= 0 or self._since_save < self._save_every:
            return
        target = self._save_dir or getattr(self._expert, "model_dir", None)
        if target is None:
            return
        try:
            self._expert.save(target)
            self._since_save = 0
            logger.info("Economics Bayesian posterior persisted to %s", target)
        except Exception:  # noqa: BLE001 — persistence must never break settlement
            logger.warning("Economics Bayesian persist failed", exc_info=True)
