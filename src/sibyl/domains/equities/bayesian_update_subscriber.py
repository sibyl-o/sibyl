"""Settlement subscriber that feeds outcomes to the equities Bayesian expert.

Bridges SettlementBus → EquitiesBayesianExpert.on_observation() so the
risk_on/risk_off regime belief updates online after each equities settlement.
The binary settlement outcome maps directly onto the expert's binary
observation (1 = the name outperformed); unlike economics, no contract parse or
feature cache is needed because the regime update consumes only
(observed, predicted).

Persistence: every ``save_every`` updates the evolved ``regime_probs`` are
written back to the expert's load directory, so online learning survives a
process restart — the cross-cutting gap that the economics subscriber left open
(it updates in memory only, so a restart reloads the frozen artifact). Fail-soft
throughout: a persist error is logged and never breaks the settlement path.

Timing caveat: like all settlement-driven updates, the regime belief moves
*after* a position settles, so it benefits the next ranking cycle, not the trade
that just closed. For a slow cross-sectional regime state shared across the book
that is the intended behaviour (it compounds across settlements).
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


class EquitiesBayesianUpdateSubscriber:
    """Update the equities Bayesian expert's regime probs on each settlement.

    Parameters
    ----------
    expert:
        The EquitiesBayesianExpert to update.
    save_dir:
        Directory to persist the evolved posterior to. Defaults to the expert's
        own load directory (``expert.model_dir``). ``None`` (and no model_dir)
        ⇒ in-memory only (updates are lost on restart).
    save_every:
        Persist after this many updates (throttle). 0 disables persistence.
    """

    def __init__(self, expert: Any, *, save_dir: Any | None = None, save_every: int = 10) -> None:
        self._expert = expert
        self._save_dir = save_dir
        self._save_every = max(0, int(save_every))
        self._since_save = 0

    def on_settlement(self, event: SettlementEvent) -> None:
        """Handle a settlement event by updating Bayesian regime probs."""
        if event.domain != "equities":
            return
        if self._expert is None or not self._expert.is_fitted:
            return

        observed = 1.0 if event.outcome else 0.0
        p_yes = event.prob_yes  # YES-space or skip (#1682)
        if p_yes is None:
            return
        self._expert.on_observation(observed=observed, predicted=p_yes)
        self._since_save += 1

        logger.info(
            "Equities Bayesian regime update for %s: obs=%s pred=%.3f → probs=%s",
            event.contract_id,
            event.outcome,
            event.predicted_prob,
            self._expert.regime_probs.tolist(),
        )
        self._maybe_persist()

    def _maybe_persist(self) -> None:
        if self._save_every <= 0 or self._since_save < self._save_every:
            return
        target = self._save_dir or getattr(self._expert, "model_dir", None)
        if target is None:
            return
        try:
            self._expert.save(target)
            self._since_save = 0
            logger.info("Equities Bayesian posterior persisted to %s", target)
        except Exception:  # noqa: BLE001 — persistence must never break settlement
            logger.warning("Equities Bayesian persist failed", exc_info=True)
