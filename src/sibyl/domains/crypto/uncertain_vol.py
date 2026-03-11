"""Uncertain Volatility Model — Avellaneda-Lyons-Levy (1995) BSB bounds.

Solves the Black-Scholes-Barenblatt PDE to compute worst-case option price
bounds under volatility uncertainty.  Given a volatility range [σ_low, σ_high],
the model yields tight upper and lower price bounds that are model-free within
the specified range.

The key PDE:
    ∂V/∂t + ½ σ²(Γ) S² ∂²V/∂S² = rV

where σ(Γ) = σ_high if Γ > 0 (long convexity),
      σ(Γ) = σ_low  if Γ < 0 (short convexity).

For the upper bound, the model selects σ_high when gamma > 0 (maximizes
option value via convexity).  For the lower bound, it selects σ_low.

Implementation: explicit finite difference on a log-spot grid with CFL-enforced
time stepping.

Reference:
    Avellaneda, M., Levy, A. & Parás, A. (1995). "Pricing and hedging
    derivative securities in markets with uncertain volatilities."
    Applied Mathematical Finance, 2(2), 73-88.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class UncertainVolConfig:
    """Configuration for the BSB uncertain volatility model."""

    sigma_low: float = 0.20
    sigma_high: float = 0.80
    n_steps: int = 100
    n_spots: int = 200


class UncertainVolModel:
    """Avellaneda-Lyons-Levy (1995) BSB worst-case price bounds.

    Solves the nonlinear BSB PDE via explicit finite differences on a
    log-spot grid.  At each grid point, vol is selected based on the
    sign of gamma (second derivative of value w.r.t. spot).
    """

    def __init__(self, config: UncertainVolConfig | None = None) -> None:
        self._config = config or UncertainVolConfig()

    def price_bounds(
        self,
        spot: float,
        strike: float,
        tau: float,
        rate: float,
        is_call: bool = True,
    ) -> tuple[float, float]:
        """Compute (lower_bound, upper_bound) option price via BSB PDE.

        Args:
            spot: Current spot price.
            strike: Option strike price.
            tau: Time to expiry in years.
            rate: Risk-free rate.
            is_call: True for call, False for put.

        Returns:
            (lower_bound, upper_bound) price tuple.
        """
        if spot <= 0 or strike <= 0 or tau <= 0:
            intrinsic = max(spot - strike, 0.0) if is_call else max(strike - spot, 0.0)
            return (intrinsic, intrinsic)

        cfg = self._config
        n_t = cfg.n_steps
        n_s = cfg.n_spots

        # Log-spot grid: x = ln(S), centered around ln(spot)
        x_center = math.log(spot)
        x_width = 4.0 * cfg.sigma_high * math.sqrt(tau)
        x_min = x_center - x_width
        x_max = x_center + x_width
        dx = (x_max - x_min) / n_s

        # CFL condition: dt <= dx² / σ_max²
        dt_max = dx * dx / (cfg.sigma_high * cfg.sigma_high)
        dt = min(tau / n_t, 0.9 * dt_max)
        n_t = max(n_t, int(math.ceil(tau / dt)))
        dt = tau / n_t

        # Initialize grids
        x_grid = [x_min + i * dx for i in range(n_s + 1)]
        s_grid = [math.exp(x) for x in x_grid]

        # Terminal condition: payoff at expiry
        if is_call:
            v_upper = [max(s - strike, 0.0) for s in s_grid]
            v_lower = [max(s - strike, 0.0) for s in s_grid]
        else:
            v_upper = [max(strike - s, 0.0) for s in s_grid]
            v_lower = [max(strike - s, 0.0) for s in s_grid]

        # Backward PDE solve
        sig_lo2 = cfg.sigma_low * cfg.sigma_low
        sig_hi2 = cfg.sigma_high * cfg.sigma_high

        for step in range(n_t):
            v_upper_new = list(v_upper)
            v_lower_new = list(v_lower)

            for i in range(1, n_s):
                # Gamma (second derivative in x-space)
                gamma_upper = (v_upper[i + 1] - 2.0 * v_upper[i] + v_upper[i - 1]) / (dx * dx)
                gamma_lower = (v_lower[i + 1] - 2.0 * v_lower[i] + v_lower[i - 1]) / (dx * dx)

                # For upper bound: use sigma_high when gamma > 0
                sig2_upper = sig_hi2 if gamma_upper >= 0 else sig_lo2
                # For lower bound: use sigma_low when gamma > 0
                sig2_lower = sig_lo2 if gamma_lower >= 0 else sig_hi2

                # PDE in x = ln(S):
                # dV/dt + 0.5*σ²*(d²V/dx² - dV/dx) + r*dV/dx - rV = 0
                dv_dx_upper = (v_upper[i + 1] - v_upper[i - 1]) / (2.0 * dx)
                dv_dx_lower = (v_lower[i + 1] - v_lower[i - 1]) / (2.0 * dx)

                drift_upper = (rate - 0.5 * sig2_upper) * dv_dx_upper
                drift_lower = (rate - 0.5 * sig2_lower) * dv_dx_lower

                diffusion_upper = 0.5 * sig2_upper * gamma_upper
                diffusion_lower = 0.5 * sig2_lower * gamma_lower

                v_upper_new[i] = v_upper[i] + dt * (
                    diffusion_upper + drift_upper - rate * v_upper[i]
                )
                v_lower_new[i] = v_lower[i] + dt * (
                    diffusion_lower + drift_lower - rate * v_lower[i]
                )

                # Floor at zero (option prices can't be negative)
                v_upper_new[i] = max(0.0, v_upper_new[i])
                v_lower_new[i] = max(0.0, v_lower_new[i])

            # Boundary conditions
            elapsed = (step + 1) * dt
            remaining = max(0.0, tau - elapsed)
            if is_call:
                v_upper_new[0] = 0.0
                v_lower_new[0] = 0.0
                v_upper_new[n_s] = max(0.0, s_grid[n_s] - strike * math.exp(-rate * remaining))
                v_lower_new[n_s] = max(0.0, s_grid[n_s] - strike * math.exp(-rate * remaining))
            else:
                v_upper_new[0] = strike * math.exp(-rate * remaining)
                v_lower_new[0] = strike * math.exp(-rate * remaining)
                v_upper_new[n_s] = 0.0
                v_lower_new[n_s] = 0.0

            v_upper = v_upper_new
            v_lower = v_lower_new

        # Interpolate at spot price
        idx = int((math.log(spot) - x_min) / dx)
        idx = max(0, min(idx, n_s - 1))

        # Linear interpolation
        x_spot = math.log(spot)
        x_lo = x_grid[idx]
        frac = (x_spot - x_lo) / dx if dx > 0 else 0.0
        frac = max(0.0, min(1.0, frac))

        upper = v_upper[idx] * (1.0 - frac) + v_upper[idx + 1] * frac
        lower = v_lower[idx] * (1.0 - frac) + v_lower[idx + 1] * frac

        # Ensure lower <= upper
        if lower > upper:
            lower, upper = upper, lower

        return (max(0.0, lower), max(0.0, upper))

    def worst_case_iv(
        self,
        spot: float,
        strike: float,
        tau: float,
        rate: float,
    ) -> tuple[float, float]:
        """Invert BSB price bounds to implied volatility range.

        Uses bisection on Black-Scholes formula to find the IV
        that produces each bound price.

        Args:
            spot: Current spot price.
            strike: Option strike price.
            tau: Time to expiry in years.
            rate: Risk-free rate.

        Returns:
            (lower_iv, upper_iv) implied volatility bounds.
        """
        lower_px, upper_px = self.price_bounds(spot, strike, tau, rate, is_call=True)

        def _bs_call(sigma: float) -> float:
            """Black-Scholes call price."""
            if sigma <= 0 or tau <= 0:
                return max(spot - strike * math.exp(-rate * tau), 0.0)
            d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * tau) / (
                sigma * math.sqrt(tau)
            )
            d2 = d1 - sigma * math.sqrt(tau)
            nd1 = 0.5 * math.erfc(-d1 / math.sqrt(2))
            nd2 = 0.5 * math.erfc(-d2 / math.sqrt(2))
            return spot * nd1 - strike * math.exp(-rate * tau) * nd2

        def _invert(target: float) -> float:
            """Bisect to find IV matching target price."""
            lo, hi = 0.001, 5.0
            for _ in range(100):
                mid = (lo + hi) / 2.0
                px = _bs_call(mid)
                if px < target:
                    lo = mid
                else:
                    hi = mid
            return (lo + hi) / 2.0

        lower_iv = _invert(lower_px)
        upper_iv = _invert(upper_px)

        if lower_iv > upper_iv:
            lower_iv, upper_iv = upper_iv, lower_iv

        return (lower_iv, upper_iv)
