"""Economics refit trigger — per-indicator Beta posteriors.

Extracts the economic indicator from the contract ID prefix (KXCPI, KXGDP,
KXRATECUTCOUNT, KXPAYROLLS) and tracks accuracy independently.  When a
specific indicator's accuracy degrades, recommends adjusting that
indicator's confidence cap.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.refit_trigger import RefitRecommendation
from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)

INDICATOR_PREFIXES: dict[str, str] = {
    "KXCPI": "cpi",
    "KXGDP": "gdp",
    "KXRATECUTCOUNT": "rate_cuts",
    "KXPAYROLLS": "payrolls",
}


class _IndicatorState:
    """Beta posterior state for a single indicator."""

    __slots__ = ("alpha", "beta", "n_observations")

    def __init__(self, prior_strength: float) -> None:
        self.alpha = prior_strength
        self.beta = prior_strength
        self.n_observations = 0

    @property
    def posterior_mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)


class EconomicsRefitTrigger:
    """Per-indicator Beta posteriors for economics model accuracy."""

    def __init__(
        self,
        accuracy_threshold: float = 0.48,
        min_observations_per_indicator: int = 10,
        prior_strength: float = 3.0,
    ) -> None:
        self._accuracy_threshold = accuracy_threshold
        self._min_observations = min_observations_per_indicator
        self._prior_strength = prior_strength
        self._indicators: dict[str, _IndicatorState] = {}

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        if event.domain != "economics":
            return
        indicator = self._extract_indicator(event.contract_id)
        if indicator is None:
            return
        state = self._indicators.get(indicator)
        if state is None:
            state = _IndicatorState(self._prior_strength)
            self._indicators[indicator] = state

        p_yes = event.prob_yes  # YES-space or skip (#1682)
        if p_yes is None:
            return
        # Count only SCORED observations (see refit_trigger.py — same gate).
        state.n_observations += 1
        predicted_yes = p_yes >= 0.5
        if predicted_yes == event.outcome:
            state.alpha += 1
        else:
            state.beta += 1

    # -- Query methods ----------------------------------------------------

    def should_refit(self, indicator: str | None = None) -> bool:
        if indicator is not None:
            state = self._indicators.get(indicator)
            if state is None or state.n_observations < self._min_observations:
                return False
            return state.posterior_mean < self._accuracy_threshold
        return any(
            s.n_observations >= self._min_observations
            and s.posterior_mean < self._accuracy_threshold
            for s in self._indicators.values()
        )

    def get_recommendations(self) -> list[RefitRecommendation]:
        recs = []
        for indicator, state in self._indicators.items():
            if (
                state.n_observations >= self._min_observations
                and state.posterior_mean < self._accuracy_threshold
            ):
                confidence = min(
                    1.0,
                    max(
                        0.0,
                        (self._accuracy_threshold - state.posterior_mean) * 10,
                    ),
                )
                recs.append(
                    RefitRecommendation(
                        domain="economics",
                        model_name=f"economics_{indicator}",
                        reason=(
                            f"{indicator} accuracy posterior "
                            f"{state.posterior_mean:.3f} "
                            f"< threshold {self._accuracy_threshold:.3f}"
                        ),
                        confidence=confidence,
                        n_observations=state.n_observations,
                        accuracy_posterior=state.posterior_mean,
                        triggered_at=datetime.now(UTC),
                    )
                )
        return recs

    def reset(self, indicator: str | None = None) -> None:
        if indicator is not None:
            if indicator in self._indicators:
                self._indicators[indicator] = _IndicatorState(self._prior_strength)
        else:
            self._indicators.clear()

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "accuracy_threshold": self._accuracy_threshold,
            "min_observations": self._min_observations,
            "prior_strength": self._prior_strength,
            "indicators": {
                name: {
                    "alpha": s.alpha,
                    "beta": s.beta,
                    "n_observations": s.n_observations,
                }
                for name, s in self._indicators.items()
            },
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> EconomicsRefitTrigger:
        data = json.loads(path.read_text())
        trigger = cls(
            accuracy_threshold=data.get("accuracy_threshold", 0.48),
            min_observations_per_indicator=data.get("min_observations", 10),
            prior_strength=data.get("prior_strength", 3.0),
        )
        for name, ind_data in data.get("indicators", {}).items():
            state = _IndicatorState(trigger._prior_strength)
            state.alpha = ind_data["alpha"]
            state.beta = ind_data["beta"]
            state.n_observations = ind_data["n_observations"]
            trigger._indicators[name] = state
        return trigger

    # -- Internal ---------------------------------------------------------

    @staticmethod
    def _extract_indicator(contract_id: str) -> str | None:
        upper = contract_id.upper()
        for prefix, indicator in INDICATOR_PREFIXES.items():
            if upper.startswith(prefix):
                return indicator
        return None
