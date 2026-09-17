"""Economics Bayesian expert — 2-regime switching model.

Supports two model types:
1. **Logistic** (v1): Each regime has logistic regression coefficients.
   P(Y=1) = Σ_k P(regime=k) * sigmoid(X @ β_k)
2. **Distributional** (v2): Each regime predicts (μ, σ) for the indicator value.
   μ = Σ_k P(regime=k) * (X @ β_mu_k + α_mu_k)
   σ = Σ_k P(regime=k) * exp(X @ β_sigma_k + α_sigma_k)

The distributional model can price ANY bracket via CDF, replacing the
binary logistic approach for bracket contracts.

Online updating via on_observation() adjusts regime probabilities using
softmax re-weighting after each FRED release, without re-running MCMC.

Usage:
    expert = EconomicsBayesianExpert.load("models/economics_bayesian_v1/bayesian")
    prob = expert.predict_single(features, feature_names)

    # Distributional (v2):
    mu, sigma = expert.predict_distribution(features, feature_names)
    bracket_prob = expert.predict_bracket(features, feature_names, lower=3.0, upper=3.5)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import (
    BayesianExpert,
    NonFinitePredictionError,
    _sigmoid,
)

logger = logging.getLogger(__name__)

# Number of regimes in the HMM (hawkish + dovish)
_N_REGIMES = 2


class ImplausibleForecastError(ValueError):
    """The emitted location (``mu``) fell outside its indicator's plausible range.

    Subclasses ``ValueError`` so the established caller idiom
    (``except ValueError`` / ``except Exception`` → fall back to the rule-based
    estimator) keeps working unchanged, exactly like
    :class:`~sibyl.learning.bayesian_expert.MissingFeatureError`.
    """


# ── Per-indicator plausibility bounds on the emitted location (mu) ──────────
#
# WHY THIS EXISTS. ``bayesian/export_posterior_{gdp,payrolls,cpi}.R`` fits Stan
# on STANDARDIZED inputs and then un-standardizes for raw-scale Python
# inference: ``beta_raw = beta_std / sd_x`` and
# ``alpha_raw = alpha_std - Σ beta_std · mean_x / sd_x``. That is arithmetically
# correct and operationally fragile — a low-variance LEVEL feature acquires an
# enormous raw coefficient which the intercept then almost exactly cancels. The
# shipped GDP artifact (``models/economics_bayesian_v3/bayesian/per_indicator/
# gdp``) is the worst case:
#
#     intercept  -200.16
#     ism_pmi      +2.13  x  IPMAN (2017=100) ~ 100  =  +213.04
#
# so the forecast is the few-percentage-point RESIDUE of two ~200pp terms. One
# index point of IPMAN moves the annualized GDP forecast by 2.13pp and a couple
# of points drive ``P(GDP > 2.0)`` into the 0.99 clamp. PAYROLLS has the same
# shape at today's levels (``ism_pmi`` ~ +9,484K against ``mfg_employment``
# ~ -9,856K). That conditioning is why ONE missing feature was catastrophic
# rather than merely bad.
#
# The real fix is a retrain that SERVES standardized features; it needs
# R/Stan + FRED + the DB and is out of scope here. Until then these bounds stop
# an ill-conditioned artifact from PRICING CONTRACTS on a number that is not a
# forecast: outside its range the expert raises
# :class:`ImplausibleForecastError` and
# ``EconomicsPredictionModel.predict_full`` abstains to the rule-based
# estimator with a logged reason.
#
# THEY ARE BOUNDS ON THE MODEL, NOT ON THE ECONOMY. Each range is the realized
# record of the exact series the artifact is fit against, rounded outward — wide
# enough that no ordinary print is suppressed, narrow enough to sit far below
# the individual coefficient magnitudes above.
#
# THE 2020Q2 TRADE-OFF, stated explicitly because the bound makes a choice. US
# real GDP printed about -28% annualized in 2020Q2 and about +34% in 2020Q3;
# ±10.0 would ABSTAIN on both. That is the deliberate direction:
#   1. Abstaining is not "no price". ``EconomicsPredictionModel._predict_gdp``
#      and the ``DistributionModel`` path still price the contract, off
#      ``gdpnow_estimate`` / consensus — inputs that in a genuine collapse
#      actually move. What is dropped is only the ill-conditioned linear
#      artifact's opinion.
#   2. A linear model fit on Great-Moderation data has no evidential basis for a
#      -28% forecast. If it emits one, the cancellation blowing up is far more
#      likely than genuine foresight — and the failure it demonstrably produces
#      is a confident 0.99 on a bracket.
#   3. The abstention is LOUD, never silent: the error names the indicator, the
#      offending mu and the bound, and the model logs a WARNING naming the
#      fallback. In a real 2020Q2 the operator sees
#      "GDP mu=-28.4 outside [-10.0, +10.0]" — itself the correct alarm — and
#      widening a named constant is a one-line reviewable change.
# The opposite error, pricing at 0.99 off a broken model, costs capital and is
# invisible until settlement.

#: GDP — real GDP quarter-over-quarter SEASONALLY-ADJUSTED ANNUAL RATE, in
#: PERCENT. That is exactly the outcome ``train_economics_gdp.R`` fits
#: ("y = real GDP QoQ annualized growth (%) from GDPC1 first-differences").
#:
#: Evidence: the realized GDPC1 QoQ-SAAR record from 1984 (the Great-Moderation
#: break) through 2025, EXCLUDING the two pandemic quarters, spans about
#: [-8.5% (2008Q4), +7.5% (2003Q3 / 2021Q4)]. Rounded outward to ±10.0 that
#: leaves >= 1.5pp of headroom on both sides. For scale, the artifact's own
#: residual sigma is 2.17pp, so ±10.0 is about ±3.7 sigma around the long-run
#: +2.0% central estimate in ``distribution_model._DEFAULT_MU``.
_GDP_QOQ_SAAR_PCT_RANGE: tuple[float, float] = (-10.0, 10.0)

#: PAYROLLS — monthly change in total nonfarm payrolls, in THOUSANDS. That is
#: the outcome ``train_economics_payrolls.R`` fits ("y = monthly payrolls change
#: (thousands), from PAYEMS first-differences").
#:
#: Evidence: the realized PAYEMS month-over-month change from 1984 through 2025,
#: excluding the 2020-21 pandemic collapse/rebound, spans about
#: [-800K (Mar 2009), +714K (Feb 2022)]. Rounded outward to ±1,000K, which also
#: admits the two largest non-pandemic outliers on record (Sep 1983 +1,114K is
#: just outside; Jul 2021 +1,091K is pandemic-rebound). For scale the artifact's
#: residual sigma is 233K and ``distribution_model`` carries +175K +/- 80K as the
#: independently-calibrated central estimate, so ±1,000K is far outside any real
#: forecast — and an order of magnitude INSIDE the ±9,500K single-term
#: magnitudes the un-standardized coefficients carry.
_PAYROLLS_MONTHLY_CHANGE_K_RANGE: tuple[float, float] = (-1000.0, 1000.0)

#: CPI — headline CPI year-over-year, in PERCENT. That is the outcome
#: ``train_economics_cpi.R`` fits ("y = CPI YoY% (from CPIAUCSL)").
#:
#: Evidence: the realized CPIAUCSL YoY record. ASYMMETRIC because the series is:
#: deflation is rare and shallow (the postwar trough is about -2.1%, Jul 2009)
#: while inflation is not bounded on the same scale (the postwar peak is about
#: +14.8%, Mar 1980; the recent peak +9.1%, Jun 2022). -5.0 leaves ~3pp below the
#: deepest deflation ever printed and +20.0 leaves ~5pp above the 1980 peak. For
#: scale the artifact's residual sigma is 0.39pp.
_CPI_YOY_PCT_RANGE: tuple[float, float] = (-5.0, 20.0)

#: ``indicator -> (mu_min, mu_max)``, INCLUSIVE. Only the three indicators that
#: actually have a fitted distributional artifact appear: a range is a
#: units-specific empirical claim, and inventing one for an indicator with no
#: artifact would be the guesswork this guard exists to replace. An expert whose
#: indicator is absent (notably the GLOBAL 2-regime expert, whose artifact
#: declares none) is deliberately UNBOUNDED — silently applying GDP's percent
#: range to a payrolls-scaled model would abstain on every prediction.
INDICATOR_MU_PLAUSIBLE_RANGE: dict[str, tuple[float, float]] = {
    "GDP": _GDP_QOQ_SAAR_PCT_RANGE,
    "PAYROLLS": _PAYROLLS_MONTHLY_CHANGE_K_RANGE,
    "CPI": _CPI_YOY_PCT_RANGE,
}


def _clamp_prob(p: float, lo: float, hi: float, *, what: str) -> float:
    """Clamp a probability to [lo, hi], failing closed on NaN/inf.

    A bare ``max(lo, min(hi, p))`` is unsafe: in CPython every NaN comparison
    is False, so ``min(hi, NaN)`` keeps ``hi`` and the whole expression
    collapses to ``hi``. A starved feature vector therefore did not surface as
    a NaN somebody could notice — it surfaced as a 99%-confident YES.

    This is reachable in production: the daily FRED ingest returns ``[]`` on
    HTTP error, so a series is simply absent from the macro dict, the extractor
    emits ``float("nan")`` for it, and the NaN reaches this clamp.

    Raises:
        NonFinitePredictionError: if *p* is NaN or infinite.
    """
    if not math.isfinite(p):
        raise NonFinitePredictionError(
            f"{what} evaluated to {p!r} — refusing to clamp a non-finite "
            f"probability into [{lo}, {hi}] (a bare min/max clamp would have "
            f"returned {hi}, i.e. maximum confidence, from starved features)."
        )
    return max(lo, min(hi, p))


class EconomicsBayesianExpert(BayesianExpert):
    """2-regime switching Bayesian expert for economics.

    Parameters
    ----------
    regime_coef_draws:
        Per-regime coefficient draws: list of (n_draws, n_features) arrays.
    regime_intercept_draws:
        Per-regime intercept draws: list of (n_draws,) arrays.
    transition_matrix:
        (n_regimes, n_regimes) regime transition probability matrix.
    regime_probs:
        Current regime probability vector (updated online).
    """

    # Artifact directory this expert was loaded from (set by ``load``), so online
    # updates can persist evolved posteriors back. Read via the ``model_dir`` property.
    _loaded_from: Path | None = None

    # Economics features are unstandardized LEVELS (unemployment rate ~4.1,
    # payrolls ~119K, DXY ~100), so the base class's 0.0-for-absent default is
    # not a neutral imputation — it deletes the coefficient's contribution
    # outright. Fail closed on schema drift instead; EconomicsPredictionModel
    # already catches the exception and falls back to the rule-based estimator.
    _require_declared_features = True

    def __init__(
        self,
        *,
        regime_coef_draws: list[np.ndarray] | None = None,
        regime_intercept_draws: list[np.ndarray] | None = None,
        transition_matrix: np.ndarray | None = None,
        regime_probs: np.ndarray | None = None,
        # Distributional model (v2) parameters
        regime_sigma_coef_draws: list[np.ndarray] | None = None,
        regime_sigma_intercept_draws: list[np.ndarray] | None = None,
        is_distributional: bool = False,
        indicator: str = "",
        target_contract: str = "",
        training_provenance: str = "",
        training_release_hashes: list[str] | None = None,
        feature_vintage: str = "",
        fit_before: str = "",
        trained_through: str = "",
        training_input_sha256: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        #: Which macro indicator this expert forecasts (``GDP`` / ``PAYROLLS`` /
        #: ``CPI``), upper-cased; ``""`` for the global 2-regime expert. Selects
        #: this expert's entry in :data:`INDICATOR_MU_PLAUSIBLE_RANGE` — without
        #: it the units of ``mu`` are unknown and no bound can be applied.
        self.indicator = (indicator or "").strip().upper()
        self.target_contract = target_contract
        self.training_provenance = training_provenance
        self.training_release_hashes = list(training_release_hashes or [])
        self.feature_vintage = feature_vintage
        self.fit_before = fit_before
        self.trained_through = trained_through
        self.training_input_sha256 = training_input_sha256
        self._regime_coef_draws = regime_coef_draws or []
        self._regime_intercept_draws = regime_intercept_draws or []
        self._transition_matrix = transition_matrix
        self._regime_probs = (
            regime_probs if regime_probs is not None else np.ones(_N_REGIMES) / _N_REGIMES
        )
        self._observation_count = 0
        # Distributional model fields
        self._regime_sigma_coef_draws = regime_sigma_coef_draws or []
        self._regime_sigma_intercept_draws = regime_sigma_intercept_draws or []
        self._is_distributional = is_distributional
        self._sigma_constant: bool | float = False

    @property
    def is_fitted(self) -> bool:
        """True if regime-specific posterior draws are loaded."""
        return (
            len(self._regime_coef_draws) == _N_REGIMES
            and len(self._regime_intercept_draws) == _N_REGIMES
            and self._regime_coef_draws[0] is not None
        )

    @property
    def regime_probs(self) -> np.ndarray:
        return self._regime_probs.copy()

    @property
    def regime_names(self) -> list[str]:
        return ["hawkish", "dovish"]

    def get_regime_state(self) -> dict[str, Any]:
        """Public accessor for current regime state.

        Returns dict with hawkish/dovish probabilities, dominant regime label,
        and observation count (for cross-domain signal consumers).
        """
        probs = self._regime_probs
        return {
            "hawkish_prob": float(probs[0]),
            "dovish_prob": float(probs[1]),
            "regime": "hawkish" if probs[0] > probs[1] else "dovish",
            "observation_count": self._observation_count,
        }

    def predict_single(self, features: dict[str, float], feature_names: list[str]) -> float:
        """Regime-marginalized prediction.

        P(Y=1) = Σ_k P(regime=k) * E[sigmoid(X @ β_k)]
        """
        if not self.is_fitted:
            raise ValueError("EconomicsBayesianExpert has not been loaded")

        X = self._build_feature_vector(features)

        # Compute per-regime mean probabilities
        regime_probs_pred = np.zeros(_N_REGIMES)
        for k in range(_N_REGIMES):
            logits = self._regime_coef_draws[k] @ X + self._regime_intercept_draws[k]
            regime_probs_pred[k] = float(np.mean(_sigmoid(logits)))

        # Marginalize over regimes
        prob = float(self._regime_probs @ regime_probs_pred)
        return _clamp_prob(prob, 0.01, 0.99, what="predict_single probability")

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Batch regime-marginalized prediction."""
        if not self.is_fitted:
            raise ValueError("EconomicsBayesianExpert has not been loaded")
        X = np.asarray(X, dtype=np.float64)
        n_samples = X.shape[0]
        result = np.zeros(n_samples)

        for k in range(_N_REGIMES):
            # (n_samples, n_draws)
            logits = X @ self._regime_coef_draws[k].T + self._regime_intercept_draws[k]
            regime_mean = np.mean(_sigmoid(logits), axis=1)
            result += self._regime_probs[k] * regime_mean

        # np.clip propagates NaN rather than laundering it (unlike the scalar
        # min/max clamp), but a NaN row still must not reach a caller that
        # would clamp or threshold it later. Fail closed on the whole batch.
        if not np.all(np.isfinite(result)):
            n_bad = int((~np.isfinite(result)).sum())
            raise NonFinitePredictionError(
                f"predict_proba produced {n_bad}/{result.size} non-finite "
                "probabilities — starved or malformed feature rows."
            )
        return np.clip(result, 0.01, 0.99)

    def credible_interval(
        self,
        features: dict[str, float],
        feature_names: list[str],
        alpha: float = 0.05,
    ) -> tuple[float, float]:
        """Regime-marginalized credible interval."""
        if not self.is_fitted:
            raise ValueError("EconomicsBayesianExpert has not been loaded")

        X = self._build_feature_vector(features)

        # Collect all draws weighted by regime probability
        all_probs: list[np.ndarray] = []
        for k in range(_N_REGIMES):
            logits = self._regime_coef_draws[k] @ X + self._regime_intercept_draws[k]
            regime_probs = _sigmoid(logits) * self._regime_probs[k]
            all_probs.append(regime_probs)

        # Stack and sum across regimes for each draw
        # Each regime contributes its draws weighted by regime probability
        combined = sum(all_probs)  # type: ignore[arg-type]
        lower = float(np.percentile(combined, 100 * alpha / 2))
        upper = float(np.percentile(combined, 100 * (1 - alpha / 2)))
        return (lower, upper)

    @property
    def is_distributional(self) -> bool:
        """True if distributional (v2) coefficients are loaded."""
        return (
            self._is_distributional
            and len(self._regime_sigma_coef_draws) == _N_REGIMES
            and len(self._regime_sigma_intercept_draws) == _N_REGIMES
        )

    def predict_distribution(
        self,
        features: dict[str, float],
        feature_names: list[str],
    ) -> tuple[float, float]:
        """Predict (μ, σ) for the indicator value.

        Marginalizes over regimes:
            μ = Σ_k P(k) * mean(X @ β_mu_k + α_mu_k)
            σ = Σ_k P(k) * mean(exp(X @ β_sigma_k + α_sigma_k))

        Returns (mu, sigma) tuple.
        """
        if not self.is_distributional:
            raise ValueError("Distributional model not loaded (need v2 posterior)")

        X = self._build_feature_vector(features)

        mu_total = 0.0
        sigma_total = 0.0
        for k in range(_N_REGIMES):
            # Location: X @ beta_mu + alpha_mu
            mu_draws = self._regime_coef_draws[k] @ X + self._regime_intercept_draws[k]
            mu_k = float(np.mean(mu_draws))

            # Scale: exp(X @ beta_sigma + alpha_sigma)
            log_sigma_draws = (
                self._regime_sigma_coef_draws[k] @ X + self._regime_sigma_intercept_draws[k]
            )
            sigma_k = float(np.mean(np.exp(np.clip(log_sigma_draws, -10, 10))))

            mu_total += self._regime_probs[k] * mu_k
            sigma_total += self._regime_probs[k] * sigma_k

        # Root guard for the whole distributional path: predict_bracket prices
        # off (mu, sigma), and `max(sigma, 1e-6)` would keep a NaN sigma while
        # `_normal_cdf` turns a NaN mu into a NaN probability that the bracket
        # clamp used to launder into 0.99.
        if not math.isfinite(mu_total) or not math.isfinite(sigma_total):
            raise NonFinitePredictionError(
                f"predict_distribution produced mu={mu_total!r} sigma={sigma_total!r} "
                "— starved or malformed feature vector."
            )
        # Plausibility gate. Runs AFTER the finiteness guard so a NaN keeps
        # reporting as a NaN (different failure, different fix) and BEFORE any
        # caller can turn (mu, sigma) into a contract price.
        self._require_plausible_mu(mu_total)
        return (mu_total, max(sigma_total, 1e-6))

    def _require_plausible_mu(self, mu: float) -> None:
        """Raise if *mu* is outside this indicator's documented range.

        No-op when the expert carries no known indicator — see
        :data:`INDICATOR_MU_PLAUSIBLE_RANGE` for why absence must mean "no
        bound" rather than "some bound".
        """
        bounds = INDICATOR_MU_PLAUSIBLE_RANGE.get(self.indicator)
        if bounds is None:
            return
        lo, hi = bounds
        if lo <= mu <= hi:
            return
        raise ImplausibleForecastError(
            f"{self.indicator} location mu={mu:.4g} is outside the plausible range "
            f"[{lo}, {hi}] — refusing to price a contract off it. This is the "
            f"un-standardized-coefficient conditioning failure documented on "
            f"INDICATOR_MU_PLAUSIBLE_RANGE, not a forecast; the caller should "
            f"fall back to the rule-based estimator."
        )

    def predict_bracket(
        self,
        features: dict[str, float],
        feature_names: list[str],
        lower: float | None = None,
        upper: float | None = None,
    ) -> float:
        """Price a bracket contract via CDF.

        P(lower < X ≤ upper) = CDF(upper) - CDF(lower)
        P(X > threshold) = 1 - CDF(threshold)  (when only lower is given)
        P(X ≤ threshold) = CDF(threshold)       (when only upper is given)
        """
        mu, sigma = self.predict_distribution(features, feature_names)

        if lower is not None and upper is not None:
            p = self._normal_cdf(upper, mu, sigma) - self._normal_cdf(lower, mu, sigma)
        elif lower is not None:
            p = 1.0 - self._normal_cdf(lower, mu, sigma)
        elif upper is not None:
            p = self._normal_cdf(upper, mu, sigma)
        else:
            p = 0.5

        return _clamp_prob(p, 0.01, 0.99, what="predict_bracket probability")

    @staticmethod
    def _normal_cdf(x: float, mu: float, sigma: float) -> float:
        """Normal CDF via math.erfc (no scipy dependency)."""
        if sigma <= 0:
            return 1.0 if x >= mu else 0.0
        return 0.5 * math.erfc(-(x - mu) / (sigma * math.sqrt(2)))

    def on_observation(
        self,
        observed: float,
        predicted: float,
        *,
        features: dict[str, float] | None = None,
        indicator: str = "",
        threshold: float | None = None,
        direction: str | None = None,
    ) -> None:
        """Update regime probabilities after observing an outcome.

        When *features* are provided and the model is distributional, computes
        proper per-regime Normal likelihoods at the threshold for a true Bayes
        update.  Falls back to a prediction-confidence proxy when features are
        unavailable (backward compat with the base-class signature).

        Parameters
        ----------
        observed:
            Actual outcome (1.0 = contract resolved YES, 0.0 = NO).
        predicted:
            Our predicted probability (for logging / fallback likelihood).
        features:
            Feature vector at prediction time (cached by the model).
        indicator:
            Contract indicator type (CPI, GDP, RATE_CUTS, PAYROLLS, …).
        threshold:
            Bracket threshold value, if applicable.
        direction:
            "above" or "below" for bracket contracts.
        """
        if not self.is_fitted:
            return

        from sibyl.domains.economics.targets import BINARY_UPDATE_UNSUPPORTED

        if (
            self.target_contract
            or self.indicator in BINARY_UPDATE_UNSUPPORTED
            or indicator in BINARY_UPDATE_UNSUPPORTED
        ):
            logger.debug("Binary regime update refused for exact economics target %s", indicator)
            return

        # Compute the likelihood BEFORE mutating any state. A malformed
        # observation must leave the learned regime posterior untouched:
        # previously a NaN likelihood made `total > 0` False and the update
        # silently *reset* regime_probs to uniform, discarding everything the
        # expert had learned. Skipping is the fail-closed behaviour for an
        # update path, and never crashes the settlement sweep that calls this.
        try:
            likelihoods = self._compute_regime_likelihoods(
                observed,
                predicted,
                features,
                threshold,
                direction,
            )
        except ValueError:  # MissingFeatureError / NonFinitePredictionError
            logger.warning(
                "Economics regime update skipped for ind=%s: likelihood unavailable",
                indicator,
                exc_info=True,
            )
            return

        if not np.all(np.isfinite(likelihoods)):
            logger.warning(
                "Economics regime update skipped for ind=%s: non-finite likelihoods %s "
                "(obs=%s pred=%s) — regime posterior left unchanged",
                indicator,
                likelihoods.tolist(),
                observed,
                predicted,
            )
            return

        self._observation_count += 1

        # Propagate regime probs through transition matrix
        if self._transition_matrix is not None:
            self._regime_probs = self._transition_matrix.T @ self._regime_probs

        # Bayes update: posterior ∝ prior × likelihood
        posterior = self._regime_probs * likelihoods
        total = posterior.sum()
        if total > 0:
            self._regime_probs = posterior / total
        else:
            self._regime_probs = np.ones(_N_REGIMES) / _N_REGIMES

        logger.debug(
            "Economics regime update #%d: obs=%.1f pred=%.3f ind=%s → probs=%s",
            self._observation_count,
            observed,
            predicted,
            indicator,
            np.round(self._regime_probs, 3).tolist(),
        )

    def _compute_regime_likelihoods(
        self,
        observed: float,
        predicted: float,
        features: dict[str, float] | None,
        threshold: float | None,
        direction: str | None,
    ) -> np.ndarray:
        """Compute per-regime likelihood of the observed outcome.

        Strategy:
        1. If distributional + features + threshold → Normal CDF likelihood
           per regime (proper Bayes).
        2. Otherwise → use model's own predicted probability as a proxy
           for the observation likelihood.
        """
        likelihoods = np.ones(_N_REGIMES)

        # Strategy 1: distributional model with features at threshold
        if (
            self._is_distributional
            and features is not None
            and threshold is not None
            and self._regime_sigma_coef_draws
        ):
            X = self._build_feature_vector(features)
            for k in range(_N_REGIMES):
                mu_draws = self._regime_coef_draws[k] @ X + self._regime_intercept_draws[k]
                mu_k = float(np.mean(mu_draws))

                log_sigma_draws = (
                    self._regime_sigma_coef_draws[k] @ X + self._regime_sigma_intercept_draws[k]
                )
                sigma_k = float(np.mean(np.exp(np.clip(log_sigma_draws, -10, 10))))
                sigma_k = max(sigma_k, 1e-6)

                # P(above threshold | regime k)
                p_above = 1.0 - self._normal_cdf(threshold, mu_k, sigma_k)
                if direction == "below":
                    p_k = 1.0 - p_above
                else:
                    p_k = p_above

                # Likelihood of observed binary outcome given regime's prob
                p_k = max(min(p_k, 0.999), 0.001)
                lk = observed * p_k + (1.0 - observed) * (1.0 - p_k)
                likelihoods[k] = max(lk, 1e-6)
            return likelihoods

        # Strategy 2: use model's predicted probability as proxy
        p_clamp = max(min(predicted, 0.999), 0.001)
        for k in range(_N_REGIMES):
            # Regime 0 (hawkish) aligns with predicted; regime 1 inverses
            p_k = p_clamp if k == 0 else (1.0 - p_clamp)
            lk = observed * p_k + (1.0 - observed) * (1.0 - p_k)
            likelihoods[k] = max(lk, 1e-6)

        return likelihoods

    # -- Persistence ------------------------------------------------------------

    @property
    def model_dir(self) -> Path | None:
        """Directory this expert was loaded from, or None if built in-memory.

        Used by the online-update subscriber to persist the evolved
        regime_probs back to the same artifact.
        """
        return getattr(self, "_loaded_from", None)

    def save(self, path: str | Path) -> None:
        """Save regime-switching posterior draws."""
        if not self.is_fitted:
            raise ValueError("Cannot save unfitted EconomicsBayesianExpert")
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)

        regime_data: list[dict[str, Any]] = []
        for k in range(_N_REGIMES):
            fixed: dict[str, list[float]] = {
                "intercept": self._regime_intercept_draws[k].tolist(),
            }
            for i, name in enumerate(self._feature_names):
                fixed[name] = self._regime_coef_draws[k][:, i].tolist()
            regime_data.append(fixed)

        artifact: dict[str, Any] = {
            "model_type": (
                "stan_regime_switching_distributional"
                if self._is_distributional
                else "stan_regime_switching"
            ),
            "domain": "economics",
            # Round-trips the plausibility-bound selector. Without it a
            # save→load cycle would silently drop the indicator and therefore
            # the bound — the exact "silently unbounded" failure the fallback in
            # ``load`` also guards.
            "indicator": self.indicator,
            "target_contract": self.target_contract,
            "training_provenance": self.training_provenance,
            "training_release_hashes": self.training_release_hashes,
            "feature_vintage": self.feature_vintage,
            "fit_before": self.fit_before,
            "trained_through": self.trained_through,
            "training_input_sha256": self.training_input_sha256,
            "version": 2 if self._is_distributional else 1,
            "is_distributional": self._is_distributional,
            "n_draws": self._n_draws,
            "n_regimes": _N_REGIMES,
            "regime_names": self.regime_names,
            "feature_names": self._feature_names,
            "regimes": regime_data,
            "transition_matrix": (
                self._transition_matrix.tolist() if self._transition_matrix is not None else None
            ),
            "regime_probs": self._regime_probs.tolist(),
            "diagnostics": self._diagnostics,
            "sigma_constant": getattr(self, "_sigma_constant", False),
        }

        # Save distributional sigma coefficients if present
        if self._is_distributional and self._regime_sigma_coef_draws:
            sigma_data: list[dict[str, list[float]]] = []
            for k in range(_N_REGIMES):
                sd: dict[str, list[float]] = {
                    "intercept": self._regime_sigma_intercept_draws[k].tolist(),
                }
                for i, name in enumerate(self._feature_names):
                    sd[name] = self._regime_sigma_coef_draws[k][:, i].tolist()
                sigma_data.append(sd)
            artifact["sigma_regimes"] = sigma_data

        with open(p / "posterior.json", "w") as f:
            json.dump(artifact, f, indent=2)

        logger.info(
            "EconomicsBayesianExpert saved to %s (%d draws, %d regimes)",
            p,
            self._n_draws,
            _N_REGIMES,
        )

    @classmethod
    def load(cls, path: str | Path) -> EconomicsBayesianExpert:
        """Load regime-switching posterior draws from JSON artifact."""
        p = Path(path)
        artifact_path = p / "posterior.json"
        if not artifact_path.exists():
            raise FileNotFoundError(f"No posterior.json in {p}")

        with open(artifact_path) as f:
            artifact = json.load(f)

        feature_names: list[str] = artifact["feature_names"]
        n_draws = artifact["n_draws"]

        regime_coef_draws: list[np.ndarray] = []
        regime_intercept_draws: list[np.ndarray] = []

        for regime_data in artifact["regimes"]:
            intercept = np.array(regime_data["intercept"], dtype=np.float64)
            coefs = np.column_stack(
                [np.array(regime_data[name], dtype=np.float64) for name in feature_names]
            )
            regime_intercept_draws.append(intercept)
            regime_coef_draws.append(coefs)

        transition_matrix = None
        if artifact.get("transition_matrix") is not None:
            transition_matrix = np.array(artifact["transition_matrix"], dtype=np.float64)

        regime_probs = np.array(
            artifact.get("regime_probs", [0.5, 0.5]),
            dtype=np.float64,
        )

        # Load distributional sigma coefficients if present
        is_distributional = artifact.get("is_distributional", False)
        regime_sigma_coef_draws: list[np.ndarray] = []
        regime_sigma_intercept_draws: list[np.ndarray] = []
        sigma_constant = artifact.get("sigma_constant", False)

        if is_distributional and "sigma_regimes" in artifact:
            sigma_constant = artifact.get("sigma_constant", False)
            for sigma_data in artifact["sigma_regimes"]:
                intercept = np.array(sigma_data["intercept"], dtype=np.float64)
                if sigma_constant or len(sigma_data) <= 1:
                    # Constant sigma per regime: no feature coefficients
                    coefs = np.zeros((len(intercept), len(feature_names)), dtype=np.float64)
                else:
                    coefs = np.column_stack(
                        [np.array(sigma_data[name], dtype=np.float64) for name in feature_names]
                    )
                regime_sigma_intercept_draws.append(intercept)
                regime_sigma_coef_draws.append(coefs)

        # Indicator identity — selects the plausibility bound. Primary source is
        # the artifact's own ``indicator`` key (every v3 per-indicator artifact
        # declares it). The directory-name fallback covers artifacts written
        # before the key existed: ``.../per_indicator/gdp`` is unambiguous, and
        # leaving such an artifact silently UNBOUNDED is precisely the failure
        # this guard exists for. The fallback is restricted to names that are
        # actually bounded indicators, so the GLOBAL expert's ``bayesian/``
        # directory can never mint a bogus identity.
        indicator = str(artifact.get("indicator") or "").strip().upper()
        if not indicator and p.name.strip().upper() in INDICATOR_MU_PLAUSIBLE_RANGE:
            indicator = p.name.strip().upper()

        expert = cls(
            model_type=artifact.get("model_type", "stan_regime_switching"),
            domain="economics",
            indicator=indicator,
            target_contract=str(artifact.get("target_contract") or ""),
            training_provenance=str(artifact.get("training_provenance") or ""),
            training_release_hashes=artifact.get("training_release_hashes") or [],
            feature_vintage=str(artifact.get("feature_vintage") or ""),
            fit_before=str(artifact.get("fit_before") or ""),
            trained_through=str(artifact.get("trained_through") or ""),
            training_input_sha256=str(artifact.get("training_input_sha256") or ""),
            n_draws=n_draws,
            feature_names=feature_names,
            regime_coef_draws=regime_coef_draws,
            regime_intercept_draws=regime_intercept_draws,
            transition_matrix=transition_matrix,
            regime_probs=regime_probs,
            diagnostics=artifact.get("diagnostics", {}),
            regime_sigma_coef_draws=regime_sigma_coef_draws,
            regime_sigma_intercept_draws=regime_sigma_intercept_draws,
            is_distributional=is_distributional,
        )
        # Store sigma_constant for correct round-trip save→load
        expert._sigma_constant = sigma_constant if is_distributional else False
        # Remember the load directory so online updates can persist the evolved
        # regime_probs back to the same artifact (closes the restart-loss gap).
        expert._loaded_from = p

        logger.info(
            "EconomicsBayesianExpert loaded from %s (%d draws, %d regimes, distributional=%s)",
            p,
            n_draws,
            _N_REGIMES,
            is_distributional,
        )
        return expert
