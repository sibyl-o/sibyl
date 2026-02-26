"""Realized volatility measures and jump detection.

Barndorff-Nielsen & Shephard (2004) bipower variation.
Barndorff-Nielsen et al. (2008) realized kernels (Parzen weight).

Features:
    realized_vol:      sqrt(sum(r_i^2))
    realized_kernel:   Flat-top Parzen kernel estimator
    bipower_var:       mu_1^{-2} * sum(|r_i|*|r_{i-1}|) (jump-robust)
    jump_ratio:        (RV - BV) / RV (positive when jumps present)
    jump_detected:     1.0 if jump_ratio significant at 99%, else 0.0
"""

from __future__ import annotations

import math

import numpy as np

_BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}

# E[|Z|] where Z ~ N(0,1)
_MU_1 = math.sqrt(2.0 / math.pi)

# Theta for jump test: pi^2/4 + pi - 5
_THETA = math.pi**2 / 4.0 + math.pi - 5.0


def _parzen_weight(x: float) -> float:
    """Parzen kernel weight function for realized kernel."""
    ax = abs(x)
    if ax <= 0.5:
        return 1.0 - 6.0 * ax**2 + 6.0 * ax**3
    if ax <= 1.0:
        return 2.0 * (1.0 - ax) ** 3
    return 0.0


class RealizedMeasuresExtractor:
    """Compute realized volatility, kernel, bipower variation, and jump detection."""

    def __init__(self, *, interval: str = "1d") -> None:
        self._interval = interval
        self._bpd = _BARS_PER_DAY.get(interval, 1)

    def _bars(self, days: int) -> int:
        return max(1, days * self._bpd)

    def feature_names(self) -> list[str]:
        return [
            "realized_vol",
            "realized_kernel",
            "bipower_var",
            "jump_ratio",
            "jump_detected",
        ]

    def extract(self, close: np.ndarray) -> dict[str, float]:
        """Compute 5 realized measures from close prices.

        Args:
            close: 1-D array of close prices, oldest-first.

        Returns:
            Dict with 5 features. NaN when insufficient data.
        """
        nan = float("nan")
        out: dict[str, float] = {k: nan for k in self.feature_names()}

        window = max(self._bars(1), 4)  # At least 4 bars (3 returns for bipower)
        if len(close) < window + 1:
            return out

        c = close[-(window + 1) :]
        log_c = np.log(np.maximum(c, 1e-20))
        r = np.diff(log_c)  # (window,)
        n = len(r)
        if n < 3:
            return out

        # --- Realized Volatility ---
        rv = float(np.sum(r**2))
        out["realized_vol"] = math.sqrt(rv)

        # --- Realized Kernel (Parzen) ---
        bandwidth = max(1, int(math.ceil(n ** (2.0 / 3.0))))
        gamma_0 = float(np.sum(r**2))
        rk = gamma_0
        for h in range(1, bandwidth + 1):
            gamma_h = float(np.sum(r[h:] * r[:-h]))
            w = _parzen_weight(h / (bandwidth + 1))
            rk += 2.0 * w * gamma_h
        out["realized_kernel"] = math.sqrt(max(rk, 0.0))

        # --- Bipower Variation ---
        abs_r = np.abs(r)
        bv = (_MU_1 ** (-2)) * float(np.sum(abs_r[1:] * abs_r[:-1])) * (n / (n - 1))
        out["bipower_var"] = bv

        # --- Jump Ratio ---
        if rv > 1e-20:
            jump_ratio = max(0.0, (rv - bv) / rv)
        else:
            jump_ratio = 0.0
        out["jump_ratio"] = jump_ratio

        # --- Jump Detection (Z-test at 99%) ---
        rq = (n / 3.0) * float(np.sum(r**4))
        var_jump = max(0.0, _THETA * rq)
        if var_jump > 1e-30:
            z_stat = (rv - bv) / math.sqrt(var_jump)
            out["jump_detected"] = 1.0 if z_stat > 2.326 else 0.0  # 99% one-sided
        else:
            out["jump_detected"] = 0.0

        return out
