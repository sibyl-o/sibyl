"""Per-indicator plausibility bounds on the economics Bayesian experts' ``mu``.

WHY. ``export_posterior_{gdp,payrolls,cpi}.R`` un-standardizes the Stan fit for
raw-scale Python inference (``beta_raw = beta_std / sd_x``). Arithmetically
correct, operationally fragile: low-variance LEVEL features acquire enormous raw
coefficients that then almost exactly cancel the intercept. The shipped GDP
artifact is the worst case — intercept ``-200.16`` against ``ism_pmi +2.13``
times an IPMAN level of ~100 (``+213.04``) — so the emitted forecast is the few-pp
residue of two ~200pp terms and ONE index point of IPMAN moves the annualized GDP
forecast by 2.13pp. That is why ONE missing feature (``icsa_level``) was
catastrophic rather than merely bad.

The real fix is a retrain that serves standardized features (needs R/Stan + FRED
+ the DB). Until then the expert must not PRICE CONTRACTS off a number that is
not a forecast: outside its indicator's documented range it raises and
``EconomicsPredictionModel.predict_full`` abstains to the rule-based estimator
with a logged reason.

These tests pin:
  * the bound fires (abstains) and does not fire (still prices);
  * each range admits the realized historical extremes it claims to admit and
    excludes the pathological magnitudes it exists to catch;
  * an expert with no known indicator is UNBOUNDED — applying a GDP range
    (percent) to a PAYROLLS model (thousands) would abstain on every prediction;
  * the model-level abstention is loud and lands on the rule-based path.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import (
    INDICATOR_MU_PLAUSIBLE_RANGE,
    EconomicsBayesianExpert,
    ImplausibleForecastError,
)

GDP_FEATURES = ["prior_gdp_qoq", "yield_curve", "ism_pmi", "icsa_level", "hy_spread", "vix"]


def _expert(
    indicator: str,
    *,
    mu_intercept: float,
    sigma: float = 1.0,
    feature_names: list[str] | None = None,
    n_draws: int = 64,
) -> EconomicsBayesianExpert:
    """A distributional expert whose ``mu`` is exactly ``mu_intercept``.

    All beta draws are zero, so the emitted location is the intercept — the
    tests can then place ``mu`` precisely on either side of a bound rather than
    reverse-engineering a feature vector.
    """
    names = list(feature_names or GDP_FEATURES)
    coef = np.zeros((n_draws, len(names)))
    intercept = np.full(n_draws, float(mu_intercept))
    log_sigma = np.full(n_draws, math.log(sigma))
    return EconomicsBayesianExpert(
        model_type="stan_single_regime",
        domain="economics",
        n_draws=n_draws,
        feature_names=names,
        indicator=indicator,
        regime_coef_draws=[coef, coef],
        regime_intercept_draws=[intercept, intercept],
        regime_sigma_coef_draws=[np.zeros_like(coef), np.zeros_like(coef)],
        regime_sigma_intercept_draws=[log_sigma, log_sigma],
        is_distributional=True,
        regime_probs=np.array([1.0, 0.0]),
        transition_matrix=np.eye(2),
    )


def _features(names: list[str] | None = None) -> dict[str, float]:
    return dict.fromkeys(names or GDP_FEATURES, 0.0)


# ── The bound fires / does not fire ─────────────────────────────────────────


class TestBoundFires:
    def test_implausible_gdp_mu_raises_instead_of_pricing(self) -> None:
        lo, hi = INDICATOR_MU_PLAUSIBLE_RANGE["GDP"]
        expert = _expert("GDP", mu_intercept=hi + 1.0)
        with pytest.raises(ImplausibleForecastError) as exc:
            expert.predict_distribution(_features(), expert.feature_names)
        # The message must be actionable: which indicator, what value, what bound.
        msg = str(exc.value)
        assert "GDP" in msg and f"{hi}" in msg

    def test_implausible_gdp_mu_also_blocks_bracket_pricing(self) -> None:
        """``predict_bracket`` is the method that actually prices a contract —
        a bound only enforced on ``predict_distribution`` would be decorative."""
        lo, _hi = INDICATOR_MU_PLAUSIBLE_RANGE["GDP"]
        expert = _expert("GDP", mu_intercept=lo - 1.0)
        with pytest.raises(ImplausibleForecastError):
            expert.predict_bracket(_features(), expert.feature_names, lower=2.0)

    def test_plausible_gdp_mu_still_prices(self) -> None:
        expert = _expert("GDP", mu_intercept=2.4, sigma=2.17)
        mu, sigma = expert.predict_distribution(_features(), expert.feature_names)
        assert mu == pytest.approx(2.4)
        assert sigma == pytest.approx(2.17, rel=1e-6)
        p = expert.predict_bracket(_features(), expert.feature_names, lower=2.0)
        assert 0.01 <= p <= 0.99

    @pytest.mark.parametrize("indicator", ["GDP", "PAYROLLS", "CPI"])
    def test_each_bounded_indicator_prices_at_its_midpoint(self, indicator: str) -> None:
        lo, hi = INDICATOR_MU_PLAUSIBLE_RANGE[indicator]
        expert = _expert(indicator, mu_intercept=(lo + hi) / 2.0)
        mu, _sigma = expert.predict_distribution(_features(), expert.feature_names)
        assert mu == pytest.approx((lo + hi) / 2.0)

    @pytest.mark.parametrize("indicator", ["GDP", "PAYROLLS", "CPI"])
    def test_each_bounded_indicator_rejects_just_outside(self, indicator: str) -> None:
        lo, hi = INDICATOR_MU_PLAUSIBLE_RANGE[indicator]
        span = hi - lo
        for bad in (lo - span * 0.01, hi + span * 0.01):
            expert = _expert(indicator, mu_intercept=bad)
            with pytest.raises(ImplausibleForecastError):
                expert.predict_distribution(_features(), expert.feature_names)

    @pytest.mark.parametrize("indicator", ["GDP", "PAYROLLS", "CPI"])
    def test_the_bound_is_inclusive_at_the_edges(self, indicator: str) -> None:
        """A bound is a range the model MAY emit, not one it may only approach —
        an exclusive edge would abstain on a value the range documents as valid."""
        for edge in INDICATOR_MU_PLAUSIBLE_RANGE[indicator]:
            expert = _expert(indicator, mu_intercept=edge)
            mu, _sigma = expert.predict_distribution(_features(), expert.feature_names)
            assert mu == pytest.approx(edge)

    def test_an_unknown_indicator_is_unbounded(self) -> None:
        """The global (non-per-indicator) expert carries no ``indicator``.
        Applying GDP's percent range to a PAYROLLS-scaled model (thousands)
        would abstain on every single prediction, so absence must mean 'no
        bound', never 'the first bound in the table'."""
        expert = _expert("", mu_intercept=5_000.0)
        mu, _sigma = expert.predict_distribution(_features(), expert.feature_names)
        assert mu == pytest.approx(5_000.0)

    def test_non_finite_mu_still_reports_as_non_finite(self) -> None:
        """The plausibility check must not swallow the pre-existing NaN guard —
        a starved feature vector is a different failure with a different fix."""
        from sibyl.learning.bayesian_expert import NonFinitePredictionError

        expert = _expert("GDP", mu_intercept=float("nan"))
        with pytest.raises(NonFinitePredictionError):
            expert.predict_distribution(_features(), expert.feature_names)


