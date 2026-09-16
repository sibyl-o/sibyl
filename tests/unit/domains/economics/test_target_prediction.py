"""The production model must price the same target as the parser and settler."""

import json
import math
from datetime import UTC, datetime

import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert
from sibyl.domains.economics.model import EconomicsPredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.targets import CPI_MOM_TARGET, FED_CATEGORIES, FED_DELTA_TARGET


def _posterior(path, *, target="", provenance="", mu=3.0, distributional=True):
    path.mkdir(parents=True, exist_ok=True)
    regime = {"intercept": [mu, mu], "prior_cpi_mom": [0.0, 0.0]}
    artifact = {
        "indicator": "CPI",
        "n_draws": 2,
        "feature_names": ["prior_cpi_mom"],
        "regimes": [regime, regime],
        "regime_probs": [1.0, 0.0],
        "is_distributional": distributional,
        "sigma_constant": True,
        "sigma_regimes": [{"intercept": [math.log(0.1)] * 2}] * 2,
        "target_contract": target,
        "training_provenance": provenance,
    }
    (path / "posterior.json").write_text(json.dumps(artifact))


def _predict(model, cid, **context):
    meta = EconomicsContractParser().parse(cid)
    return model.predict_full(cid, meta, **context)


@pytest.mark.parametrize("location", ["bayesian", "bayesian/per_indicator/cpi"])
@pytest.mark.parametrize("ticker", ["KXCPI-26JUL-T0.3", "KXFEDDECISION-26SEP-H25"])
def test_untyped_legacy_artifact_cannot_launder_a_target_through_rules(tmp_path, location, ticker):
    if "FED" in ticker and "per_indicator" in location:
        location = "bayesian/per_indicator/fed_decision"
    _posterior(tmp_path / location)
    model = EconomicsPredictionModel(str(tmp_path))
    model._extractor.extract = lambda *a, **k: {"prior_cpi_mom": 0.3}
    result = _predict(model, ticker)
    assert result["probability"] == 0.5
    assert result["confidence"] == 0.0
    assert result.get("refusal_reason") == "incompatible_target_artifact"


@pytest.mark.parametrize("provenance", ["", "synthetic", "fred_revised"])
def test_target_label_without_original_release_training_is_insufficient(tmp_path, provenance):
    _posterior(
        tmp_path / "bayesian/per_indicator/cpi",
        target=CPI_MOM_TARGET,
        provenance=provenance,
        mu=0.3,
    )
    model = EconomicsPredictionModel(str(tmp_path))
    model._extractor.extract = lambda *a, **k: {"prior_cpi_mom": 0.3}
    assert _predict(model, "KXCPI-26JUL-T0.3")["confidence"] == 0.0


def test_compatible_monthly_expert_loads_without_global_posterior(tmp_path):
    _posterior(
        tmp_path / "bayesian/per_indicator/cpi",
        target=CPI_MOM_TARGET,
        provenance="bls_original_release",
        mu=0.3,
    )
    model = EconomicsPredictionModel(str(tmp_path))
    model._extractor.extract = lambda *a, **k: {"prior_cpi_mom": 0.2}
    result = _predict(model, "KXCPI-26JUL-T0.3")
    assert result["probability"] == pytest.approx(0.3085375387)
    assert result["confidence"] > 0
    assert result["target_contract"] == CPI_MOM_TARGET


def test_broken_selected_posterior_cannot_silently_activate_rule_baseline(tmp_path):
    path = tmp_path / "bayesian/per_indicator/cpi"
    path.mkdir(parents=True)
    (path / "posterior.json").write_text("broken")
    model = EconomicsPredictionModel(str(tmp_path))
    model._extractor.extract = lambda *a, **k: {"prior_cpi_mom": 0.3}
    assert _predict(model, "KXCPI-26JUL-T0.3")["refusal_reason"] == "incompatible_target_artifact"


def test_target_identity_and_provenance_survive_expert_save_load(tmp_path):
    _posterior(
        tmp_path / "source", target=CPI_MOM_TARGET, provenance="bls_original_release", mu=0.2
    )
    expert = EconomicsBayesianExpert.load(tmp_path / "source")
    expert.save(tmp_path / "saved")
    restored = EconomicsBayesianExpert.load(tmp_path / "saved")
    assert restored.target_contract == CPI_MOM_TARGET
    assert restored.training_provenance == "bls_original_release"


def test_annual_inputs_alone_cannot_price_a_monthly_contract():
    model = EconomicsPredictionModel()
    model._extractor.extract = lambda *a, **k: {
        "prior_cpi_yoy": 3.0,
        "cpinow_estimate": 2.8,
        "consensus_estimate": 2.9,
    }
    result = _predict(model, "KXCPI-26JUL-T0.3")
    assert result["confidence"] == 0.0
    assert result.get("refusal_reason") == "missing_monthly_cpi_inputs"


