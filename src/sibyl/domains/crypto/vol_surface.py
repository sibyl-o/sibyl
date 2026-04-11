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

# Additional features from eSSVI surface fitting
ESSVI_FEATURE_NAMES: list[str] = [
    "vol_surface_term_slope",
    "vol_surface_power_law_gamma",
    "vol_surface_vol_of_vol",
]


@dataclass
class ESSVIParams:
    """Extended SSVI (eSSVI) surface parameterization (Hendriks & Martini 2019).

    Total variance across the surface:
        w(k, θ) = θ/2 · (1 + ρ·φ(θ)·k + √((φ(θ)·k + ρ)² + (1 - ρ²)))

    where φ(θ) = η / (θ^γ · (1+θ)^(1-γ)) is the power-law smile decay,
    and θ is ATM total variance for the slice.

    Attributes:
        eta: Vol-of-vol — overall smile magnitude.
        rho: Skew direction, -1 < rho < 1.
        gamma: Term structure power — how fast smile decays with tenor.
    """

    eta: float
    rho: float
    gamma: float


def _svi_total_variance(k: float | np.ndarray, params: SVIParams) -> float | np.ndarray:
    """Evaluate SVI total variance w(k) at log-moneyness k."""
    diff = k - params.m
    return params.a + params.b * (params.rho * diff + np.sqrt(diff**2 + params.sigma**2))


