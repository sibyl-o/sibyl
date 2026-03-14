"""VIX-damped Kelly criterion sizing.

Blends the standard Kelly fraction with a VIX-scaled damping factor.
When the VIX is elevated, the Kelly fraction is reduced to reflect
heightened systematic risk.  When the VIX is calm, the full Kelly
sizing is preserved.

The damping follows a linear interpolation between *vix_calm* and
*vix_panic* thresholds, clipped to [0.2, 1.0]:

    vix_scale = clip(1 - (vix - vix_calm) / (vix_panic - vix_calm), 0.2, 1.0)
    adjusted  = raw_kelly * vix_scale
    blended   = blend_weight * adjusted + (1 - blend_weight) * raw_kelly

The blending allows a partial hedge: even in panic, some fraction of
the raw Kelly is retained to avoid sitting out entirely.

References
----------
- Kelly, J.L. (1956). "A New Interpretation of Information Rate."
  *Bell System Technical Journal* 35(4):917-926.
- Whaley, R.E. (2000). "The Investor Fear Gauge."
  *Journal of Portfolio Management* 26(3):12-17.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class KellyVIXConfig:
    """Configuration for :class:`KellyVIXSizer`."""

    vix_calm: float = 15.0
    """VIX level below which no damping is applied."""

    vix_panic: float = 35.0
    """VIX level at which maximum damping is applied."""

    kelly_floor: float = 0.05
    """Minimum Kelly fraction regardless of VIX."""

    kelly_cap: float = 0.25
    """Maximum Kelly fraction."""

    blend_weight: float = 0.5
    """Weight between raw Kelly and VIX-adjusted Kelly."""


@dataclass
class KellyVIXResult:
    """Output of :meth:`KellyVIXSizer.compute`."""

    raw_kelly: float
    """Standard Kelly fraction before VIX adjustment."""

    vix_scale: float
    """Damping factor derived from VIX, in [0.2, 1.0]."""

    adjusted_kelly: float
    """Kelly fraction after VIX damping."""

    blended_kelly: float
    """Final blend of raw and adjusted Kelly fractions."""

    vix_level: float
    """Input VIX level."""

    regime: str
    """VIX regime classification: 'calm', 'elevated', or 'panic'."""


class KellyVIXSizer:
    """Kelly sizing with VIX-based damping.

    Combines the standard Kelly criterion with a VIX-derived scale
    factor that reduces position sizing during periods of elevated
    market fear.

    Parameters
    ----------
    config : KellyVIXConfig | None
        Tunables.  ``None`` uses sensible defaults.
    """

    def __init__(self, config: KellyVIXConfig | None = None) -> None:
        self._config = config or KellyVIXConfig()

    # -- Public interface ---------------------------------------------------

    def compute(
        self,
        edge: float,
        odds: float,
        vix_level: float,
    ) -> KellyVIXResult:
        """Full computation: Kelly fraction with VIX damping and blending.

        Parameters
        ----------
        edge : float
            Predicted edge (model_prob - market_prob), in [0, 1] range.
        odds : float
            Decimal odds for the bet (e.g. 2.0 for even money).
        vix_level : float
            Current VIX index level.

        Returns
        -------
        KellyVIXResult
            Contains raw, adjusted, and blended Kelly fractions, plus
            VIX diagnostics.
        """
        raw_kelly = self.compute_kelly(edge, odds)
        vix_scale = self.compute_vix_scale(vix_level)
        regime = self.classify_regime(vix_level)

        adjusted = raw_kelly * vix_scale

        # Apply floor to adjusted (but only if raw_kelly > 0)
        if raw_kelly > 0.0:
            adjusted = max(adjusted, self._config.kelly_floor)
            # Adjusted cannot exceed raw
            adjusted = min(adjusted, raw_kelly)

        # Blend: blend_weight * adjusted + (1 - blend_weight) * raw
        w = self._config.blend_weight
        blended = w * adjusted + (1.0 - w) * raw_kelly

        # Apply cap and floor to blended
        if raw_kelly > 0.0:
            blended = max(blended, self._config.kelly_floor)
            blended = min(blended, self._config.kelly_cap)

        logger.debug(
            "kelly_vix_computed",
            raw_kelly=raw_kelly,
            vix_scale=vix_scale,
            adjusted_kelly=adjusted,
            blended_kelly=blended,
            vix_level=vix_level,
            regime=regime,
        )

        return KellyVIXResult(
            raw_kelly=raw_kelly,
            vix_scale=vix_scale,
            adjusted_kelly=adjusted,
            blended_kelly=blended,
            vix_level=vix_level,
            regime=regime,
        )

    def compute_kelly(self, edge: float, odds: float) -> float:
        """Standard Kelly fraction: edge / (odds - 1), capped.

        For decimal odds the Kelly criterion is:

            f* = edge / (odds - 1)

        Negative or zero edge returns 0.  Odds <= 1 returns 0 (no
        profit possible).  Result is capped at ``kelly_cap``.
        """
        if edge <= 0.0 or odds <= 1.0:
            return 0.0
        raw = edge / (odds - 1.0)
        return min(raw, self._config.kelly_cap)

    def compute_vix_scale(self, vix_level: float) -> float:
        """Linear VIX damping factor, clipped to [0.2, 1.0].

        Returns 1.0 when VIX <= vix_calm (no damping), 0.2 when
        VIX >= vix_panic (maximum damping), and linearly interpolated
        between those thresholds.
        """
        calm = self._config.vix_calm
        panic = self._config.vix_panic

        if panic <= calm:
            # Degenerate config -- no damping
            return 1.0

        ratio = (vix_level - calm) / (panic - calm)
        scale = 1.0 - ratio
        return max(0.2, min(scale, 1.0))

    def classify_regime(self, vix_level: float) -> str:
        """Classify VIX into a regime label.

        Returns
        -------
        str
            ``'calm'`` if VIX < vix_calm, ``'panic'`` if VIX > vix_panic,
            ``'elevated'`` otherwise.
        """
        if vix_level < self._config.vix_calm:
            return "calm"
        if vix_level > self._config.vix_panic:
            return "panic"
        return "elevated"

    def extract_features(
        self,
        edge: float,
        odds: float,
        vix_level: float,
    ) -> dict[str, float]:
        """Return a flat feature dictionary for downstream consumers.

        Parameters
        ----------
        edge : float
            Predicted edge.
        odds : float
            Decimal odds.
        vix_level : float
            Current VIX level.

        Returns
        -------
        dict[str, float]
            Keys: ``raw_kelly``, ``vix_scale``, ``adjusted_kelly``,
            ``blended_kelly``, ``vix_level``, ``regime_calm``,
            ``regime_elevated``, ``regime_panic``.
        """
        result = self.compute(edge, odds, vix_level)
        regime = result.regime
        return {
            "raw_kelly": result.raw_kelly,
            "vix_scale": result.vix_scale,
            "adjusted_kelly": result.adjusted_kelly,
            "blended_kelly": result.blended_kelly,
            "vix_level": result.vix_level,
            "regime_calm": 1.0 if regime == "calm" else 0.0,
            "regime_elevated": 1.0 if regime == "elevated" else 0.0,
            "regime_panic": 1.0 if regime == "panic" else 0.0,
        }
