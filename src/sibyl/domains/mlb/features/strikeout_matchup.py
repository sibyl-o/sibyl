"""Strikeout matchup model using odds-ratio interaction with platoon splits.

Predicts batter-vs-pitcher strikeout probability via an odds-ratio method:

    matchup_K = pitcher_K * batter_K / league_K

This captures the multiplicative interaction between a high-K pitcher
facing a high-K batter (or vice versa).  Raw rates are first regressed
toward the league mean using a Bayesian shrinkage formula to stabilise
small-sample estimates.  A handedness platoon adjustment is then applied:
same-hand matchups (RHP vs RHB, LHP vs LHB) increase K probability,
while opposite-hand matchups decrease it.

Reference:
    Albert, J. (2006). "Pitching Statistics, Talent and Luck, and the
    Best Strikeout Seasons of All-Time". *Journal of Quantitative
    Analysis in Sports*, 2(1).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)

# Valid handedness codes.
_VALID_HANDS = {"R", "L", "S"}

# Feature keys produced by ``extract_features()``.
_FEATURE_NAMES: list[str] = [
    "matchup_k_rate",
    "interaction_term",
    "handedness_factor",
    "confidence",
    "pitcher_k_rate",
    "batter_k_rate",
    "regressed_pitcher_k",
    "regressed_batter_k",
]


@dataclass(frozen=True)
class StrikeoutMatchupConfig:
    """Configuration for the strikeout matchup model.

    Attributes:
        min_pa: Minimum plate appearances for a reliable K rate.
        regression_pa: PA count used as the prior weight when
            regressing toward the league mean.
        league_avg_k_rate: League-wide strikeout rate (2023-2024 MLB).
        platoon_split_factor: Magnitude of the handedness platoon
            adjustment applied to the interaction term.
    """

    min_pa: int = 50
    regression_pa: int = 200
    league_avg_k_rate: float = 0.224
    platoon_split_factor: float = 0.15


@dataclass
class StrikeoutMatchupSignal:
    """Result of a strikeout matchup prediction.

    Attributes:
        matchup_k_rate: Predicted K rate for this matchup (0-1).
        interaction_term: Raw odds-ratio: pitcher_K * batter_K / league_K.
        handedness_factor: Platoon adjustment applied (positive = higher K).
        confidence: Sample-size-based confidence in [0, 1].
        pitcher_k_rate: Input pitcher strikeout rate.
        batter_k_rate: Input batter strikeout rate.
        regressed_pitcher_k: Pitcher K rate after regression to mean.
        regressed_batter_k: Batter K rate after regression to mean.
    """

    matchup_k_rate: float
    interaction_term: float
    handedness_factor: float
    confidence: float
    pitcher_k_rate: float
    batter_k_rate: float
    regressed_pitcher_k: float
    regressed_batter_k: float


class StrikeoutMatchupModel:
    """Predict batter-vs-pitcher strikeout probability.

    Uses an odds-ratio interaction term (pitcher_K * batter_K / league_K)
    with Bayesian regression to the mean and a handedness platoon split.

    Parameters:
        config: Optional :class:`StrikeoutMatchupConfig`. Falls back to
            defaults if not supplied.

    Example::

        model = StrikeoutMatchupModel()
        signal = model.predict(
            pitcher_k_rate=0.28,
            pitcher_pa=500,
            batter_k_rate=0.22,
            batter_pa=400,
            pitcher_hand="R",
            batter_hand="L",
        )
        print(signal.matchup_k_rate)
    """

    def __init__(self, config: StrikeoutMatchupConfig | None = None) -> None:
        self._config = config or StrikeoutMatchupConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def predict(
        self,
        pitcher_k_rate: float,
        pitcher_pa: int,
        batter_k_rate: float,
        batter_pa: int,
        pitcher_hand: str = "R",
        batter_hand: str = "R",
    ) -> StrikeoutMatchupSignal:
        """Compute a full matchup strikeout prediction.

        Args:
            pitcher_k_rate: Observed pitcher K rate (0-1).
            pitcher_pa: Pitcher plate appearances faced.
            batter_k_rate: Observed batter K rate (0-1).
            batter_pa: Batter plate appearances.
            pitcher_hand: Pitcher throwing hand (``"R"``, ``"L"``).
            batter_hand: Batter batting hand (``"R"``, ``"L"``, ``"S"``).

        Returns:
            A populated :class:`StrikeoutMatchupSignal`.
        """
        # Regress rates toward the league mean.
        reg_pitcher = self._regress_to_mean(pitcher_k_rate, pitcher_pa)
        reg_batter = self._regress_to_mean(batter_k_rate, batter_pa)

        # Odds-ratio interaction.
        interaction = self._compute_interaction(reg_pitcher, reg_batter)

        # Platoon adjustment.
        platoon = self._platoon_adjustment(pitcher_hand, batter_hand)

        # Final matchup K rate (clamped to [0, 1]).
        matchup_k = float(np.clip(interaction + platoon, 0.0, 1.0))

        confidence = self._compute_confidence(pitcher_pa, batter_pa)

        logger.debug(
            "strikeout_matchup_predict",
            pitcher_k=pitcher_k_rate,
            batter_k=batter_k_rate,
            reg_pitcher_k=reg_pitcher,
            reg_batter_k=reg_batter,
            interaction=interaction,
            platoon=platoon,
            matchup_k=matchup_k,
            confidence=confidence,
        )

        return StrikeoutMatchupSignal(
            matchup_k_rate=matchup_k,
            interaction_term=interaction,
            handedness_factor=platoon,
            confidence=confidence,
            pitcher_k_rate=pitcher_k_rate,
            batter_k_rate=batter_k_rate,
            regressed_pitcher_k=reg_pitcher,
            regressed_batter_k=reg_batter,
        )

    def extract_features(
        self,
        pitcher_k_rate: float,
        pitcher_pa: int,
        batter_k_rate: float,
        batter_pa: int,
        pitcher_hand: str = "R",
        batter_hand: str = "R",
    ) -> dict[str, float]:
        """Extract a flat feature dict for ML consumption.

        Returns the same values as :meth:`predict`, keyed by
        :data:`_FEATURE_NAMES`.
        """
        signal = self.predict(
            pitcher_k_rate=pitcher_k_rate,
            pitcher_pa=pitcher_pa,
            batter_k_rate=batter_k_rate,
            batter_pa=batter_pa,
            pitcher_hand=pitcher_hand,
            batter_hand=batter_hand,
        )
        return {
            "matchup_k_rate": signal.matchup_k_rate,
            "interaction_term": signal.interaction_term,
            "handedness_factor": signal.handedness_factor,
            "confidence": signal.confidence,
            "pitcher_k_rate": signal.pitcher_k_rate,
            "batter_k_rate": signal.batter_k_rate,
            "regressed_pitcher_k": signal.regressed_pitcher_k,
            "regressed_batter_k": signal.regressed_batter_k,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _regress_to_mean(self, observed_rate: float, sample_size: int) -> float:
        """Bayesian regression toward the league mean.

        Formula:
            regressed = (observed * n + league_avg * regression_pa)
                      / (n + regression_pa)

        When *n* is zero the result is the league average.  When *n* is
        very large the result approaches *observed_rate*.
        """
        n = max(sample_size, 0)
        cfg = self._config
        numerator = observed_rate * n + cfg.league_avg_k_rate * cfg.regression_pa
        denominator = n + cfg.regression_pa
        return float(numerator / denominator)

    def _compute_interaction(self, pitcher_k: float, batter_k: float) -> float:
        """Odds-ratio interaction: pitcher_K * batter_K / league_K.

        If the league average is zero (degenerate config), returns the
        product of the two rates to avoid division by zero.
        """
        league_k = self._config.league_avg_k_rate
        if league_k <= 0.0:
            return float(pitcher_k * batter_k)
        return float(pitcher_k * batter_k / league_k)

    def _platoon_adjustment(self, pitcher_hand: str, batter_hand: str) -> float:
        """Compute the handedness platoon adjustment.

        Same-hand matchups (RHP vs RHB, LHP vs LHB) favour the pitcher,
        yielding a *positive* adjustment (higher K rate).  Opposite-hand
        matchups (RHP vs LHB, LHP vs RHB) favour the batter, yielding a
        *negative* adjustment.

        Switch hitters (``"S"``) are treated as neutral (no adjustment).
        Invalid hand codes default to ``"R"``.
        """
        factor = self._config.platoon_split_factor

        p = pitcher_hand.upper() if isinstance(pitcher_hand, str) else "R"
        b = batter_hand.upper() if isinstance(batter_hand, str) else "R"

        # Normalise invalid codes to "R".
        if p not in _VALID_HANDS:
            p = "R"
        if b not in _VALID_HANDS:
            b = "R"

        # Switch hitters neutralise the platoon split.
        if b == "S":
            return 0.0

        if p == b:
            # Same hand → pitcher advantage → higher K.
            return float(factor)
        else:
            # Opposite hand → batter advantage → lower K.
            return float(-factor)

    def _compute_confidence(self, pitcher_pa: int, batter_pa: int) -> float:
        """Sample-size-based confidence score in [0, 1].

        ``confidence = min(1.0, min(pitcher_pa, batter_pa) / min_pa)``
        """
        min_pa = max(self._config.min_pa, 1)
        smaller = min(max(pitcher_pa, 0), max(batter_pa, 0))
        return float(np.clip(smaller / min_pa, 0.0, 1.0))
