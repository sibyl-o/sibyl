"""NHL futures prediction via Elo + 16-team playoff Monte Carlo.

Replaces the 0.5 uniform fallback that NHLPredictionModel returns for
KXNHL-26-* (Stanley Cup), KXNHL-26-CONF-* (conference), and KXNHL-26-DIV-*
(division) contracts. Uses the existing NHLEloRatings to derive series
win probabilities, then runs 10,000 bracket simulations to aggregate.

Usage:

    from sibyl.domains.nhl.ratings import NHLEloRatings
    from sibyl.domains.nhl.futures import NHLFuturesModel, PlayoffSimulator

    ratings = NHLEloRatings(...)  # populated from nhl_games table
    sim = PlayoffSimulator.from_team_seeds(
        ratings,
        atlantic=("TOR", "TB", "FLA", "BOS"),
        metropolitan=("CAR", "NJ", "NYR", "PHI"),
        central=("DAL", "COL", "WPG", "MIN"),
        pacific=("EDM", "VGK", "LA", "VAN"),
    )
    model = NHLFuturesModel(simulator=sim)
    model.load()
    p = model.predict("KXNHL-26-COL", metadata)  # P(Colorado wins Cup)

The model caches simulation results — re-running predict on different
contracts hits the same cached probabilities. Call `unload()` to clear
the cache.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ..parser import _CONF_PATTERN, _CUP_PATTERN, _DIV_PATTERN
from ...base import ContractMetadata, PredictionModel
from .simulator import (
    BracketSimulationResults,
    DEFAULT_N_SIMS,
    DEFAULT_SEED,
    PlayoffSimulator,
)

logger = logging.getLogger(__name__)


class NHLFuturesModel(PredictionModel):
    """Stanley Cup / conference / division futures via bracket Monte Carlo."""

    def __init__(
        self,
        simulator: PlayoffSimulator,
        *,
        n_sims: int = DEFAULT_N_SIMS,
        seed: int = DEFAULT_SEED,
    ) -> None:
        self._simulator = simulator
        self._n_sims = n_sims
        self._seed = seed
        self._results: BracketSimulationResults | None = None

    @property
    def is_loaded(self) -> bool:
        return self._results is not None

    def load(self) -> None:
        """Run the bracket simulation and cache results."""
        if self._results is not None:
            return
        logger.info("Running %d-sim NHL playoff bracket Monte Carlo", self._n_sims)
        self._results = self._simulator.simulate()
        n_teams = len(self._results.cup_champion)
        top_5 = sorted(
            self._results.cup_champion.items(), key=lambda x: -x[1]
        )[:5]
        logger.info(
            "NHL futures model loaded: %d teams, top 5 cup probs: %s",
            n_teams,
            ", ".join(f"{t}={p:.1%}" for t, p in top_5),
        )

    def unload(self) -> None:
        self._results = None

    def predict(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> float:
        """Return probability for a futures contract.

        Recognizes:
        - KXNHL-26-{TEAM}            → Stanley Cup champion
        - KXNHL-26-CONF-{E|W}-{TEAM} → Conference winner
        - KXNHL-26-DIV-{DIV}-{TEAM}  → Division winner

        Returns 0.5 if the contract pattern doesn't match any known
        futures shape (caller should fall back to game-level model).
        """
        result: float = self.predict_full(contract_id, metadata, **context)["probability"]
        return result

    def predict_full(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> dict[str, Any]:
        """Return full prediction with diagnostics."""
        if self._results is None:
            self.load()
        # mypy: load() guarantees non-None
        assert self._results is not None

        # Try each pattern in specificity order: CONF + DIV before CUP
        # (CUP regex is the most permissive — matches KXNHL-26-XXX).
        # n_sims comes from the simulator's actual results, not self._n_sims
        # (which is just the constructor default; the simulator is the source
        # of truth).
        actual_n_sims = self._results.n_sims
        m_conf = _CONF_PATTERN.match(contract_id)
        if m_conf:
            team = m_conf.group(3).upper()
            prob = self._results.conference_winner.get(team, 0.0)
            return _bundle(prob, "futures_conference", contract_id, team, actual_n_sims)

        m_div = _DIV_PATTERN.match(contract_id)
        if m_div:
            team = m_div.group(3).upper()
            prob = self._results.division_winner.get(team, 0.0)
            return _bundle(prob, "futures_division", contract_id, team, actual_n_sims)

        m_cup = _CUP_PATTERN.match(contract_id)
        if m_cup:
            team = m_cup.group(2).upper()
            prob = self._results.cup_champion.get(team, 0.0)
            return _bundle(prob, "futures_cup", contract_id, team, actual_n_sims)

        # Unknown — return neutral with low confidence so caller can fall through
        return {
            "probability": 0.5,
            "confidence": 0.0,
            "model_type": "futures_unknown",
            "team": None,
            "n_sims": 0,
        }


def _bundle(
    prob: float, model_type: str, contract_id: str, team: str, n_sims: int
) -> dict[str, Any]:
    """Wrap a probability in the standard predict_full response dict."""
    # Confidence scales with sample size — 10k sims gives a 95% CI of
    # roughly ±1% so cap confidence at 0.9 (we never claim 100%).
    confidence = min(0.9, n_sims / 11_000.0)
    return {
        "probability": float(prob),
        "confidence": confidence,
        "model_type": model_type,
        "contract_id": contract_id,
        "team": team,
        "n_sims": n_sims,
    }