# ── The ranges themselves ───────────────────────────────────────────────────


class TestRangeCalibration:
    """Each bound must ADMIT the realized history it claims to admit and
    EXCLUDE the coefficient magnitudes it exists to catch. These are the
    load-bearing numbers — a future 'tidy-up' that narrows one of them would
    start abstaining on real prints."""

    # (indicator, realized value, what it is) — must all price.
    ADMITTED = [
        ("GDP", -8.5, "2008Q4, the GFC trough (QoQ SAAR %)"),
        ("GDP", 7.5, "2003Q3 / 2021Q4, the strongest modern quarters"),
        ("GDP", 2.0, "distribution_model._DEFAULT_MU long-run central estimate"),
        ("PAYROLLS", -800.0, "Mar 2009, the GFC trough (thousands)"),
        ("PAYROLLS", 714.0, "Feb 2022, the strongest modern month (thousands)"),
        ("PAYROLLS", 175.0, "distribution_model._DEFAULT_MU long-run central estimate"),
        ("CPI", -2.1, "Jul 2009, the postwar deflation trough (YoY %)"),
        ("CPI", 14.8, "Mar 1980, the postwar inflation peak (YoY %)"),
        ("CPI", 9.1, "Jun 2022, the recent peak (YoY %)"),
    ]

    # (indicator, value, what it is) — must abstain.
    REJECTED = [
        ("GDP", 213.0, "the ism_pmi term alone, if the intercept stopped cancelling it"),
        ("GDP", -200.2, "the intercept alone, if ism_pmi stopped cancelling it"),
        ("PAYROLLS", 9_484.0, "the ism_pmi term alone (thousands)"),
        ("PAYROLLS", -9_856.0, "the mfg_employment term alone (thousands)"),
        ("CPI", 100.0, "hyperinflation the CPI artifact was never fit on"),
    ]

    @pytest.mark.parametrize("indicator,value,what", ADMITTED)
    def test_realized_history_is_admitted(self, indicator: str, value: float, what: str) -> None:
        lo, hi = INDICATOR_MU_PLAUSIBLE_RANGE[indicator]
        assert lo <= value <= hi, f"{indicator} bound would abstain on {what}"

    @pytest.mark.parametrize("indicator,value,what", REJECTED)
    def test_pathological_magnitudes_are_rejected(
        self, indicator: str, value: float, what: str
    ) -> None:
        lo, hi = INDICATOR_MU_PLAUSIBLE_RANGE[indicator]
        assert not (lo <= value <= hi), f"{indicator} bound would price {what}"

    def test_only_the_three_fitted_indicators_are_bounded(self) -> None:
        """A range is a units-specific claim. Adding one for an indicator with
        no distributional artifact would be a guess, not evidence."""
        assert set(INDICATOR_MU_PLAUSIBLE_RANGE) == {"GDP", "PAYROLLS", "CPI"}

    @pytest.mark.parametrize("indicator", ["GDP", "PAYROLLS", "CPI"])
    def test_every_range_is_ordered_and_finite(self, indicator: str) -> None:
        lo, hi = INDICATOR_MU_PLAUSIBLE_RANGE[indicator]
        assert math.isfinite(lo) and math.isfinite(hi) and lo < hi