@pytest.mark.parametrize("mu,strike", [(0.3, 0.3), (-0.1, -0.1)])
def test_monthly_rule_baseline_prices_reported_bins(mu, strike):
    model = EconomicsPredictionModel()
    model._extractor.extract = lambda *a, **k: {"prior_cpi_mom": mu, "prior_cpi_yoy": 3.0}
    result = _predict(model, f"KXCPI-26JUL-T{strike}")
    assert result["probability"] == pytest.approx(0.3384611195)
    assert result["_model_feature_names"] == ("prior_cpi_mom",)


def test_fed_rules_form_one_partition_and_do_not_use_any_cut_for_each_cut_bucket():
    model = EconomicsPredictionModel()
    features = {
        "yield_curve": -0.8,
        "rate_momentum": -0.3,
        "vix": 32.0,
        "fed_funds_rate": 5.2,
        "breakeven_10y": 2.5,
    }
    model._extractor.extract = lambda *a, **k: features
    before = [_predict(model, f"KXFEDDECISION-26SEP-{s}")["probability"] for s in FED_CATEGORIES]
    features["fedwatch_cut_prob"] = 0.99
    after = [_predict(model, f"KXFEDDECISION-26SEP-{s}")["probability"] for s in FED_CATEGORIES]
    assert sum(before) == pytest.approx(1)
    assert after == before
    assert before[3] != before[4]


def test_fed_same_meeting_exact_bucket_blend_preserves_partition():
    model = EconomicsPredictionModel()
    model._extractor.extract = lambda *a, **k: {}
    probs = dict(zip(FED_CATEGORIES, [0.4, 0.1, 0.05, 0.3, 0.15], strict=True))
    context = {
        "fedwatch_categories": {
            "event_ticker": "KXFEDDECISION-26SEP",
            "target_contract": FED_DELTA_TARGET,
            "probabilities": probs,
        }
    }
    base = {s: _predict(model, f"KXFEDDECISION-26SEP-{s}")["probability"] for s in FED_CATEGORIES}
    blended = {
        s: _predict(model, f"KXFEDDECISION-26SEP-{s}", **context)["probability"]
        for s in FED_CATEGORIES
    }
    assert sum(blended.values()) == pytest.approx(1)
    for suffix in FED_CATEGORIES:
        assert blended[suffix] == pytest.approx(0.3 * base[suffix] + 0.7 * probs[suffix])


@pytest.mark.parametrize(
    "event,probs",
    [
        ("KXFEDDECISION-26DEC", dict.fromkeys(FED_CATEGORIES, 0.2)),
        ("KXFEDDECISION-26SEP", {"H0": 1.0}),
        ("KXFEDDECISION-26SEP", dict.fromkeys(FED_CATEGORIES, float("nan"))),
    ],
)
def test_invalid_or_other_meeting_market_buckets_are_ignored(event, probs):
    model = EconomicsPredictionModel()
    model._extractor.extract = lambda *a, **k: {}
    cid = "KXFEDDECISION-26SEP-H0"
    base = _predict(model, cid)["probability"]
    result = _predict(
        model,
        cid,
        fedwatch_categories={
            "event_ticker": event,
            "target_contract": FED_DELTA_TARGET,
            "probabilities": probs,
        },
    )
    assert result["probability"] == base


def test_period_typed_original_prior_is_a_monthly_input():
    from sibyl.domains.economics.data.official_releases import CPIRelease

    prior = CPIRelease(
        2025,
        7,
        0.2,
        datetime(2025, 8, 12, 12, 30, tzinfo=UTC),
        "https://www.bls.gov/news.release/archives/cpi_08122025.htm",
        "0" * 64,
    )
    model = EconomicsPredictionModel()
    result = _predict(
        model, "KXCPI-25AUG-T0.3", cpi_prior_release=prior, as_of=datetime(2025, 9, 1, tzinfo=UTC)
    )
    assert result["features"]["prior_cpi_mom"] == 0.2
    assert result["confidence"] > 0
    early = _predict(
        model,
        "KXCPI-25AUG-T0.3",
        cpi_prior_release=prior,
        as_of=datetime(2025, 8, 12, 12, 29, tzinfo=UTC),
    )
    assert early["confidence"] == 0
    wrong_month = _predict(
        model, "KXCPI-25JUL-T0.3", cpi_prior_release=prior, as_of=datetime(2025, 9, 1, tzinfo=UTC)
    )
    assert wrong_month["confidence"] == 0
