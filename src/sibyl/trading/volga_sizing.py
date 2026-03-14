"""Volga-based VRP position sizing from SVI volatility surfaces.

Computes the *volga* (second derivative of implied volatility with respect
to log-moneyness) at the ATM strike from a Stochastic Volatility Inspired
(SVI) parameterisation.  High volga implies elevated vol-of-vol, which
signals unstable variance-risk-premium (VRP) harvesting conditions.
The :class:`VolgaSizer` scales position size downward when volga is large,
protecting VRP strategies from blow-ups during vol-of-vol spikes.

The SVI parameterisation follows Gatheral (2006):

    w(k) = a + b * (rho * (k - m) + sqrt((k - m)^2 + sigma^2))

where *w* is total implied variance and *k* is log-moneyness.

References
----------
- Gatheral, J. (2006). *The Volatility Surface: A Practitioner's Guide.*
  Wiley Finance.
- Gatheral, J. & Jacquier, A. (2014). "Arbitrage-free SVI volatility
  surfaces." *Quantitative Finance* 14(1):59-71.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VolgaSizingConfig:
    """Tunables for :class:`VolgaSizer`.

    Attributes
    ----------
    volga_scale : float
        Sensitivity multiplier applied to the normalised volga when
        computing the damping factor.
    max_position_pct : float
        Maximum position size as a fraction of bankroll (upper bound).
    min_position_pct : float
        Minimum position size as a fraction of bankroll (lower bound /
        floor for damping).
    vol_of_vol_threshold : float
        Volga magnitude at which the damping factor reaches its maximum
        reduction (before the floor clamp).
    epsilon : float
        Step size for the central-difference numerical derivative.
    """

    volga_scale: float = 1.0
    max_position_pct: float = 0.05
    min_position_pct: float = 0.005
    vol_of_vol_threshold: float = 0.5
    epsilon: float = 1e-6


# ---------------------------------------------------------------------------
# SVI parameter container
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SVIParams:
    """Raw SVI parameter set.

    Attributes
    ----------
    a : float
        Vertical shift (overall variance level).
    b : float
        Slope (controls the wings).
    rho : float
        Rotation / skew parameter, in (-1, 1).
    m : float
        Horizontal shift (puts the vertex at *k = m*).
    sigma : float
        ATM curvature; controls the smoothness of the vertex.
    """

    a: float
    b: float
    rho: float
    m: float
    sigma: float


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------


@dataclass
class VolgaSizingResult:
    """Output of :meth:`VolgaSizer.compute`.

    Attributes
    ----------
    volga : float
        Second derivative of implied vol w.r.t. log-moneyness at ATM.
    vol_of_vol : float
        Normalised magnitude of volga (absolute value).
    base_size : float
        Input base position size before adjustment.
    adjusted_size : float
        Position size after volga damping.
    damping_factor : float
        Multiplicative factor in (0, 1] applied to ``base_size``.
    svi_vol_atm : float
        ATM implied volatility from the SVI surface.
    """

    volga: float
    vol_of_vol: float
    base_size: float
    adjusted_size: float
    damping_factor: float
    svi_vol_atm: float


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class VolgaSizer:
    """Scale VRP position size using SVI volga (vol-of-vol proxy).

    High volga indicates the vol surface is highly curved at ATM, which
    proxies elevated vol-of-vol.  During such regimes, variance risk
    premium harvesting is riskier and position sizes should be reduced.

    Parameters
    ----------
    config : VolgaSizingConfig | None
        Tunables.  ``None`` uses sensible defaults.

    References
    ----------
    Gatheral, J. (2006). *The Volatility Surface: A Practitioner's Guide.*
    Wiley Finance.  Chapter 3 (SVI parameterisation).
    """

    def __init__(self, config: VolgaSizingConfig | None = None) -> None:
        self._config = config or VolgaSizingConfig()

    # -- Public interface ---------------------------------------------------

    def compute(
        self,
        svi_params: SVIParams,
        base_size: float,
    ) -> VolgaSizingResult:
        """Compute volga-adjusted position size.

        Parameters
        ----------
        svi_params : SVIParams
            SVI surface parameters.
        base_size : float
            Desired position size *before* volga adjustment.

        Returns
        -------
        VolgaSizingResult
            Adjusted sizing with diagnostic fields.
        """
        if base_size <= 0.0:
            atm_vol = self.compute_svi_vol(svi_params, 0.0)
            return VolgaSizingResult(
                volga=0.0,
                vol_of_vol=0.0,
                base_size=base_size,
                adjusted_size=0.0,
                damping_factor=1.0,
                svi_vol_atm=atm_vol,
            )

        atm_vol = self.compute_svi_vol(svi_params, 0.0)
        volga = self.compute_volga(svi_params, k=0.0)
        vol_of_vol = abs(volga)
        damping = self._compute_damping(volga)
        adjusted = base_size * damping

        # Clamp to configured bounds — only enforce min when base_size
        # is at or above min_position_pct (avoid inflating tiny positions).
        if base_size >= self._config.min_position_pct:
            adjusted = max(adjusted, self._config.min_position_pct)
        adjusted = min(adjusted, self._config.max_position_pct)

        logger.debug(
            "volga_sizing",
            volga=volga,
            vol_of_vol=vol_of_vol,
            damping=damping,
            base_size=base_size,
            adjusted_size=adjusted,
        )

        return VolgaSizingResult(
            volga=volga,
            vol_of_vol=vol_of_vol,
            base_size=base_size,
            adjusted_size=adjusted,
            damping_factor=damping,
            svi_vol_atm=atm_vol,
        )

    def compute_svi_vol(self, svi_params: SVIParams, k: float) -> float:
        """Implied volatility from the SVI parameterisation.

        Computes total variance via

            w(k) = a + b * (rho * (k - m) + sqrt((k - m)^2 + sigma^2))

        and returns ``sqrt(w(k))``.

        Parameters
        ----------
        svi_params : SVIParams
            SVI surface parameters.
        k : float
            Log-moneyness (k = ln(K/F)).

        Returns
        -------
        float
            Implied volatility (annualised).  Returns 0.0 if the total
            variance is non-positive (degenerate surface).
        """
        sigma = max(svi_params.sigma, 1e-12)  # Guard against zero
        diff = k - svi_params.m
        w = svi_params.a + svi_params.b * (
            svi_params.rho * diff + math.sqrt(diff * diff + sigma * sigma)
        )
        if w <= 0.0:
            return 0.0
        return math.sqrt(w)

    def compute_volga(
        self,
        svi_params: SVIParams,
        k: float = 0.0,
    ) -> float:
        """Numerical second derivative of implied vol w.r.t. log-moneyness.

        Uses the central-difference approximation:

            f''(k) ≈ (f(k+h) - 2*f(k) + f(k-h)) / h^2

        Parameters
        ----------
        svi_params : SVIParams
            SVI surface parameters.
        k : float
            Log-moneyness at which to evaluate.

        Returns
        -------
        float
            Estimated volga (d^2 sigma / dk^2).
        """
        h = self._config.epsilon
        vol_plus = self.compute_svi_vol(svi_params, k + h)
        vol_mid = self.compute_svi_vol(svi_params, k)
        vol_minus = self.compute_svi_vol(svi_params, k - h)
        return (vol_plus - 2.0 * vol_mid + vol_minus) / (h * h)

    def extract_features(
        self,
        svi_params: SVIParams,
        base_size: float,
    ) -> dict[str, float]:
        """Flat feature dictionary for downstream ML pipelines.

        Parameters
        ----------
        svi_params : SVIParams
            SVI surface parameters.
        base_size : float
            Desired base position size.

        Returns
        -------
        dict[str, float]
            Keys: ``volga``, ``vol_of_vol``, ``base_size``,
            ``adjusted_size``, ``damping_factor``, ``svi_vol_atm``.
        """
        result = self.compute(svi_params, base_size)
        return {
            "volga": result.volga,
            "vol_of_vol": result.vol_of_vol,
            "base_size": result.base_size,
            "adjusted_size": result.adjusted_size,
            "damping_factor": result.damping_factor,
            "svi_vol_atm": result.svi_vol_atm,
        }

    # -- Internal -----------------------------------------------------------

    def _compute_damping(self, volga: float) -> float:
        """Damping factor from volga magnitude.

        Returns a value in ``[min_position_pct / max_position_pct, 1.0]``.
        Higher absolute volga yields a smaller (more conservative) factor.

            damping = max(floor, 1 - volga_scale * |volga| / threshold)

        Parameters
        ----------
        volga : float
            Second derivative of implied vol.

        Returns
        -------
        float
            Multiplicative damping factor.
        """
        cfg = self._config
        floor = cfg.min_position_pct / cfg.max_position_pct
        raw = 1.0 - cfg.volga_scale * abs(volga) / cfg.vol_of_vol_threshold
        return max(floor, min(raw, 1.0))