# ── Identity: the bound must reach the artifacts that need it ───────────────


def _artifact(indicator: str, feature_names: list[str], mu_intercept: float) -> dict[str, Any]:
    n = 32
    regime = {
        "intercept": [mu_intercept] * n,
        **{name: [0.0] * n for name in feature_names},
    }
    return {
        "model_type": f"stan_single_regime_{indicator.lower()}",
        "domain": "economics",
        "indicator": indicator,
        "version": 3,
        "is_distributional": True,
        "sigma_constant": True,
        "n_draws": n,
        "n_regimes": 2,
        "regime_names": [f"{indicator.lower()}_model", f"{indicator.lower()}_model_dup"],
        "feature_names": feature_names,
        "regimes": [regime, regime],
        "sigma_regimes": [{"intercept": [math.log(2.17)] * n}] * 2,
        "transition_matrix": [[1.0, 0.0], [0.0, 1.0]],
        "regime_probs": [1.0, 0.0],
        "diagnostics": {},
    }


class TestIndicatorIdentity:
    def test_load_reads_the_indicator_off_the_artifact(self, tmp_path: Path) -> None:
        d = tmp_path / "gdp"
        d.mkdir()
        (d / "posterior.json").write_text(json.dumps(_artifact("GDP", GDP_FEATURES, 2.0)))
        assert EconomicsBayesianExpert.load(d).indicator == "GDP"

    def test_load_falls_back_to_the_per_indicator_directory_name(self, tmp_path: Path) -> None:
        """Older artifacts predate the ``indicator`` key. Silently leaving them
        unbounded is the failure this fallback exists to prevent."""
        d = tmp_path / "gdp"
        d.mkdir()
        art = _artifact("GDP", GDP_FEATURES, 2.0)
        del art["indicator"]
        (d / "posterior.json").write_text(json.dumps(art))
        assert EconomicsBayesianExpert.load(d).indicator == "GDP"

    def test_the_global_expert_directory_does_not_mint_an_indicator(self, tmp_path: Path) -> None:
        d = tmp_path / "bayesian"
        d.mkdir()
        art = _artifact("GDP", GDP_FEATURES, 2.0)
        del art["indicator"]
        (d / "posterior.json").write_text(json.dumps(art))
        assert EconomicsBayesianExpert.load(d).indicator == ""

    def test_save_load_round_trip_preserves_the_indicator(self, tmp_path: Path) -> None:
        expert = _expert("GDP", mu_intercept=2.0)
        expert.save(tmp_path / "out")
        assert EconomicsBayesianExpert.load(tmp_path / "out").indicator == "GDP"

    def test_the_shipped_v3_artifacts_all_carry_their_indicator(self) -> None:
        """Grounds the whole guard in the artifacts actually on disk: if these
        stopped declaring an indicator the bound would silently stop applying."""
        root = (
            Path(__file__).resolve().parents[4]
            / "models"
            / "economics_bayesian_v3"
            / "bayesian"
            / "per_indicator"
        )
        if not root.is_dir():  # pragma: no cover - artifact not vendored everywhere
            pytest.skip("economics_bayesian_v3 per-indicator artifacts not present")
        found = {}
        for sub in sorted(root.iterdir()):
            if (sub / "posterior.json").exists():
                found[sub.name.upper()] = EconomicsBayesianExpert.load(sub).indicator
        assert found == {"CPI": "CPI", "GDP": "GDP", "PAYROLLS": "PAYROLLS"}
        assert set(found) <= set(INDICATOR_MU_PLAUSIBLE_RANGE)


