"""Economics Bayesian expert must FAIL CLOSED, not launder NaN into 0.99.

Two production defects are pinned here.

**Defect 1 — the clamp laundered NaN into maximum confidence.**
``max(0.01, min(0.99, NaN))`` returns ``0.99`` in CPython: ``min`` keeps its
first argument because every NaN comparison is False.  So a NaN feature vector
did not produce a NaN probability that something downstream could notice — it
produced a *98-99% confident YES*.  Reachability is real: the daily FRED ingest
returns ``[]`` on HTTP error, the extractor emits ``float("nan")`` for the
absent series, and the per-indicator expert then prices every strike at 0.99.

**Defect 2 — an ABSENT declared feature was substituted with 0.0.**
The PAYROLLS per-indicator artifact declares ``unemployment_level`` (coefficient
mean **-479**), which the extractor never emits (it emits ``prior_unemployment``).
Substituting 0.0 for a ~4.1 unemployment rate deletes a ~-1965 contribution, so
mu came out around +2180K instead of +119K and every configured KXPAYROLLS
strike priced at 0.98 with the maximum confidence the model can emit.

Both now raise, which is the abstention path ``EconomicsPredictionModel``
already implements (it wraps per-indicator and global Bayesian calls in
``except Exception`` and falls back to the rule-based estimator).
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert
from sibyl.learning.bayesian_expert import MissingFeatureError, NonFinitePredictionError

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PAYROLLS_ARTIFACT = (
    _REPO_ROOT / "models" / "economics_bayesian_v3" / "bayesian" / "per_indicator" / "payrolls"
)

PAYROLLS_FEATURES = [
    "prior_payrolls_k",
    "icsa_4wk_avg",
    "icsa_change_4w",
    "mfg_employment",
    "ism_pmi",
    "hy_spread",
    "vix",
    "dxy",
    "unemployment_level",
]

# A plausible, fully-populated payrolls feature dict.
GOOD_FEATURES = {
    "prior_payrolls_k": 119.0,
    "icsa_4wk_avg": 220.0,
    "icsa_change_4w": 5.0,
    "mfg_employment": 12800.0,
    "ism_pmi": 100.0,
    "hy_spread": 3.0,
    "vix": 16.0,
    "dxy": 100.0,
    "unemployment_level": 4.1,
}


# ---------------------------------------------------------------------------
# The language-level mechanism, pinned so the fix can never be "simplified"
# back into a bare min/max clamp.
# ---------------------------------------------------------------------------


def test_python_min_max_clamp_launders_nan_to_the_upper_bound():
    """This is *why* a plain clamp is unsafe — not a test of our code."""
    nan = float("nan")
    assert max(0.01, min(0.99, nan)) == 0.99
    assert max(0.02, min(0.98, nan)) == 0.98


# ---------------------------------------------------------------------------
# Synthetic distributional expert
# ---------------------------------------------------------------------------


def _make_distributional_expert(
    feature_names: list[str],
    *,
    n_draws: int = 200,
    mu_intercept: float = 100.0,
    coefs: dict[str, float] | None = None,
    sigma: float = 50.0,
) -> EconomicsBayesianExpert:
    """Single-regime distributional expert (regime 0 carries all the mass)."""
    coefs = coefs or {}
    rng = np.random.default_rng(7)
    n_feat = len(feature_names)

    coef_matrix = np.tile(
        np.array([coefs.get(name, 0.0) for name in feature_names], dtype=np.float64),
        (n_draws, 1),
    )
    intercept = np.full(n_draws, mu_intercept, dtype=np.float64)
    sigma_intercept = np.full(n_draws, math.log(sigma), dtype=np.float64)
    sigma_coefs = np.zeros((n_draws, n_feat), dtype=np.float64)
    del rng

    return EconomicsBayesianExpert(
        model_type="stan_single_regime_test",
        domain="economics",
        n_draws=n_draws,
        feature_names=feature_names,
        regime_coef_draws=[coef_matrix, coef_matrix],
        regime_intercept_draws=[intercept, intercept],
        regime_sigma_coef_draws=[sigma_coefs, sigma_coefs],
        regime_sigma_intercept_draws=[sigma_intercept, sigma_intercept],
        is_distributional=True,
        regime_probs=np.array([1.0, 0.0]),
    )


def _make_logistic_expert(feature_names: list[str], n_draws: int = 200):
    rng = np.random.default_rng(3)
    coefs = rng.normal(0.0, 0.5, size=(n_draws, len(feature_names)))
    intercept = rng.normal(0.0, 0.1, size=n_draws)
    return EconomicsBayesianExpert(
        model_type="stan_regime_switching",
        domain="economics",
        n_draws=n_draws,
        feature_names=feature_names,
        regime_coef_draws=[coefs, coefs],
        regime_intercept_draws=[intercept, intercept],
        regime_probs=np.array([0.5, 0.5]),
    )


# ---------------------------------------------------------------------------
# Defect 1 — NaN must not become 0.99
# ---------------------------------------------------------------------------


class TestNaNFailsClosed:
    def test_predict_bracket_raises_instead_of_returning_099(self):
        expert = _make_distributional_expert(PAYROLLS_FEATURES)
        nan_features = dict.fromkeys(PAYROLLS_FEATURES, float("nan"))

        with pytest.raises(NonFinitePredictionError):
            expert.predict_bracket(nan_features, PAYROLLS_FEATURES, lower=100.0)

    def test_predict_single_raises_instead_of_returning_099(self):
        expert = _make_logistic_expert(["a", "b"])
        with pytest.raises(NonFinitePredictionError):
            expert.predict_single({"a": float("nan"), "b": float("nan")}, ["a", "b"])

    def test_predict_distribution_raises_on_nan_mu(self):
        expert = _make_distributional_expert(PAYROLLS_FEATURES)
        nan_features = dict.fromkeys(PAYROLLS_FEATURES, float("nan"))
        with pytest.raises(NonFinitePredictionError):
            expert.predict_distribution(nan_features, PAYROLLS_FEATURES)

    def test_predict_proba_raises_on_nan_row(self):
        expert = _make_logistic_expert(["a", "b"])
        X = np.array([[1.0, 2.0], [float("nan"), 1.0]])
        with pytest.raises(NonFinitePredictionError):
            expert.predict_proba(X)

    def test_a_single_nan_feature_is_enough(self):
        """Partial starvation is the realistic case — one FRED series 404s."""
        expert = _make_distributional_expert(
            PAYROLLS_FEATURES, coefs={"unemployment_level": -479.0}
        )
        features = dict(GOOD_FEATURES, unemployment_level=float("nan"))
        with pytest.raises(NonFinitePredictionError):
            expert.predict_bracket(features, PAYROLLS_FEATURES, lower=100.0)

    def test_healthy_features_still_price_normally(self):
        expert = _make_distributional_expert(
            PAYROLLS_FEATURES, coefs={"unemployment_level": -479.0}
        )
        p = expert.predict_bracket(GOOD_FEATURES, PAYROLLS_FEATURES, lower=100.0)
        assert 0.01 <= p <= 0.99
        assert not math.isnan(p)

    def test_clamp_bounds_still_applied_to_finite_extremes(self):
        """Fail-closed must not mean "stop clamping"."""
        expert = _make_distributional_expert(PAYROLLS_FEATURES, mu_intercept=10_000.0, sigma=1.0)
        p = expert.predict_bracket(GOOD_FEATURES, PAYROLLS_FEATURES, lower=100.0)
        assert p == 0.99


# ---------------------------------------------------------------------------
# Defect 2 — ABSENT declared feature must not become 0.0
# ---------------------------------------------------------------------------


class TestAbsentFeatureFailsClosed:
    def test_absent_unemployment_level_raises(self):
        expert = _make_distributional_expert(
            PAYROLLS_FEATURES, coefs={"unemployment_level": -479.0}
        )
        features = {k: v for k, v in GOOD_FEATURES.items() if k != "unemployment_level"}

        with pytest.raises(MissingFeatureError) as exc:
            expert.predict_bracket(features, PAYROLLS_FEATURES, lower=100.0)
        assert "unemployment_level" in str(exc.value)

    def test_the_mispricing_that_absence_used_to_cause(self):
        """Quantifies the defect: 0.0-substitution moved mu by ~+1965.

        With the coefficient at -479 and the true unemployment rate at 4.1,
        dropping the term inflates mu by 479 * 4.1 ~= 1964, which is what turned
        a +119K payrolls forecast into +2180K and pinned every strike at 0.98.
        """
        expert = _make_distributional_expert(
            PAYROLLS_FEATURES, mu_intercept=2084.0, coefs={"unemployment_level": -479.0}
        )
        mu_present, _ = expert.predict_distribution(GOOD_FEATURES, PAYROLLS_FEATURES)
        # 2084 - 479*4.1 = 120.1 — a plausible payrolls print.
        assert mu_present == pytest.approx(120.1, abs=1.0)

        # Absence must now abstain rather than silently return the +2084 mu.
        features = {k: v for k, v in GOOD_FEATURES.items() if k != "unemployment_level"}
        with pytest.raises(MissingFeatureError):
            expert.predict_distribution(features, PAYROLLS_FEATURES)

    def test_absent_feature_raises_on_predict_single_too(self):
        expert = _make_logistic_expert(["a", "b"])
        with pytest.raises(MissingFeatureError):
            expert.predict_single({"a": 1.0}, ["a", "b"])

    def test_absent_is_distinguished_from_nan(self):
        """Different defect, different exception — so operators can tell them apart."""
        expert = _make_distributional_expert(PAYROLLS_FEATURES)

        absent = {k: v for k, v in GOOD_FEATURES.items() if k != "unemployment_level"}
        with pytest.raises(MissingFeatureError):
            expert.predict_distribution(absent, PAYROLLS_FEATURES)

        nan_valued = dict(GOOD_FEATURES, unemployment_level=float("nan"))
        with pytest.raises(NonFinitePredictionError):
            expert.predict_distribution(nan_valued, PAYROLLS_FEATURES)


# ---------------------------------------------------------------------------
# Online update path — a bad observation must not wipe learned state
# ---------------------------------------------------------------------------


class TestRegimeUpdateFailsClosed:
    """``on_observation`` used to *reset* regime_probs to uniform on NaN.

    The old code computed ``posterior = regime_probs * likelihoods``, then
    ``if total > 0`` — which is False for NaN — and fell into the ``else``
    branch that overwrites regime_probs with a uniform vector. A single
    malformed settlement therefore silently discarded everything the expert had
    learned. Fail closed for an update path means *skip*, not reset.
    """

    def _expert(self):
        expert = _make_logistic_expert(["a", "b"])
        expert._regime_probs = np.array([0.8, 0.2])
        expert._transition_matrix = np.eye(2)
        return expert

    def test_nan_predicted_leaves_regime_probs_untouched(self):
        expert = self._expert()
        before = expert.regime_probs.copy()
        expert.on_observation(1.0, float("nan"), indicator="PAYROLLS")
        np.testing.assert_allclose(expert.regime_probs, before)

    def test_nan_predicted_does_not_reset_to_uniform(self):
        expert = self._expert()
        expert.on_observation(1.0, float("nan"), indicator="PAYROLLS")
        assert not np.allclose(expert.regime_probs, [0.5, 0.5]), (
            "a malformed observation silently wiped the learned regime posterior"
        )

    def test_nan_observation_does_not_advance_the_counter(self):
        expert = self._expert()
        expert.on_observation(float("nan"), 0.6, indicator="PAYROLLS")
        assert expert.get_regime_state()["observation_count"] == 0

    def test_a_healthy_observation_still_updates(self):
        expert = self._expert()
        before = expert.regime_probs.copy()
        expert.on_observation(1.0, 0.9, indicator="PAYROLLS")
        assert expert.get_regime_state()["observation_count"] == 1
        assert not np.allclose(expert.regime_probs, before), "healthy update was skipped"

    def test_missing_feature_during_update_is_skipped_not_raised(self):
        """Settlement must never crash because an artifact declares a stale name."""
        expert = _make_distributional_expert(PAYROLLS_FEATURES)
        expert._regime_probs = np.array([0.8, 0.2])
        before = expert.regime_probs.copy()
        partial = {k: v for k, v in GOOD_FEATURES.items() if k != "unemployment_level"}
        expert.on_observation(
            1.0, 0.7, features=partial, indicator="PAYROLLS", threshold=100.0, direction="above"
        )
        np.testing.assert_allclose(expert.regime_probs, before)


# ---------------------------------------------------------------------------
# The real shipped artifact
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not (_PAYROLLS_ARTIFACT / "posterior.json").exists(),
    reason="economics_bayesian_v3 payrolls artifact not present in this checkout",
)
class TestRealPayrollsArtifact:
    def test_production_artifact_feature_is_now_emitted_by_the_extractor(self):
        """The name drift this class was written to pin is now REPAIRED.

        The original assertion here was ``"unemployment_level" not in
        extracted`` — it pinned the broken state and told its successor to
        revisit if the extractor ever started emitting the name. It does now:
        ``_prior_actuals_features`` emits ``unemployment_level`` alongside
        ``prior_unemployment`` (same latest-UNRATE value, the name the R
        training script minted). See
        ``test_train_serve_feature_contract.py`` for the guard that keeps the
        two ends bound.

        The rest of this class still binds the thing that matters and is
        unchanged: the expert fails CLOSED when a declared feature really is
        absent, rather than substituting 0.0.
        """
        from datetime import UTC, datetime

        from sibyl.domains.economics.features import EconomicsFeatureExtractor

        expert = EconomicsBayesianExpert.load(_PAYROLLS_ARTIFACT)
        assert "unemployment_level" in expert.feature_names

        extracted = EconomicsFeatureExtractor().extract(None, datetime.now(UTC))
        assert "unemployment_level" in extracted, (
            "the payrolls artifact declares unemployment_level; the extractor "
            "must emit it or the expert abstains for every KXPAYROLLS contract"
        )

    def test_real_artifact_abstains_instead_of_pricing_098(self):
        expert = EconomicsBayesianExpert.load(_PAYROLLS_ARTIFACT)
        features = {k: v for k, v in GOOD_FEATURES.items() if k != "unemployment_level"}

        with pytest.raises(MissingFeatureError):
            expert.predict_bracket(features, expert.feature_names, lower=100.0)

    def test_real_artifact_prices_sanely_when_the_feature_is_supplied(self):
        expert = EconomicsBayesianExpert.load(_PAYROLLS_ARTIFACT)
        mu, sigma = expert.predict_distribution(GOOD_FEATURES, expert.feature_names)
        # Sanity: a payrolls print in the hundreds of thousands, not millions.
        assert -1000.0 < mu < 1000.0, f"mu={mu} is not a plausible payrolls print"
        assert sigma > 0.0

    def test_real_artifact_all_nan_abstains_instead_of_099(self):
        expert = EconomicsBayesianExpert.load(_PAYROLLS_ARTIFACT)
        nan_features = dict.fromkeys(expert.feature_names, float("nan"))
        with pytest.raises(NonFinitePredictionError):
            expert.predict_bracket(nan_features, expert.feature_names, lower=100.0)