def _check_butterfly_arbitrage(
    params: SVIParams,
    k_points: np.ndarray | None = None,
) -> bool:
    """Check Gatheral-Jacquier (2014) butterfly no-arbitrage condition.

    For SVI total variance w(k), the density is non-negative iff:

        g(k) = (1 - k*w'/(2*w))^2 - (w'^2/4)*(1/w + 1/4) + w''/2 >= 0

    at all log-moneyness points k.

    Args:
        params: Fitted SVI parameters.
        k_points: Grid of log-moneyness points to test. Defaults to 50
            points in [-2, 2].

    Returns:
        True if no butterfly arbitrage violation found (surface is valid).
    """
    if k_points is None:
        k_points = np.linspace(-2.0, 2.0, 50)

    a, b, rho, m, sigma = params.a, params.b, params.rho, params.m, params.sigma

    diff = k_points - m
    r = np.sqrt(diff**2 + sigma**2)

    # w(k)
    w = a + b * (rho * diff + r)

    # w'(k) = b * (rho + diff / r)
    w_prime = b * (rho + diff / r)

    # w''(k) = b * sigma^2 / r^3
    w_double_prime = b * sigma**2 / r**3

    # Skip points where w <= 0 (already degenerate)
    valid = w > 1e-15
    if not np.any(valid):
        return False

    w_v = w[valid]
    wp_v = w_prime[valid]
    wpp_v = w_double_prime[valid]
    k_v = k_points[valid]

    # g(k) = (1 - k*w'/(2*w))^2 - (w'^2/4)*(1/w + 1/4) + w''/2
    term1 = (1.0 - k_v * wp_v / (2.0 * w_v)) ** 2
    term2 = (wp_v**2 / 4.0) * (1.0 / w_v + 0.25)
    term3 = wpp_v / 2.0

    g = term1 - term2 + term3

    return bool(np.all(g >= -1e-10))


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
            p
            for p in options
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
            (1e-8, None),  # a
            (1e-8, None),  # b
            (-0.999, 0.999),  # rho
            (None, None),  # m
            (1e-8, None),  # sigma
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
        fitted = SVIParams(
            a=float(a),
            b=float(b),
            rho=float(rho),
            m=float(m),
            sigma=float(sigma),
        )

        # Butterfly arbitrage check (Gatheral & Jacquier 2014)
        if not _check_butterfly_arbitrage(fitted):
            logger.warning("SVI fit rejected: butterfly arbitrage violation detected")
            return None

        return fitted

    def interpolate_vol(
        self,
        params: SVIParams,
        log_moneyness: float,
        tte: float,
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


# ──────────────────────────────────────────────────────────────────
# eSSVI (extended SSVI) — Hendriks & Martini 2019
# ──────────────────────────────────────────────────────────────────


def _essvi_phi(theta: float, eta: float, gamma: float) -> float:
    """Power-law smile decay: φ(θ) = η / (θ^γ · (1+θ)^(1-γ)).

    Controls how the smile amplitude decays with ATM total variance θ.
    """
    if theta <= 0:
        return 0.0
    return eta / (theta**gamma * (1.0 + theta) ** (1.0 - gamma))  # type: ignore[no-any-return]


def _essvi_total_variance(
    k: float | np.ndarray,
    theta: float,
    params: ESSVIParams,
) -> float | np.ndarray:
    """Evaluate eSSVI total variance w(k, θ) at log-moneyness k.

    w(k, θ) = θ/2 · (1 + ρ·φ(θ)·k + √((φ(θ)·k + ρ)² + (1 - ρ²)))
    """
    phi = _essvi_phi(theta, params.eta, params.gamma)
    pk = phi * k
    return (theta / 2.0) * (
        1.0 + params.rho * pk + np.sqrt((pk + params.rho) ** 2 + (1.0 - params.rho**2))
    )


def _check_essvi_butterfly_arbitrage(
    params: ESSVIParams,
    theta: float,
    k_points: np.ndarray | None = None,
) -> bool:
    """Check butterfly no-arbitrage for a single eSSVI slice at given θ.

    Computes the Gatheral-Jacquier g(k) condition using analytical
    derivatives of the eSSVI total variance formula.

    Args:
        params: Fitted eSSVI parameters.
        theta: ATM total variance for this expiry slice.
        k_points: Grid of log-moneyness points to test.

    Returns:
        True if no butterfly arbitrage violation found.
    """
    if theta <= 0:
        return False
    if k_points is None:
        k_points = np.linspace(-2.0, 2.0, 50)

    phi = _essvi_phi(theta, params.eta, params.gamma)
    rho = params.rho

    pk = phi * k_points
    inner = (pk + rho) ** 2 + (1.0 - rho**2)
    sqrt_inner = np.sqrt(inner)

    # w(k) = θ/2 · (1 + ρ·φ·k + √((φ·k + ρ)² + (1 - ρ²)))
    w = (theta / 2.0) * (1.0 + rho * pk + sqrt_inner)

    # w'(k) = θ/2 · (ρ·φ + φ·(φ·k + ρ) / √inner)
    w_prime = (theta / 2.0) * phi * (rho + (pk + rho) / sqrt_inner)

    # w''(k) = θ/2 · φ² · (1 - ρ²) / inner^(3/2)
    w_double_prime = (theta / 2.0) * phi**2 * (1.0 - rho**2) / inner**1.5

    valid = w > 1e-15
    if not np.any(valid):
        return False

    w_v = w[valid]
    wp_v = w_prime[valid]
    wpp_v = w_double_prime[valid]
    k_v = k_points[valid]

    term1 = (1.0 - k_v * wp_v / (2.0 * w_v)) ** 2
    term2 = (wp_v**2 / 4.0) * (1.0 / w_v + 0.25)
    term3 = wpp_v / 2.0

    g = term1 - term2 + term3
    return bool(np.all(g >= -1e-10))


class ESSVIFitter:
    """Fit eSSVI surface parameterization across multiple expiry slices.

    Requires ≥2 distinct expiry slices (each with ≥3 strikes). Fits 3 global
    parameters (η, ρ, γ) by minimizing total variance residuals across all
    slices simultaneously.

    References:
        Hendriks, S. & Martini, C. (2019). "Extended SSVI Volatility Surfaces."
    """

    MIN_SLICES = 2
    MIN_STRIKES_PER_SLICE = 3

    def fit(
        self,
        options: list[VolPoint],
        spot: float,
    ) -> ESSVIParams | None:
        """Fit eSSVI parameters across expiry slices.

        Groups options by tte_years, computes per-slice ATM total variance θ,
        then optimizes (η, ρ, γ) globally.

        Returns:
            Fitted ESSVIParams, or None if insufficient data.
        """
        if not options or spot <= 0:
            return None

        # Group by tte (discretize to avoid floating point grouping issues)
        slices: dict[float, list[VolPoint]] = {}
        for p in options:
            if not (math.isfinite(p.iv) and p.iv > 0 and p.tte_years > 0):
                continue
            # Round tte to 4 decimal places for grouping
            tte_key = round(p.tte_years, 4)
            slices.setdefault(tte_key, []).append(p)

        # Filter slices with enough strikes
        valid_slices = {
            tte: pts for tte, pts in slices.items() if len(pts) >= self.MIN_STRIKES_PER_SLICE
        }

        if len(valid_slices) < self.MIN_SLICES:
            return None

        # Compute per-slice ATM total variance θ (interpolated at k=0)
        slice_data: list[tuple[float, np.ndarray, np.ndarray]] = []
        for tte, pts in sorted(valid_slices.items()):
            ks = np.array([p.log_moneyness for p in pts])
            ws = np.array([p.iv**2 * p.tte_years for p in pts])

            # ATM total variance: linear interpolation at k=0
            sorted_idx = np.argsort(ks)
            ks_sorted = ks[sorted_idx]
            ws_sorted = ws[sorted_idx]
            theta = float(np.interp(0.0, ks_sorted, ws_sorted))
            if theta <= 0:
                theta = float(np.mean(ws))
            if theta <= 0:
                continue

            slice_data.append((theta, ks, ws))

        if len(slice_data) < self.MIN_SLICES:
            return None

        # Optimize (eta, rho, gamma)
        x0 = np.array([1.0, -0.3, 0.5])  # eta, rho, gamma
        bounds = [
            (0.01, 10.0),  # eta
            (-0.999, 0.999),  # rho
            (0.01, 0.99),  # gamma
        ]

        def objective(x: np.ndarray) -> float:
            eta, rho, gamma = x
            p = ESSVIParams(eta=eta, rho=rho, gamma=gamma)
            total_err = 0.0
            for theta, ks, ws_obs in slice_data:
                ws_model = _essvi_total_variance(ks, theta, p)
                total_err += float(np.sum((ws_obs - ws_model) ** 2))
            return total_err

        try:
            result = minimize(
                objective,
                x0,
                method="L-BFGS-B",
                bounds=bounds,
                options={"maxiter": 500, "ftol": 1e-12},
            )
        except Exception:
            logger.debug("eSSVI optimization raised exception", exc_info=True)
            return None

        if not result.success:
            logger.debug("eSSVI optimization did not converge: %s", result.message)
            # Still use the result if per-point RMSE is small enough
            n_points = sum(len(ks) for _, ks, _ in slice_data)
            rmse = math.sqrt(result.fun / max(n_points, 1))
            if rmse > 0.05:  # 5% total-variance RMSE threshold
                return None

        eta, rho, gamma = result.x
        fitted = ESSVIParams(
            eta=float(eta),
            rho=float(rho),
            gamma=float(gamma),
        )

        # Butterfly arbitrage check per slice (Gatheral & Jacquier 2014)
        for theta, _ks, _ws in slice_data:
            if not _check_essvi_butterfly_arbitrage(fitted, theta):
                logger.warning(
                    "eSSVI fit rejected: butterfly arbitrage violation at theta=%.4f",
                    theta,
                )
                return None

        return fitted

    def extract_features(self, params: ESSVIParams | None) -> dict[str, float]:
        """Extract 3 ML features from fitted eSSVI parameters.

        Features:
            vol_surface_term_slope: dATM/dT approximation from φ decay.
            vol_surface_power_law_gamma: γ — term structure power.
            vol_surface_vol_of_vol: η — overall smile magnitude.

        Returns:
            Dict of 3 features. All NaN if params is None.
        """
        if params is None:
            return {name: float("nan") for name in ESSVI_FEATURE_NAMES}

        # Term slope: derivative of φ at θ=0.1 (short-term) vs θ=0.5 (medium)
        # Positive slope = term structure is increasing (contango-like)
        phi_short = _essvi_phi(0.1, params.eta, params.gamma)
        phi_medium = _essvi_phi(0.5, params.eta, params.gamma)
        term_slope = phi_medium - phi_short  # negative = smile decays faster

        return {
            "vol_surface_term_slope": term_slope,
            "vol_surface_power_law_gamma": params.gamma,
            "vol_surface_vol_of_vol": params.eta,
        }