# ── Model-level abstention ──────────────────────────────────────────────────


class TestModelAbstainsToRuleBased:
    def _model_dir(self, tmp_path: Path, mu_intercept: float) -> Path:
        bayesian = tmp_path / "bayesian"
        (bayesian / "per_indicator" / "gdp").mkdir(parents=True)
        # `_load_bayesian_expert` returns early unless the GLOBAL posterior
        # exists, so a per-indicator-only directory loads nothing at all.
        glob = _artifact("GDP", ["vix"], 0.0)
        del glob["indicator"]
        glob["model_type"] = "stan_regime_switching"
        (bayesian / "posterior.json").write_text(json.dumps(glob))
        (bayesian / "per_indicator" / "gdp" / "posterior.json").write_text(
            json.dumps(_artifact("GDP", GDP_FEATURES, mu_intercept))
        )
        return tmp_path

    def _predict(self, model_dir: Path):
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        metadata = ContractMetadata(
            domain="economics",
            contract_type="binary",
            raw_id="KXGDP-26Q1-T2.0",
            extra={"indicator": "GDP", "threshold": 2.0, "direction": "above"},
        )
        with patch.object(
            model._extractor, "extract", return_value=dict.fromkeys(GDP_FEATURES, 0.0)
        ):
            return model.predict_full("KXGDP-26Q1-T2.0", metadata, context={})

    def test_a_plausible_expert_prices_the_contract(self, tmp_path: Path) -> None:
        result = self._predict(self._model_dir(tmp_path, mu_intercept=2.4))
        assert "per_indicator_bayesian_gdp" in result["model_type"]

    def test_an_implausible_expert_abstains_to_the_rule_based_path(self, tmp_path: Path) -> None:
        hi = INDICATOR_MU_PLAUSIBLE_RANGE["GDP"][1]
        result = self._predict(self._model_dir(tmp_path, mu_intercept=hi + 5.0))
        assert "per_indicator_bayesian" not in result["model_type"], (
            "an out-of-range forecast must not price the contract"
        )
        assert result["model_type"].startswith("rule_based")
        assert 0.0 < result["probability"] < 1.0

    def test_the_abstention_is_logged_with_its_reason(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A silent abstention is indistinguishable from an expert that was
        never loaded — the operator has to be able to see WHY it stopped."""
        hi = INDICATOR_MU_PLAUSIBLE_RANGE["GDP"][1]
        with caplog.at_level(logging.WARNING, logger="sibyl.domains.economics.model"):
            self._predict(self._model_dir(tmp_path, mu_intercept=hi + 5.0))
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "GDP" in joined
        assert "implausible" in joined.lower()
        assert "rule" in joined.lower()
