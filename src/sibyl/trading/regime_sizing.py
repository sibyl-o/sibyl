"""Regime-conditional sleeve sizing — Phase I of risk management.

When realized vol is high (VIX > 25 typically), tactical strategies
face higher tail risk per unit of expected return. Across all three
research agents the consensus was to halve the sleeve size in those
regimes rather than trying to trade through them.

This module centralizes the multiplier so funding_harvest +
put_write + any future tactical strategy share one contract.

Usage::

    from sibyl.trading.regime_sizing import size_multiplier

    mult = size_multiplier(vix=22.0)   # 1.0 (normal)
    mult = size_multiplier(vix=28.0)   # 0.5 (elevated)
    mult = size_multiplier(vix=40.0)   # 0.0 (hard stop)

    # In an orchestrator:
    target_notional = raw_target * size_multiplier(vix=current_vix)
"""

from __future__ import annotations


# Thresholds are codified here so they're identical across strategies.
# Matches OpenAI o3's explicit ranking + Gemini's conservative advice:
# normal → full size, elevated → half, stressed → zero (stand down).
VIX_ELEVATED = 25.0
VIX_STRESSED = 35.0

ELEVATED_MULTIPLIER = 0.5
STRESSED_MULTIPLIER = 0.0


def size_multiplier(vix: float) -> float:
    """Return the notional-size multiplier for the current VIX regime.

    - vix < 25    → 1.0 (full tactical sleeve sizing)
    - 25 ≤ vix < 35 → 0.5 (halve size; elevated vol, fatter left tail)
    - vix ≥ 35    → 0.0 (stand down; stressed regime, vol selling = bad idea)
    """
    if vix >= VIX_STRESSED:
        return STRESSED_MULTIPLIER
    if vix >= VIX_ELEVATED:
        return ELEVATED_MULTIPLIER
    return 1.0


def regime_label(vix: float) -> str:
    """Human-readable regime tag — for Slack posts + dashboard."""
    if vix < 14.0:
        return "complacent"
    if vix < VIX_ELEVATED:
        return "normal"
    if vix < VIX_STRESSED:
        return "elevated"
    return "stressed"
