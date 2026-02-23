"""Distributionally Robust Kelly sizing via Wasserstein ambiguity set.

For binary prediction market contracts, the L1 Wasserstein ball around
Bernoulli(p) with radius epsilon gives worst-case probability
p_worst = max(0, p - epsilon).  Standard bounded Kelly is then applied
to p_worst.

This replaces ad-hoc kelly_fraction_cap with principled per-signal sizing:
- Tight radius (confident model) -> approaches full Kelly
- Wide radius (uncertain model) -> conservative sizing -> zero

Radius estimation:
1. Venn-ABERS interval width: epsilon = (p_upper - p_lower) / 2
2. Ensemble disagreement: epsilon = 2 * ensemble_std
3. Domain-specific default (crypto 0.03, NFL 0.08)

Reference: Sun & Zou (2025), JUSTC.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class WassersteinKellyConfig:
    """Configuration for Wasserstein-robust Kelly sizing."""

    enabled: bool = False
    default_radius: float = 0.05
    min_radius: float = 0.01
    std_multiplier: float = 2.0


def wasserstein_kelly(p: float, c: float, radius: float) -> float:
    """DRO-Kelly fraction for a binary prediction market contract.

    Computes worst-case Kelly under L1 Wasserstein ball of given radius
    around the estimated probability p.

    Args:
        p: Estimated win probability.
        c: Market-implied probability (price_cents / 100).
        radius: Wasserstein ball radius (uncertainty measure).

    Returns:
        Kelly fraction in [0, 1]. Zero when worst-case has no edge.
    """
    p_worst = max(1e-6, min(1 - 1e-6, p - radius))
    c = max(1e-6, min(1 - 1e-6, c))

    if p_worst <= c:
        return 0.0

    kl = p_worst * math.log(p_worst / c) + (1 - p_worst) * math.log(
        (1 - p_worst) / (1 - c)
    )
    normalizer = -math.log(c)

    if normalizer < 1e-9:
        return 0.0
    return max(0.0, kl / normalizer)


def estimate_radius(
    *,
    prob_lower: float | None = None,
    prob_upper: float | None = None,
    ensemble_std: float | None = None,
    default_radius: float = 0.05,
    min_radius: float = 0.01,
    std_multiplier: float = 2.0,
    hmm_regime: float | int | None = None,
    regime_multipliers: dict[int, float] | None = None,
) -> float:
    """Estimate Wasserstein radius from available uncertainty signals.

    Priority: Venn-ABERS interval > ensemble std > default.

    When *regime_multipliers* is provided, the radius is scaled by the
    multiplier for the current HMM regime (0=bull, 1=neutral, 2=bear).
    Typical usage: ``{0: 0.7, 1: 1.0, 2: 1.5}`` — tighter in bull
    (more aggressive), wider in bear (more conservative).
    """
    radius: float | None = None

    if prob_lower is not None and prob_upper is not None:
        radius = (prob_upper - prob_lower) / 2.0
    elif ensemble_std is not None:
        radius = std_multiplier * ensemble_std

    if radius is None:
        radius = default_radius

    # Apply regime-dependent scaling
    if (
        regime_multipliers is not None
        and hmm_regime is not None
        and not (isinstance(hmm_regime, float) and hmm_regime != hmm_regime)
    ):
        regime_int = int(hmm_regime)
        if regime_int in regime_multipliers:
            radius *= regime_multipliers[regime_int]

    return max(radius, min_radius)
