"""Post-blowout letdown (hangover) effect model for sports prediction.

Teams that win by large margins tend to underperform the spread in
their next game. This is a well-documented psychological/motivational
effect across NFL, MLB, and NHL:

- Letdown after emotional highs (blowout wins)
- Reduced preparation intensity after dominant victories
- Travel fatigue compounding the motivational drop
- Lookahead to future marquee opponents causing distraction

The composite hangover signal combines three sub-factors:

    composite = w_letdown * letdown + w_travel * travel + w_lookahead * lookahead

where each sub-factor is in [0, 1] and the composite maps linearly
to a spread adjustment (negative = team expected to underperform).

Cross-sport: caller scales ``blowout_margin`` and ``big_win_margin``
for the sport (e.g., 14/7 for NFL, 5/3 for MLB, 3/2 for NHL).

Reference: Vergin 2001 "Overreaction in the NFL Point Spread Market";
Paul & Weinbach 2014 "Market Efficiency and Behavioral Biases in
the WNBA Betting Market"
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class HangoverEffectConfig:
    """Configuration for the hangover/letdown effect model."""

    blowout_margin: int = 14  # NFL-sized; caller scales for MLB/NHL
    big_win_margin: int = 7  # threshold for "big" win (moderate letdown)
    travel_weight: float = 0.3  # weight of travel factor in composite
    lookback_games: int = 10  # max recent games to consider
    decay_rate: float = 0.9  # exponential decay for recency weighting

    def __post_init__(self) -> None:
        if self.blowout_margin <= 0:
            raise ValueError("blowout_margin must be positive")
        if self.big_win_margin <= 0:
            raise ValueError("big_win_margin must be positive")
        if not 0.0 <= self.travel_weight <= 1.0:
            raise ValueError("travel_weight must be in [0, 1]")
        if self.lookback_games < 1:
            raise ValueError("lookback_games must be >= 1")
        if not 0.0 < self.decay_rate <= 1.0:
            raise ValueError("decay_rate must be in (0, 1]")


@dataclass
class HangoverSignal:
    """Result of hangover effect computation."""

    letdown_score: float = 0.0  # 0-1, higher = more letdown risk
    travel_factor: float = 0.0  # 0-1, travel fatigue component
    lookahead_factor: float = 0.0  # 0-1, distraction risk
    composite_hangover: float = 0.0  # weighted combination
    spread_adjustment: float = 0.0  # suggested spread adjustment (points)
    recent_margin: float = 0.0  # margin of most recent game


class HangoverEffectModel:
    """Post-blowout letdown detector for cross-sport spread prediction.

    Computes a composite hangover signal from three sub-factors
    (letdown, travel, lookahead) and maps it to a spread adjustment.
    Pure numpy, no external data dependencies.

    Usage::

        model = HangoverEffectModel()
        signal = model.compute(
            margins=[21.0, -3.0, 14.0, 28.0],
            is_away=[False, True, False, True],
            next_opponent_strength=0.3,
        )
        print(signal.composite_hangover)  # high letdown risk
        print(signal.spread_adjustment)   # negative = underperform spread

    Args:
        config: Optional configuration. Defaults to NFL-sized margins.
    """

    # Sub-factor weights (letdown gets remainder after travel)
    _LETDOWN_WEIGHT_BASE: float = 0.5
    _LOOKAHEAD_WEIGHT: float = 0.2
    # Max spread adjustment in points
    _MAX_SPREAD_ADJ: float = 3.0

    def __init__(self, config: HangoverEffectConfig | None = None) -> None:
        self._config = config or HangoverEffectConfig()
        logger.debug(
            "hangover_effect_init",
            blowout_margin=self._config.blowout_margin,
            big_win_margin=self._config.big_win_margin,
            lookback=self._config.lookback_games,
        )

    @property
    def config(self) -> HangoverEffectConfig:
        """Return the model configuration."""
        return self._config

    def compute(
        self,
        margins: list[float],
        is_away: list[bool],
        next_opponent_strength: float = 0.5,
    ) -> HangoverSignal:
        """Compute the hangover signal from recent game history.

        Args:
            margins: Recent game margins (positive = win), most recent last.
            is_away: Whether each game was away (parallel to margins).
            next_opponent_strength: Strength of next opponent, 0-1
                (0 = weak, 1 = strong).

        Returns:
            HangoverSignal with all sub-factors and composite score.
        """
        if not margins:
            logger.debug("hangover_empty_margins")
            return HangoverSignal()

        # Truncate to lookback window
        n = self._config.lookback_games
        margins_arr = margins[-n:]
        away_arr = is_away[-n:] if is_away else [False] * len(margins_arr)

        # Ensure parallel arrays match length
        if len(away_arr) < len(margins_arr):
            away_arr = [False] * (len(margins_arr) - len(away_arr)) + away_arr
        elif len(away_arr) > len(margins_arr):
            away_arr = away_arr[-len(margins_arr) :]

        recent_margin = float(margins_arr[-1])

        letdown = self._compute_letdown(margins_arr)
        travel = self._compute_travel(away_arr)
        lookahead = self._compute_lookahead(
            next_opponent_strength, recent_margin
        )

        # Weighted composite
        tw = self._config.travel_weight
        lw = self._LETDOWN_WEIGHT_BASE
        aw = self._LOOKAHEAD_WEIGHT
        # Normalize weights so they sum to 1
        total_w = lw + tw + aw
        composite = (lw * letdown + tw * travel + aw * lookahead) / total_w

        # Clamp to [0, 1]
        composite = float(np.clip(composite, 0.0, 1.0))

        spread_adj = self._compute_spread_adj(composite)

        signal = HangoverSignal(
            letdown_score=letdown,
            travel_factor=travel,
            lookahead_factor=lookahead,
            composite_hangover=composite,
            spread_adjustment=spread_adj,
            recent_margin=recent_margin,
        )

        logger.debug(
            "hangover_computed",
            letdown=round(letdown, 3),
            travel=round(travel, 3),
            lookahead=round(lookahead, 3),
            composite=round(composite, 3),
            spread_adj=round(spread_adj, 2),
        )

        return signal

    def extract_features(
        self,
        margins: list[float],
        is_away: list[bool],
        next_opponent_strength: float = 0.5,
    ) -> dict[str, float]:
        """Extract a flat feature dictionary from the hangover signal.

        Args:
            margins: Recent game margins (positive = win), most recent last.
            is_away: Whether each game was away (parallel to margins).
            next_opponent_strength: Strength of next opponent, 0-1.

        Returns:
            Dictionary of feature name -> value.
        """
        signal = self.compute(margins, is_away, next_opponent_strength)
        return {
            "hangover_letdown_score": signal.letdown_score,
            "hangover_travel_factor": signal.travel_factor,
            "hangover_lookahead_factor": signal.lookahead_factor,
            "hangover_composite": signal.composite_hangover,
            "hangover_spread_adj": signal.spread_adjustment,
            "hangover_recent_margin": signal.recent_margin,
        }

    def _compute_letdown(self, margins: list[float]) -> float:
        """Compute letdown risk from recent game margins.

        If the most recent game was a blowout win, letdown risk is high.
        Uses exponential decay so very recent blowouts matter more.

        Args:
            margins: Recent margins (positive = win), most recent last.

        Returns:
            Letdown score in [0, 1].
        """
        if not margins:
            return 0.0

        arr = np.array(margins, dtype=np.float64)
        n = len(arr)

        # Exponential decay weights: most recent game has weight 1.0
        weights = np.array(
            [self._config.decay_rate ** (n - 1 - i) for i in range(n)],
            dtype=np.float64,
        )

        blowout = float(self._config.blowout_margin)
        big_win = float(self._config.big_win_margin)

        # Score each game: blowout win -> 1.0, big win -> 0.5, else -> 0.0
        # Losses and close wins contribute nothing to letdown
        scores = np.zeros(n, dtype=np.float64)
        for i in range(n):
            margin = arr[i]
            if margin >= blowout:
                scores[i] = 1.0
            elif margin >= big_win:
                # Linear interpolation between big_win and blowout
                if blowout > big_win:
                    scores[i] = 0.5 * (margin - big_win) / (blowout - big_win) + 0.5
                else:
                    scores[i] = 0.5
            elif margin > 0:
                # Small wins: minor contribution
                scores[i] = 0.2 * margin / big_win if big_win > 0 else 0.0

        # Weighted average
        w_sum = float(np.sum(weights))
        if w_sum == 0:
            return 0.0

        letdown = float(np.sum(weights * scores)) / w_sum
        return float(np.clip(letdown, 0.0, 1.0))

    def _compute_travel(self, is_away: list[bool]) -> float:
        """Compute travel fatigue factor from recent schedule.

        Args:
            is_away: Whether each game was away, most recent last.

        Returns:
            Travel factor in [0, 1]. Higher = more travel fatigue.
        """
        if not is_away:
            return 0.0

        arr = np.array(is_away, dtype=np.float64)
        n = len(arr)

        # Exponential decay weights
        weights = np.array(
            [self._config.decay_rate ** (n - 1 - i) for i in range(n)],
            dtype=np.float64,
        )

        w_sum = float(np.sum(weights))
        if w_sum == 0:
            return 0.0

        travel = float(np.sum(weights * arr)) / w_sum
        return float(np.clip(travel, 0.0, 1.0))

    def _compute_lookahead(
        self,
        next_opponent_strength: float,
        upcoming_margin_context: float,
    ) -> float:
        """Compute lookahead/distraction factor.

        Letdown risk is higher when:
        - Team just won big (high margin) AND next opponent is weak
        - The contrast creates complacency

        When next opponent is strong, teams tend to focus more, reducing
        letdown risk.

        Args:
            next_opponent_strength: 0-1 (0 = weak, 1 = strong).
            upcoming_margin_context: Recent game margin for context.

        Returns:
            Lookahead factor in [0, 1].
        """
        # Clamp strength to [0, 1]
        strength = float(np.clip(next_opponent_strength, 0.0, 1.0))

        # If recent margin is negative (loss), no lookahead letdown
        if upcoming_margin_context <= 0:
            return 0.0

        # Weak next opponent after big win -> high letdown risk
        # Strong next opponent -> low letdown (team will focus)
        weakness = 1.0 - strength

        # Scale by how big the recent win was
        blowout = float(self._config.blowout_margin)
        margin_factor = min(upcoming_margin_context / blowout, 1.0) if blowout > 0 else 0.0

        lookahead = weakness * margin_factor
        return float(np.clip(lookahead, 0.0, 1.0))

    def _compute_spread_adj(self, composite: float) -> float:
        """Map composite hangover score to spread adjustment.

        Linear mapping: composite 0 -> 0 points, composite 1 -> -MAX_SPREAD_ADJ.
        Negative adjustment means team expected to underperform the spread.

        Args:
            composite: Composite hangover score in [0, 1].

        Returns:
            Spread adjustment in points (negative = underperform).
        """
        return -self._MAX_SPREAD_ADJ * float(np.clip(composite, 0.0, 1.0))
