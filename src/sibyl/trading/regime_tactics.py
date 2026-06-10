"""Regime-conditional execution tactics for min_edge and Kelly sizing.

Maps HMM regime states (0=bear, 1=neutral, 2=bull) to execution
parameter multipliers.  Bull regimes widen min_edge (more selective,
higher conviction required) and reduce Kelly cap (smaller bets in
trending markets where reversals are costly).  Bear regimes tighten
min_edge (accept smaller edges -- more opportunities) and cut Kelly
further (capital preservation).

Usage::

    tactics = RegimeExecutionTactics()
    min_edge, kelly_cap = tactics.adjust(
        base_min_edge_cents=8,
        base_kelly_cap=0.25,
        hmm_regime=0,  # bear
    )
    # min_edge=6, kelly_cap=0.15

The module is intentionally stateless -- all behaviour is determined
by the config and the regime value passed to each call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.learning.regime_state import RegimeState

logger = logging.getLogger(__name__)

# HMM regime constants.
# MUST match HMMRegimeDetector.predict, which emits hmm_regime from
# state_order sorted ASCENDING by mean return (hmm_regime.py:107-111):
# the lowest-return state is 0 (bear), the highest is 2 (bull). This is
# the same convention as conformal_prediction.py:479 and the trainer's
# regime labels. directional.py feeds the raw detector integer straight
# into adjust(), so an inverted mapping here silently sign-flips live
# Kelly/min_edge sizing (regression guarded by
# TestRegimeConventionMatchesDetectorOutput).
REGIME_BEAR = 0
REGIME_NEUTRAL = 1
REGIME_BULL = 2


@dataclass(frozen=True)
class RegimeTacticsConfig:
    """Multipliers for regime-dependent execution parameters.

    Edge multipliers scale min_edge_cents.  Values > 1 widen the gate
    (require more edge), values < 1 tighten it (accept less edge).

    Kelly scales multiply the kelly_fraction_cap.  Values < 1 reduce
    position sizing; values == 1 leave it unchanged.
    """

    # --- min_edge multipliers ---
    bull_min_edge_mult: float = 1.25
    neutral_min_edge_mult: float = 1.0
    bear_min_edge_mult: float = 0.75

    # --- Kelly cap scales ---
    bull_kelly_scale: float = 0.8
    neutral_kelly_scale: float = 1.0
    bear_kelly_scale: float = 0.6

    # --- fallbacks for None / unknown regime ---
    unknown_regime_mult: float = 1.0
    unknown_kelly_scale: float = 1.0

    def __post_init__(self) -> None:
        # Validate edge multipliers > 0
        for name in (
            "bull_min_edge_mult",
            "neutral_min_edge_mult",
            "bear_min_edge_mult",
            "unknown_regime_mult",
        ):
            val = getattr(self, name)
            if val <= 0:
                raise ValueError(f"{name} must be > 0, got {val}")

        # Validate kelly scales in (0, 1.0]
        for name in (
            "bull_kelly_scale",
            "neutral_kelly_scale",
            "bear_kelly_scale",
            "unknown_kelly_scale",
        ):
            val = getattr(self, name)
            if not (0 < val <= 1.0):
                raise ValueError(f"{name} must be in (0, 1.0], got {val}")


class RegimeExecutionTactics:
    """Adjust execution parameters based on HMM regime state.

    Stateless: each call takes the current regime and base parameters,
    returning the adjusted values.
    """

    def __init__(self, config: RegimeTacticsConfig | None = None) -> None:
        self._config = config or RegimeTacticsConfig()

    @property
    def config(self) -> RegimeTacticsConfig:
        return self._config

    def _resolve_mult(self, regime: int | float | None) -> tuple[float, float]:
        """Return (edge_mult, kelly_scale) for the given regime."""
        cfg = self._config

        if regime is None or (isinstance(regime, float) and regime != regime):
            # None or NaN -> unknown fallback
            return cfg.unknown_regime_mult, cfg.unknown_kelly_scale

        regime_int = int(regime)
        mapping = {
            REGIME_BULL: (cfg.bull_min_edge_mult, cfg.bull_kelly_scale),
            REGIME_NEUTRAL: (cfg.neutral_min_edge_mult, cfg.neutral_kelly_scale),
            REGIME_BEAR: (cfg.bear_min_edge_mult, cfg.bear_kelly_scale),
        }

        if regime_int in mapping:
            return mapping[regime_int]

        # Unknown integer regime -> fallback
        logger.warning("Unknown HMM regime %d, using fallback multipliers", regime_int)
        return cfg.unknown_regime_mult, cfg.unknown_kelly_scale

    def adjust_min_edge(
        self,
        base_min_edge_cents: int,
        regime: int | float | None,
    ) -> int:
        """Scale min_edge_cents by the regime multiplier.

        Returns:
            Adjusted min_edge in cents, floored at 1.
        """
        mult, _ = self._resolve_mult(regime)
        return max(1, round(base_min_edge_cents * mult))

    def adjust_kelly_cap(
        self,
        base_kelly_cap: float,
        regime: int | float | None,
    ) -> float:
        """Scale kelly_fraction_cap by the regime scale factor.

        Returns:
            Adjusted Kelly cap, floored at 0.01.
        """
        _, scale = self._resolve_mult(regime)
        return max(0.01, base_kelly_cap * scale)

    def adjust(
        self,
        base_min_edge_cents: int,
        base_kelly_cap: float,
        hmm_regime: int | float | None,
    ) -> tuple[int, float]:
        """Adjust both min_edge and Kelly cap for the given regime.

        Returns:
            (adjusted_min_edge_cents, adjusted_kelly_cap)
        """
        return (
            self.adjust_min_edge(base_min_edge_cents, hmm_regime),
            self.adjust_kelly_cap(base_kelly_cap, hmm_regime),
        )

    def adjust_for_character(
        self,
        base_min_edge_cents: int,
        base_kelly_cap: float,
        character: str | None,
        character_multipliers: dict[str, tuple[float, float]] | None = None,
    ) -> tuple[int, float]:
        """Adjust execution parameters based on VIX×COR character state.

        When ``character_multipliers`` is provided, looks up the character
        string (calm/trending/volatile/crisis) and applies the (edge_mult,
        kelly_scale) tuple.  When not provided, uses default multipliers
        from :class:`CharacterRegimeDetector`.

        Returns:
            (adjusted_min_edge_cents, adjusted_kelly_cap)
        """
        if character is None:
            return base_min_edge_cents, base_kelly_cap

        defaults: dict[str, tuple[float, float]] = {
            "calm": (1.0, 1.0),
            "trending": (0.9, 0.9),
            "volatile": (1.3, 0.6),
            "crisis": (1.5, 0.3),
        }
        lookup = character_multipliers or defaults
        edge_mult, kelly_scale = lookup.get(character, (1.0, 1.0))

        adj_edge = max(1, round(base_min_edge_cents * edge_mult))
        adj_kelly = max(0.01, base_kelly_cap * kelly_scale)
        return adj_edge, adj_kelly

    def adjust_from_state(
        self,
        base_min_edge_cents: int,
        base_kelly_cap: float,
        state: RegimeState | None,
    ) -> tuple[int, float]:
        """Overlay HMM + macro/credit/VIX-COR regime gating.

        First applies the standard HMM adjust(), then multiplicatively
        reduces Kelly for crisis conditions from other detectors:
          - macro_regime == 3 (crisis) → Kelly × 0.5
          - credit_regime == 2 (risk_off) → Kelly × 0.7
          - vix_cor_quadrant == 3 (panic) → Kelly × 0.3

        Finally, if the state carries a ``character`` field (from the 2D
        VIX × correlation character classifier), applies character-based
        edge + Kelly multipliers on top.

        These reductions compound, so a crisis + risk-off + panic
        scenario applies 0.5 × 0.7 × 0.3 = 0.105 multiplier.

        Args:
            base_min_edge_cents: Base min edge in cents.
            base_kelly_cap: Base Kelly fraction cap.
            state: Composite RegimeState, or None for fallback.

        Returns:
            (adjusted_min_edge_cents, adjusted_kelly_cap)
        """
        if state is None:
            return self.adjust(base_min_edge_cents, base_kelly_cap, None)

        # Start with HMM-based adjustment
        min_edge, kelly = self.adjust(
            base_min_edge_cents,
            base_kelly_cap,
            state.hmm_regime,
        )

        # Overlay macro regime
        if state.macro_regime == 3:
            kelly *= 0.5

        # Overlay credit regime
        if state.credit_regime == 2:
            kelly *= 0.7

        # Overlay VIX × COR panic
        if state.vix_cor_quadrant == 3:
            kelly *= 0.3

        # Overlay recession probability (v8: defensive when recession risk high)
        recession_prob = getattr(state, "recession_prob", None)
        if recession_prob is not None and recession_prob >= 0.40:
            kelly *= 0.5  # Halve exposure when recession probability is high
        elif recession_prob is not None and recession_prob >= 0.25:
            kelly *= 0.75  # Reduce exposure when recession risk is elevated

        # Overlay character-based adjustment if present
        character = getattr(state, "character", None)
        if character is not None:
            min_edge, kelly = self.adjust_for_character(min_edge, kelly, character)

        return min_edge, max(0.01, kelly)
