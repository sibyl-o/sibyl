"""Parametric distribution pricing for economics bracket contracts.

Instead of producing a single binary P(Y=1) for each bracket, this module
fits a parametric distribution to the indicator's predictive estimate and
then prices ANY bracket via CDF.  This is the key upgrade — one model
prices all brackets for a given indicator + release date.

Distributions:
    - CPI YoY%:      Normal(μ, σ)  — μ from nowcast, σ from historical forecast error
    - GDP QoQ%:      Normal(μ, σ)  — μ from GDPNow, σ from revision history
    - Payrolls (K):  Normal(μ, σ)  — heavier tails (payrolls are noisy)
    - Rate cuts:     Poisson(λ)    — count data (0, 1, 2, ... cuts)

Usage:
    model = DistributionModel()
    model.set_estimate("CPI", mu=3.2, sigma=0.15)
    p = model.price_bracket("CPI", lower=3.0, upper=3.5)  # P(3.0 < CPI < 3.5)
    p_above = model.price_above("CPI", 3.5)               # P(CPI > 3.5)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class IndicatorDistribution:
    """Parametric distribution for a single indicator."""

    indicator: str  # CPI, GDP, PAYROLLS, RATE_CUTS
    mu: float  # Location (mean estimate)
    sigma: float  # Scale (uncertainty / forecast error std)
    dist_type: str = "normal"  # "normal" or "poisson"

    def __post_init__(self) -> None:
        if self.sigma <= 0 and self.dist_type == "normal":
            self.sigma = _DEFAULT_SIGMA.get(self.indicator, 0.5)


# Historical forecast error standard deviations from BLS/BEA data.
# These calibrate the width of the predictive distribution.
_DEFAULT_SIGMA: dict[str, float] = {
    "CPI": 0.12,  # CPI YoY% — typical forecast miss ~12bp
    "GDP": 1.0,  # GDP QoQ% annualized — typical miss ~100bp
    "PAYROLLS": 80.0,  # NFP thousands — typical miss ~80K
    "RATE_CUTS": 0.8,  # Rate cut count — wide uncertainty
    "UNEMPLOYMENT": 0.12,  # Unemployment rate — ~12bp typical miss
    "PCE": 0.10,  # PCE YoY% — ~10bp typical miss
    "RETAIL": 0.40,  # Retail sales MoM% — ~40bp typical miss
}

# The quantity each indicator's distribution is parameterized in (see the module
# docstring and ``set_estimate_from_features``: CPI is centred on a YoY nowcast or
# ``prior_cpi_yoy``). ``EconomicsPredictionModel`` refuses a contract whose series
# settles on a different unit. Same vocabulary as
# ``bayesian_expert.INDICATOR_TARGET_UNIT``.
TARGET_UNIT: dict[str, str] = {
    "CPI": "cpi_yoy_pct",
    "GDP": "gdp_qoq_saar_pct",
    "PAYROLLS": "payrolls_mom_change_k",
}

# Default location estimates when no nowcast/consensus is available.
# These are conservative — roughly the long-run average.
_DEFAULT_MU: dict[str, float] = {
    "CPI": 2.5,
    "GDP": 2.0,
    "PAYROLLS": 175.0,
    "RATE_CUTS": 2.0,
    "UNEMPLOYMENT": 4.0,
    "PCE": 2.3,
    "RETAIL": 0.3,
}


def _normal_cdf(x: float, mu: float, sigma: float) -> float:
    """Standard normal CDF via math.erfc (no scipy dependency)."""
    if sigma <= 0:
        return 1.0 if x >= mu else 0.0
    return 0.5 * math.erfc(-(x - mu) / (sigma * math.sqrt(2)))


def _poisson_cdf(k: int, lam: float) -> float:
    """Poisson CDF: P(X ≤ k) for X ~ Poisson(λ).

    Uses the recursive relationship to avoid overflow for large k.
    """
    if lam <= 0:
        return 1.0 if k >= 0 else 0.0
    if k < 0:
        return 0.0

    # P(X ≤ k) = Σ_{i=0}^{k} e^{-λ} λ^i / i!
    total = 0.0
    term = math.exp(-lam)
    for i in range(k + 1):
        total += term
        if i < k:
            term *= lam / (i + 1)
    return min(total, 1.0)


class DistributionModel:
    """Parametric distribution pricing engine for economics brackets.

    Maintains per-indicator distributions and prices arbitrary brackets.
    """

    def __init__(self) -> None:
        self._distributions: dict[str, IndicatorDistribution] = {}

    def set_estimate(
        self,
        indicator: str,
        mu: float,
        sigma: float | None = None,
        dist_type: str | None = None,
    ) -> None:
        """Set the predictive distribution for an indicator.

        Parameters
        ----------
        indicator:
            One of CPI, GDP, PAYROLLS, RATE_CUTS, etc.
        mu:
            Point estimate (mean of the distribution).
        sigma:
            Uncertainty (std dev). If None, uses historical default.
        dist_type:
            "normal" or "poisson". Defaults to "poisson" for RATE_CUTS,
            "normal" for everything else.
        """
        if sigma is None:
            sigma = _DEFAULT_SIGMA.get(indicator, 0.5)
        if dist_type is None:
            dist_type = "poisson" if indicator == "RATE_CUTS" else "normal"

        self._distributions[indicator] = IndicatorDistribution(
            indicator=indicator,
            mu=mu,
            sigma=sigma,
            dist_type=dist_type,
        )

    def set_estimate_from_features(
        self,
        indicator: str,
        features: dict[str, float],
    ) -> None:
        """Derive μ from feature data (nowcasts, prior actuals, consensus).

        Heuristic priority:
        1. Nowcast estimate (most informative)
        2. Consensus estimate
        3. Prior actual + momentum
        4. Default
        """
        mu = _DEFAULT_MU.get(indicator, 0.0)
        sigma = _DEFAULT_SIGMA.get(indicator, 0.5)

        if indicator == "CPI":
            # Priority: cpinow → consensus → prior_cpi_yoy
            cpinow = features.get("cpinow_estimate", float("nan"))
            if not math.isnan(cpinow):
                mu = cpinow
                sigma *= 0.7  # Nowcast reduces uncertainty
            else:
                consensus = features.get("consensus_estimate", float("nan"))
                if not math.isnan(consensus):
                    mu = consensus
                    sigma *= 0.8
                else:
                    prior = features.get("prior_cpi_yoy", float("nan"))
                    if not math.isnan(prior):
                        mu = prior

        elif indicator == "GDP":
            gdpnow = features.get("gdpnow_estimate", float("nan"))
            if not math.isnan(gdpnow):
                mu = gdpnow
                sigma *= 0.6  # GDPNow is very accurate
            else:
                consensus = features.get("consensus_estimate", float("nan"))
                if not math.isnan(consensus):
                    mu = consensus
                    sigma *= 0.8
                else:
                    prior = features.get("prior_gdp_qoq", float("nan"))
                    if not math.isnan(prior):
                        mu = prior

        elif indicator == "PAYROLLS":
            consensus = features.get("consensus_estimate", float("nan"))
            if not math.isnan(consensus):
                mu = consensus
                sigma *= 0.9  # Payrolls still noisy even with consensus
            else:
                prior = features.get("prior_payrolls_k", float("nan"))
                if not math.isnan(prior):
                    mu = prior

        elif indicator == "RATE_CUTS":
            # For Poisson: μ = λ (expected count)
            fedwatch = features.get("fedwatch_year_end_cuts", float("nan"))
            if not math.isnan(fedwatch):
                mu = max(0.0, fedwatch)
            else:
                consensus = features.get("consensus_estimate", float("nan"))
                if not math.isnan(consensus):
                    mu = max(0.0, consensus)

        self.set_estimate(indicator, mu, sigma)

    def price_above(self, indicator: str, threshold: float) -> float:
        """P(X > threshold) for the indicator's distribution."""
        dist = self._get_or_default(indicator)
        if dist.dist_type == "poisson":
            # P(X > k) = 1 - P(X ≤ k)
            p = 1.0 - _poisson_cdf(int(threshold), dist.mu)
        else:
            p = 1.0 - _normal_cdf(threshold, dist.mu, dist.sigma)
        if math.isnan(p):
            # Degenerate parameters (e.g. sigma<=0) make the CDF NaN. Without
            # this guard the clamp chain min(0.99, nan) returned 0.99 — a
            # maximally-CONFIDENT price from garbage. 0.5 is the honest
            # uninformative fallback, and it must never be silent (the 50¢-
            # placeholder lesson): log the degenerate params loudly.
            logger.warning(
                "price_above(%s, %s) is NaN (mu=%s sigma=%s type=%s) — "
                "falling back to uninformative 0.5",
                indicator,
                threshold,
                dist.mu,
                dist.sigma,
                dist.dist_type,
            )
            p = 0.5
        return max(0.01, min(0.99, p))

    def price_below(self, indicator: str, threshold: float) -> float:
        """P(X ≤ threshold) for the indicator's distribution."""
        p = 1.0 - self.price_above(indicator, threshold)
        if math.isnan(p):
            p = 0.5
        return max(0.01, min(0.99, p))

    def price_bracket(
        self,
        indicator: str,
        lower: float,
        upper: float,
    ) -> float:
        """P(lower < X ≤ upper) for the indicator's distribution."""
        dist = self._get_or_default(indicator)
        if dist.dist_type == "poisson":
            p = _poisson_cdf(int(upper), dist.mu) - _poisson_cdf(int(lower), dist.mu)
        else:
            p = _normal_cdf(upper, dist.mu, dist.sigma) - _normal_cdf(lower, dist.mu, dist.sigma)
        if math.isnan(p):
            # Pre-existing fallback, previously SILENT — same never-silent rule
            # as price_above (panel review of #1790).
            logger.warning(
                "price_bracket(%s, %s, %s) is NaN (mu=%s sigma=%s type=%s) — "
                "falling back to uninformative 0.5",
                indicator,
                lower,
                upper,
                dist.mu,
                dist.sigma,
                dist.dist_type,
            )
            p = 0.5
        return max(0.01, min(0.99, p))

    def get_confidence(self, indicator: str) -> float:
        """Confidence from distribution width: narrow σ → high confidence."""
        dist = self._get_or_default(indicator)
        default_sigma = _DEFAULT_SIGMA.get(indicator, 0.5)
        if default_sigma <= 0:
            return 0.5
        # Confidence is inversely proportional to sigma / default_sigma
        ratio = dist.sigma / default_sigma
        if not math.isfinite(ratio) or ratio <= 0:
            # The min(0.85, nan) clamp bug price_above fixes exists here too
            # (panel review of #1790, OpenAI): a NaN sigma flowed to MAXIMUM
            # confidence 0.85 — so a price already rescued to 0.5 could ship
            # with full conviction into sizing. Degenerate params get the
            # FLOOR confidence, loudly.
            logger.warning(
                "get_confidence(%s): non-finite sigma ratio (sigma=%s, default=%s) — "
                "returning floor confidence 0.15",
                indicator,
                dist.sigma,
                default_sigma,
            )
            return 0.15
        # ratio < 1 → we have better info → higher confidence
        # ratio = 1 → default uncertainty → moderate confidence
        # ratio > 1 → extra uncertainty → lower confidence
        confidence = max(0.15, min(0.85, 0.65 / ratio))
        return confidence

    def get_distribution(self, indicator: str) -> IndicatorDistribution | None:
        """Get the current distribution for an indicator."""
        return self._distributions.get(indicator)

    def _get_or_default(self, indicator: str) -> IndicatorDistribution:
        """Get distribution, creating a default if not set."""
        if indicator not in self._distributions:
            mu = _DEFAULT_MU.get(indicator, 0.0)
            sigma = _DEFAULT_SIGMA.get(indicator, 0.5)
            dist_type = "poisson" if indicator == "RATE_CUTS" else "normal"
            self._distributions[indicator] = IndicatorDistribution(
                indicator=indicator,
                mu=mu,
                sigma=sigma,
                dist_type=dist_type,
            )
        return self._distributions[indicator]
