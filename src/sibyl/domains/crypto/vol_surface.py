"""SVI volatility surface fitting for crypto options.

Fits the Stochastic Volatility Inspired (SVI) parameterization
(Gatheral 2004) to Deribit options chain data and extracts features
for the ML prediction pipeline.

SVI total variance formula:
    w(k) = a + b * (rho * (k - m) + sqrt((k - m)**2 + sigma**2))

where k = ln(strike / spot) (log-moneyness), w = iv**2 * tte (total variance).

References:
    - Gatheral, J. (2004). "A parsimonious arbitrage-free implied
      volatility parameterization with application to the valuation
      of volatility derivatives."
    - Gatheral, J. & Jacquier, A. (2014). "Arbitrage-Free SVI
      Volatility Surfaces." Quantitative Finance 14(1), 59-71.

Usage:
    from sibyl.domains.crypto.vol_surface import VolSurfaceFitter, VolPoint

    points = [VolPoint(strike=s, tte_years=t, iv=iv, log_moneyness=ln(s/spot)) ...]
    fitter = VolSurfaceFitter()
    params = fitter.fit(points, spot=60000.0)
    if params is not None:
        features = fitter.extract_features(params)
        vol = fitter.interpolate_vol(params, log_moneyness=0.05, tte=0.1)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize

logger = logging.getLogger(__name__)


@dataclass
class VolPoint:
    """A single implied volatility observation on the surface."""

    strike: float
    tte_years: float
    iv: float
    log_moneyness: float  # ln(strike / spot)


@dataclass
class SVIParams:
    """SVI parameterization of the implied variance smile.

    The total variance at log-moneyness k is:
        w(k) = a + b * (rho * (k - m) + sqrt((k - m)**2 + sigma**2))

    Attributes:
        a: Overall variance level (vertical shift).
        b: Slope of the wings (controls how fast variance grows).
        rho: Rotation / skew direction, -1 < rho < 1.
        m: Log-moneyness of minimum variance.
        sigma: Smile width, sigma > 0.
    """

    a: float
    b: float
    rho: float
    m: float
    sigma: float


# Feature keys produced by extract_features()
VOL_SURFACE_FEATURE_NAMES: list[str] = [
    "vol_surface_atm_level",
    "vol_surface_skew",
    "vol_surface_curvature",
    "vol_surface_min_variance_moneyness",
    "vol_surface_smile_width",
]


def _svi_total_variance(k: float | np.ndarray, params: SVIParams) -> float | np.ndarray:
    """Evaluate SVI total variance w(k) at log-moneyness k."""
    diff = k - params.m
    return params.a + params.b * (
        params.rho * diff + np.sqrt(diff**2 + params.sigma**2)
    )


class VolSurfaceFitter:
    """Fit SVI parameterization to options IV data and extract features."""

    MIN_STRIKES = 5  # 5 SVI params need >= 5 data points

    def fit(self, options: list[VolPoint], spot: float) -> SVIParams | None:
        """Fit SVI parameters to observed implied volatilities.

        Args:
            options: List of VolPoint observations (strike, tte, iv, log_moneyness).
            spot: Current spot price (used for computing log-moneyness if needed).

        Returns:
            Fitted SVIParams, or None if insufficient data or convergence failure.
        """
        # Filter invalid points
        valid = [
            p for p in options
            if (
                math.isfinite(p.iv)
                and p.iv > 0
                and math.isfinite(p.log_moneyness)
                and p.tte_years > 0
                and math.isfinite(p.tte_years)
            )
        ]

        if len(valid) < self.MIN_STRIKES:
            return None

        # Extract arrays
        k = np.array([p.log_moneyness for p in valid])
        w_obs = np.array([p.iv**2 * p.tte_years for p in valid])

        # Check for degenerate data (all same moneyness)
        if np.std(k) < 1e-12:
            return None

        # Initial guess from data statistics
        a0 = max(float(np.mean(w_obs)), 1e-6)
        b0 = max(float(np.std(w_obs)) / max(float(np.std(k)), 1e-6), 1e-6)
        rho0 = 0.0
        m0 = float(np.mean(k))
        sigma0 = max(float(np.std(k)), 1e-4)

        x0 = np.array([a0, b0, rho0, m0, sigma0])

        # Bounds: a > 0, b > 0, -0.999 < rho < 0.999, m free, sigma > 0
        bounds = [
            (1e-8, None),       # a
            (1e-8, None),       # b
            (-0.999, 0.999),    # rho
            (None, None),       # m
            (1e-8, None),       # sigma
        ]

        def objective(x: np.ndarray) -> float:
            a, b, rho, m, sigma = x
            p = SVIParams(a=a, b=b, rho=rho, m=m, sigma=sigma)
            w_model = _svi_total_variance(k, p)
            return float(np.sum((w_obs - w_model) ** 2))

        try:
            result = minimize(
                objective,
                x0,
                method="L-BFGS-B",
                bounds=bounds,
                options={"maxiter": 1000, "ftol": 1e-12},
            )
        except Exception:
            logger.debug("SVI optimization raised exception", exc_info=True)
            return None

        if not result.success:
            logger.debug("SVI optimization did not converge: %s", result.message)
            return None

        a, b, rho, m, sigma = result.x
        return SVIParams(
            a=float(a),
            b=float(b),
            rho=float(rho),
            m=float(m),
            sigma=float(sigma),
        )

    def interpolate_vol(
        self, params: SVIParams, log_moneyness: float, tte: float,
    ) -> float:
        """Interpolate implied volatility at arbitrary (k, tte).

        Evaluates the SVI formula at log_moneyness k and converts
        total variance back to implied vol: iv = sqrt(w / tte).

        Args:
            params: Fitted SVI parameters.
            log_moneyness: ln(strike / spot).
            tte: Time to expiry in years (must be > 0).

        Returns:
            Implied volatility (annualized).

        Raises:
            ValueError: If tte <= 0.
        """
        if tte <= 0:
            raise ValueError("tte must be positive for vol interpolation")

        w = _svi_total_variance(log_moneyness, params)
        # Guard against negative total variance (numerical edge case)
        w = max(float(w), 0.0)
        return math.sqrt(w / tte)

    def extract_features(self, params: SVIParams | None) -> dict[str, float]:
        """Extract 5 ML features from fitted SVI parameters.

        Features:
            vol_surface_atm_level: ATM total variance (SVI evaluated at k=0).
            vol_surface_skew: b * rho (skew slope; negative = downside fear).
            vol_surface_curvature: b * sqrt(1 - rho^2) (smile convexity).
            vol_surface_min_variance_moneyness: m (log-moneyness of min variance).
            vol_surface_smile_width: sigma (controls smile width).

        Args:
            params: Fitted SVIParams, or None if fit was unavailable.

        Returns:
            Dict of 5 features. All NaN if params is None.
        """
        if params is None:
            return {name: float("nan") for name in VOL_SURFACE_FEATURE_NAMES}

        # ATM total variance: evaluate SVI at k=0
        atm_level = float(_svi_total_variance(0.0, params))

        return {
            "vol_surface_atm_level": atm_level,
            "vol_surface_skew": params.b * params.rho,
            "vol_surface_curvature": params.b * math.sqrt(1.0 - params.rho**2),
            "vol_surface_min_variance_moneyness": params.m,
            "vol_surface_smile_width": params.sigma,
        }
