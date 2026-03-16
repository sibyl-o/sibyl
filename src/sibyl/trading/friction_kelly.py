"""Friction-aware Kelly sizing damper.

Adjusts Kelly fraction for real-world trading frictions: transaction costs,
bid-ask spread, fill probability, and market impact.

Damped Kelly = raw_kelly * spread_damper * fill_damper * cost_damper

Each damper is in (0, 1], where 1.0 = no friction.

Reference: friction-aware-regime-kelly-sizing [execution, P3].
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrictionKellyConfig:
    spread_enabled: bool = True
    spread_base_cents: float = 2.0
    spread_heavy_cents: float = 8.0
    spread_min_damper: float = 0.20
    fill_enabled: bool = True
    fill_certainty: float = 0.95
    fill_min_damper: float = 0.30
    cost_enabled: bool = True
    cost_base_cents: float = 2.0
    cost_heavy_cents: float = 8.0
    cost_min_damper: float = 0.30
    impact_enabled: bool = False
    impact_bps_per_lot: float = 5.0
    impact_heavy_bps: float = 25.0
    min_composite_damper: float = 0.05


@dataclass(frozen=True)
class FrictionDampResult:
    raw_kelly: float
    damped_kelly: float
    spread_damper: float
    fill_damper: float
    cost_damper: float
    impact_damper: float
    composite_damper: float
    reason: str


class FrictionKellyDamper:
    def __init__(self, config: FrictionKellyConfig | None = None) -> None:
        self._config = config or FrictionKellyConfig()

    @property
    def config(self) -> FrictionKellyConfig:
        return self._config

    def damp(
        self,
        raw_kelly: float,
        *,
        spread_cents: float | None = None,
        fill_probability: float | None = None,
        cost_cents: float | None = None,
        impact_bps: float | None = None,
    ) -> FrictionDampResult:
        cfg = self._config
        spread_d = self._spread_damper(spread_cents) if cfg.spread_enabled else 1.0
        fill_d = self._fill_damper(fill_probability) if cfg.fill_enabled else 1.0
        cost_d = self._cost_damper(cost_cents) if cfg.cost_enabled else 1.0
        impact_d = self._impact_damper(impact_bps) if cfg.impact_enabled else 1.0

        composite = spread_d * fill_d * cost_d * impact_d
        composite = max(composite, cfg.min_composite_damper)
        damped = raw_kelly * composite

        parts: list[str] = []
        if spread_d < 1.0:
            parts.append(f"spread={spread_d:.2f}")
        if fill_d < 1.0:
            parts.append(f"fill={fill_d:.2f}")
        if cost_d < 1.0:
            parts.append(f"cost={cost_d:.2f}")
        if impact_d < 1.0:
            parts.append(f"impact={impact_d:.2f}")
        reason = ", ".join(parts) if parts else "no friction"

        return FrictionDampResult(
            raw_kelly=raw_kelly,
            damped_kelly=round(damped, 6),
            spread_damper=round(spread_d, 4),
            fill_damper=round(fill_d, 4),
            cost_damper=round(cost_d, 4),
            impact_damper=round(impact_d, 4),
            composite_damper=round(composite, 4),
            reason=reason,
        )

    def _spread_damper(self, spread_cents: float | None) -> float:
        if spread_cents is None:
            return 1.0
        cfg = self._config
        if spread_cents <= cfg.spread_base_cents:
            return 1.0
        if spread_cents >= cfg.spread_heavy_cents:
            return cfg.spread_min_damper
        span = cfg.spread_heavy_cents - cfg.spread_base_cents
        frac = (spread_cents - cfg.spread_base_cents) / span
        return max(cfg.spread_min_damper, 1.0 - frac * (1.0 - cfg.spread_min_damper))

    def _fill_damper(self, fill_probability: float | None) -> float:
        if fill_probability is None:
            return 1.0
        cfg = self._config
        if fill_probability >= cfg.fill_certainty:
            return 1.0
        if fill_probability <= 0.0:
            return cfg.fill_min_damper
        return max(cfg.fill_min_damper, fill_probability / cfg.fill_certainty)

    def _cost_damper(self, cost_cents: float | None) -> float:
        if cost_cents is None:
            return 1.0
        cfg = self._config
        if cost_cents <= cfg.cost_base_cents:
            return 1.0
        if cost_cents >= cfg.cost_heavy_cents:
            return cfg.cost_min_damper
        frac = (cost_cents - cfg.cost_base_cents) / (cfg.cost_heavy_cents - cfg.cost_base_cents)
        return max(cfg.cost_min_damper, 1.0 - frac * (1.0 - cfg.cost_min_damper))

    def _impact_damper(self, impact_bps: float | None) -> float:
        if impact_bps is None:
            return 1.0
        cfg = self._config
        if impact_bps <= cfg.impact_bps_per_lot:
            return 1.0
        if impact_bps >= cfg.impact_heavy_bps:
            return 0.20
        span = cfg.impact_heavy_bps - cfg.impact_bps_per_lot
        frac = (impact_bps - cfg.impact_bps_per_lot) / span
        return max(0.20, 1.0 - frac * 0.80)
