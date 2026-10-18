"""Tests for per-indicator Bayesian expert loading and routing.

Validates that the EconomicsPredictionModel can:
1. Load per-indicator experts from per_indicator/{indicator}/posterior.json
2. Route bracket contracts to the correct per-indicator expert
3. Fall through to the global expert when no per-indicator expert exists
4. Handle single-regime (K=1 padded to K=2) artifacts correctly
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert

# --- Fixtures: synthetic posterior artifacts ---

CPI_FEATURE_NAMES = [
    "breakeven_10y",
    "breakeven_5y5y",
    "prior_cpi_yoy",
    "dxy",
    "hy_spread",
    "vix",
]

PAYROLLS_FEATURE_NAMES = [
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

GDP_FEATURE_NAMES = [
    "prior_gdp_qoq",
    "yield_curve",
    "ism_pmi",
    "icsa_level",
    "hy_spread",
    "vix",
]

GLOBAL_FEATURE_NAMES = [
    "fed_funds_rate",
    "breakeven_10y",
    "hy_spread",
    "vix",
    "dxy",
    "prior_value",
    "surprise_momentum",
    "yield_10y",
    "yield_2y",
    "yield_curve_slope",
    "ted_spread",
    "credit_spread_change",
    "pce_yoy",
    "initial_claims",
    "ism_manufacturing",
]


def _make_single_regime_artifact(
    feature_names: list[str],
    n_draws: int = 100,
    mu_intercept: float = 3.0,
    sigma: float = 0.5,
    indicator: str = "CPI",
    model_type: str = "stan_single_regime_cpi",
) -> dict[str, Any]:
    """Create a synthetic single-regime artifact (padded to K=2)."""
    rng = np.random.default_rng(42)
    len(feature_names)

    # Single regime: intercept draws around mu_intercept, beta draws near 0
    alpha_draws = rng.normal(mu_intercept, 0.1, size=n_draws).tolist()
    beta_draws = {name: rng.normal(0.0, 0.05, size=n_draws).tolist() for name in feature_names}
    log_sigma_draws = rng.normal(math.log(sigma), 0.05, size=n_draws).tolist()

    regime_data = {"intercept": alpha_draws, **beta_draws}
    sigma_data = {"intercept": log_sigma_draws}

    indicator_lower = indicator.lower()
    return {
        "model_type": model_type,
        "domain": "economics",
        "indicator": indicator,
        "version": 3,
        "is_distributional": True,
        "sigma_constant": True,
        "n_draws": n_draws,
        "n_regimes": 2,
        "n_regimes_actual": 1,
        "regime_names": [f"{indicator_lower}_model", f"{indicator_lower}_model_dup"],
        "feature_names": feature_names,
        "regimes": [regime_data, regime_data],  # Padded
        "sigma_regimes": [sigma_data, sigma_data],  # Padded
        "transition_matrix": [[1.0, 0.0], [0.0, 1.0]],
        "regime_probs": [1.0, 0.0],
        "diagnostics": {
            "rhat_max": 1.002,
            "rhat_mean": 1.001,
            "ess_bulk_min": 1500,
            "ess_bulk_median": 2000,
            "n_divergent": 0,
            "n_max_treedepth": 0,
        },
    }


def _make_global_artifact(
    feature_names: list[str],
    n_draws: int = 100,
) -> dict[str, Any]:
    """Create a synthetic 2-regime global artifact."""
    rng = np.random.default_rng(99)
    len(feature_names)

    regimes = []
    sigma_regimes = []
    for k in range(2):
        alpha = rng.normal(0.5 * (1 - 2 * k), 0.1, size=n_draws).tolist()
        betas = {name: rng.normal(0.0, 0.05, size=n_draws).tolist() for name in feature_names}
        regimes.append({"intercept": alpha, **betas})
        log_sig = rng.normal(-0.5, 0.05, size=n_draws).tolist()
        sigma_regimes.append({"intercept": log_sig})

    return {
        "model_type": "stan_regime_switching",
        "domain": "economics",
        "version": 3,
        "is_distributional": True,
        "sigma_constant": True,
        "n_draws": n_draws,
        "n_regimes": 2,
        "regime_names": ["hawkish", "dovish"],
        "feature_names": feature_names,
        "regimes": regimes,
        "sigma_regimes": sigma_regimes,
        "transition_matrix": [[0.95, 0.05], [0.05, 0.95]],
        "regime_probs": [0.5, 0.5],
        "diagnostics": {
            "rhat_max": 1.003,
            "rhat_mean": 1.001,
            "ess_bulk_min": 1200,
            "ess_bulk_median": 1800,
            "n_divergent": 0,
            "n_max_treedepth": 10,
        },
    }


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    """Create a model directory with global + per-indicator CPI/PAYROLLS/GDP experts."""
    # Global expert
    bayesian_dir = tmp_path / "bayesian"
    bayesian_dir.mkdir(parents=True)
    global_artifact = _make_global_artifact(GLOBAL_FEATURE_NAMES)
    (bayesian_dir / "posterior.json").write_text(json.dumps(global_artifact))

    # Per-indicator CPI expert
    cpi_dir = bayesian_dir / "per_indicator" / "cpi"
    cpi_dir.mkdir(parents=True)
    cpi_artifact = _make_single_regime_artifact(CPI_FEATURE_NAMES)
    (cpi_dir / "posterior.json").write_text(json.dumps(cpi_artifact))

    # Per-indicator PAYROLLS expert
    payrolls_dir = bayesian_dir / "per_indicator" / "payrolls"
    payrolls_dir.mkdir(parents=True)
    payrolls_artifact = _make_single_regime_artifact(
        PAYROLLS_FEATURE_NAMES,
        mu_intercept=200.0,
        sigma=100.0,
        indicator="PAYROLLS",
        model_type="stan_single_regime_payrolls",
    )
    (payrolls_dir / "posterior.json").write_text(json.dumps(payrolls_artifact))

    # Per-indicator GDP expert
    gdp_dir = bayesian_dir / "per_indicator" / "gdp"
    gdp_dir.mkdir(parents=True)
    gdp_artifact = _make_single_regime_artifact(
        GDP_FEATURE_NAMES,
        mu_intercept=2.0,
        sigma=2.0,
        indicator="GDP",
        model_type="stan_single_regime_gdp",
    )
    (gdp_dir / "posterior.json").write_text(json.dumps(gdp_artifact))

    return tmp_path


@pytest.fixture
def model_dir_global_only(tmp_path: Path) -> Path:
    """Model directory with only the global expert (no per-indicator)."""
    bayesian_dir = tmp_path / "bayesian"
    bayesian_dir.mkdir(parents=True)
    global_artifact = _make_global_artifact(GLOBAL_FEATURE_NAMES)
    (bayesian_dir / "posterior.json").write_text(json.dumps(global_artifact))
    return tmp_path


# --- Tests ---


class TestSingleRegimeArtifactLoading:
    """Test that K=1 (padded to K=2) artifacts load correctly."""

    def test_load_cpi_artifact(self, tmp_path: Path) -> None:
        cpi_dir = tmp_path / "cpi"
        cpi_dir.mkdir()
        artifact = _make_single_regime_artifact(CPI_FEATURE_NAMES)
        (cpi_dir / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(cpi_dir)
        assert expert.is_fitted
        assert expert.is_distributional
        assert expert.feature_names == CPI_FEATURE_NAMES

    def test_single_regime_predict_distribution(self, tmp_path: Path) -> None:
        """Single-regime model should produce reasonable (mu, sigma)."""
        cpi_dir = tmp_path / "cpi"
        cpi_dir.mkdir()
        artifact = _make_single_regime_artifact(
            CPI_FEATURE_NAMES,
            mu_intercept=3.0,
            sigma=0.5,
        )
        (cpi_dir / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(cpi_dir)
        features = {name: 0.0 for name in CPI_FEATURE_NAMES}
        mu, sigma = expert.predict_distribution(features, CPI_FEATURE_NAMES)

        # With zero features, mu ≈ intercept ≈ 3.0, sigma ≈ 0.5
        assert 2.5 < mu < 3.5, f"Expected mu near 3.0, got {mu}"
        assert 0.3 < sigma < 0.8, f"Expected sigma near 0.5, got {sigma}"

    def test_single_regime_predict_bracket(self, tmp_path: Path) -> None:
        """Bracket pricing should work for the CPI model."""
        cpi_dir = tmp_path / "cpi"
        cpi_dir.mkdir()
        artifact = _make_single_regime_artifact(
            CPI_FEATURE_NAMES,
            mu_intercept=3.0,
            sigma=0.5,
        )
        (cpi_dir / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(cpi_dir)
        features = {name: 0.0 for name in CPI_FEATURE_NAMES}

        # P(CPI > 2.5) should be high when mu ≈ 3.0
        p_above = expert.predict_bracket(
            features,
            CPI_FEATURE_NAMES,
            lower=2.5,
        )
        assert p_above > 0.7, f"Expected P(CPI > 2.5) > 0.7, got {p_above}"

        # P(CPI > 4.0) should be low
        p_above_4 = expert.predict_bracket(
            features,
            CPI_FEATURE_NAMES,
            lower=4.0,
        )
        assert p_above_4 < 0.1, f"Expected P(CPI > 4.0) < 0.1, got {p_above_4}"

    def test_single_regime_probs_are_1_0(self, tmp_path: Path) -> None:
        """Regime probs should be [1.0, 0.0] for single-regime model."""
        cpi_dir = tmp_path / "cpi"
        cpi_dir.mkdir()
        artifact = _make_single_regime_artifact(CPI_FEATURE_NAMES)
        (cpi_dir / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(cpi_dir)
        probs = expert.regime_probs
        assert abs(probs[0] - 1.0) < 1e-6
        assert abs(probs[1] - 0.0) < 1e-6


class TestPayrollsArtifactLoading:
    """Test that PAYROLLS K=1 (padded to K=2) artifacts load correctly."""

    def test_load_payrolls_artifact(self, tmp_path: Path) -> None:
        d = tmp_path / "payrolls"
        d.mkdir()
        artifact = _make_single_regime_artifact(
            PAYROLLS_FEATURE_NAMES,
            mu_intercept=200.0,
            sigma=100.0,
            indicator="PAYROLLS",
            model_type="stan_single_regime_payrolls",
        )
        (d / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(d)
        assert expert.is_fitted
        assert expert.is_distributional
        assert expert.feature_names == PAYROLLS_FEATURE_NAMES

    def test_payrolls_predict_distribution(self, tmp_path: Path) -> None:
        d = tmp_path / "payrolls"
        d.mkdir()
        artifact = _make_single_regime_artifact(
            PAYROLLS_FEATURE_NAMES,
            mu_intercept=200.0,
            sigma=100.0,
            indicator="PAYROLLS",
            model_type="stan_single_regime_payrolls",
        )
        (d / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(d)
        features = {name: 0.0 for name in PAYROLLS_FEATURE_NAMES}
        mu, sigma = expert.predict_distribution(features, PAYROLLS_FEATURE_NAMES)

        # With zero features, mu ~ 200K, sigma ~ 100K
        assert 150.0 < mu < 250.0, f"Expected mu near 200, got {mu}"
        assert 50.0 < sigma < 200.0, f"Expected sigma near 100, got {sigma}"

    def test_payrolls_bracket_pricing(self, tmp_path: Path) -> None:
        d = tmp_path / "payrolls"
        d.mkdir()
        artifact = _make_single_regime_artifact(
            PAYROLLS_FEATURE_NAMES,
            mu_intercept=200.0,
            sigma=100.0,
            indicator="PAYROLLS",
            model_type="stan_single_regime_payrolls",
        )
        (d / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(d)
        features = {name: 0.0 for name in PAYROLLS_FEATURE_NAMES}

        # P(payrolls > 100K) should be high when mu ~ 200K
        p_above = expert.predict_bracket(features, PAYROLLS_FEATURE_NAMES, lower=100.0)
        assert p_above > 0.6, f"Expected P(payrolls > 100K) > 0.6, got {p_above}"

        # P(payrolls > 500K) should be low
        p_above_500 = expert.predict_bracket(features, PAYROLLS_FEATURE_NAMES, lower=500.0)
        assert p_above_500 < 0.1, f"Expected P(payrolls > 500K) < 0.1, got {p_above_500}"


class TestGDPArtifactLoading:
    """Test that GDP K=1 (padded to K=2) artifacts load correctly."""

    def test_load_gdp_artifact(self, tmp_path: Path) -> None:
        d = tmp_path / "gdp"
        d.mkdir()
        artifact = _make_single_regime_artifact(
            GDP_FEATURE_NAMES,
            mu_intercept=2.0,
            sigma=2.0,
            indicator="GDP",
            model_type="stan_single_regime_gdp",
        )
        (d / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(d)
        assert expert.is_fitted
        assert expert.is_distributional
        assert expert.feature_names == GDP_FEATURE_NAMES

    def test_gdp_predict_distribution(self, tmp_path: Path) -> None:
        d = tmp_path / "gdp"
        d.mkdir()
        artifact = _make_single_regime_artifact(
            GDP_FEATURE_NAMES,
            mu_intercept=2.0,
            sigma=2.0,
            indicator="GDP",
            model_type="stan_single_regime_gdp",
        )
        (d / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(d)
        features = {name: 0.0 for name in GDP_FEATURE_NAMES}
        mu, sigma = expert.predict_distribution(features, GDP_FEATURE_NAMES)

        # With zero features, mu ~ 2%, sigma ~ 2%
        assert 1.0 < mu < 3.0, f"Expected mu near 2.0, got {mu}"
        assert 1.0 < sigma < 4.0, f"Expected sigma near 2.0, got {sigma}"

    def test_gdp_bracket_pricing(self, tmp_path: Path) -> None:
        d = tmp_path / "gdp"
        d.mkdir()
        artifact = _make_single_regime_artifact(
            GDP_FEATURE_NAMES,
            mu_intercept=2.0,
            sigma=2.0,
            indicator="GDP",
            model_type="stan_single_regime_gdp",
        )
        (d / "posterior.json").write_text(json.dumps(artifact))

        expert = EconomicsBayesianExpert.load(d)
        features = {name: 0.0 for name in GDP_FEATURE_NAMES}

        # P(GDP > 0%) should be high when mu ~ 2%
        p_above_0 = expert.predict_bracket(features, GDP_FEATURE_NAMES, lower=0.0)
        assert p_above_0 > 0.7, f"Expected P(GDP > 0%) > 0.7, got {p_above_0}"

        # P(GDP > 8%) should be low
        p_above_8 = expert.predict_bracket(features, GDP_FEATURE_NAMES, lower=8.0)
        assert p_above_8 < 0.05, f"Expected P(GDP > 8%) < 0.05, got {p_above_8}"


class TestPerIndicatorModelLoading:
    """Test loading per-indicator experts from model directory."""

    def test_model_loads_all_experts(self, model_dir: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        assert model._bayesian_expert is not None
        assert model._bayesian_expert.is_fitted
        for indicator in ("CPI", "PAYROLLS", "GDP"):
            assert indicator in model._per_indicator_experts
            assert model._per_indicator_experts[indicator].is_fitted

    def test_model_without_per_indicator(self, model_dir_global_only: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir_global_only))
        assert model._bayesian_expert is not None
        assert len(model._per_indicator_experts) == 0

    def test_per_indicator_has_cpi_features(self, model_dir: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        cpi_expert = model._per_indicator_experts["CPI"]
        assert cpi_expert.feature_names == CPI_FEATURE_NAMES

    def test_per_indicator_has_payrolls_features(self, model_dir: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        payrolls_expert = model._per_indicator_experts["PAYROLLS"]
        assert payrolls_expert.feature_names == PAYROLLS_FEATURE_NAMES

    def test_per_indicator_has_gdp_features(self, model_dir: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        gdp_expert = model._per_indicator_experts["GDP"]
        assert gdp_expert.feature_names == GDP_FEATURE_NAMES

    def test_global_has_global_features(self, model_dir: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        global_expert = model._bayesian_expert
        assert global_expert.feature_names == GLOBAL_FEATURE_NAMES


class TestPerIndicatorRouting:
    """Test that predict_full routes to per-indicator expert correctly."""

    def test_a_kxcpi_bracket_is_refused_not_routed_to_the_yoy_expert(self, model_dir: Path) -> None:
        """KXCPI settles on the MoM change; the CPI expert is fit on YoY (#2593).

        Venue-shaped: KXCPI-26OCT-T0.2 is strike_type ``greater``, floor 0.2. It used
        to route here and saturate at the clamp; now nothing prices it and the expert
        is never asked."""
        from sibyl.domains.base import ContractMetadata, PredictionRefusedError
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))

        metadata = ContractMetadata(
            domain="economics",
            contract_type="cpi",
            raw_id="KXCPI-26OCT-T0.2",
            extra={"indicator": "CPI", "threshold": 0.2, "direction": "above"},
        )
        expert = model._per_indicator_experts["CPI"]
        with (
            patch.object(
                model._extractor, "extract", return_value={name: 0.0 for name in CPI_FEATURE_NAMES}
            ),
            patch.object(expert, "predict_bracket", side_effect=AssertionError("asked")),
            pytest.raises(PredictionRefusedError, match="unit_mismatch"),
        ):
            model.predict_full("KXCPI-26OCT-T0.2", metadata)

    def test_payrolls_bracket_routes_to_per_indicator(self, model_dir: Path) -> None:
        """PAYROLLS bracket contract should use the PAYROLLS-specific expert."""
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))

        metadata = ContractMetadata(
            domain="economics",
            contract_type="binary",
            raw_id="KXPAYROLLS-26APR-T150",
            extra={"indicator": "PAYROLLS", "threshold": 150.0, "direction": "above"},
        )

        context = {
            "macro_data": {},
            "nowcast_data": {},
            "fedwatch_data": None,
            "fed_llm_data": None,
        }

        with patch.object(
            model._extractor, "extract", return_value={name: 0.0 for name in PAYROLLS_FEATURE_NAMES}
        ):
            result = model.predict_full("KXPAYROLLS-26APR-T150", metadata, context=context)

        assert result is not None
        assert "per_indicator_bayesian_payrolls" in result.get("model_type", "")

    def test_gdp_bracket_routes_to_per_indicator(self, model_dir: Path) -> None:
        """GDP bracket contract should use the GDP-specific expert."""
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))

        metadata = ContractMetadata(
            domain="economics",
            contract_type="binary",
            raw_id="KXGDP-26Q1-T2.0",
            extra={"indicator": "GDP", "threshold": 2.0, "direction": "above"},
        )

        context = {
            "macro_data": {},
            "nowcast_data": {},
            "fedwatch_data": None,
            "fed_llm_data": None,
        }

        with patch.object(
            model._extractor, "extract", return_value={name: 0.0 for name in GDP_FEATURE_NAMES}
        ):
            result = model.predict_full("KXGDP-26Q1-T2.0", metadata, context=context)

        assert result is not None
        assert "per_indicator_bayesian_gdp" in result.get("model_type", "")

    def test_unknown_indicator_falls_through(self, model_dir: Path) -> None:
        """Unknown indicator should NOT use any per-indicator expert."""
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))

        metadata = ContractMetadata(
            domain="economics",
            contract_type="binary",
            raw_id="KXUNKNOWN-26Q1-T5.0",
            extra={"indicator": "UNKNOWN", "threshold": 5.0, "direction": "above"},
        )

        context = {
            "macro_data": {},
            "nowcast_data": {},
            "fedwatch_data": None,
            "fed_llm_data": None,
        }

        with patch.object(
            model._extractor, "extract", return_value={name: 0.0 for name in GLOBAL_FEATURE_NAMES}
        ):
            result = model.predict_full("KXUNKNOWN-26Q1-T5.0", metadata, context=context)

        model_type = result.get("model_type", "")
        assert "per_indicator" not in model_type


class TestFeatureCacheIntegration:
    """Test that prediction features are cached for settlement-time use."""

    def test_features_cached_after_predict(self, model_dir: Path) -> None:
        # GDP, venue-shaped: a KXCPI contract is refused before anything is cached (#2593).
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        metadata = ContractMetadata(
            domain="economics",
            contract_type="gdp",
            raw_id="KXGDP-26OCT30-T2.0",
            extra={"indicator": "GDP", "threshold": 2.0, "direction": "above"},
        )

        test_features = {name: 1.5 for name in GDP_FEATURE_NAMES}
        context = {
            "macro_data": {},
            "nowcast_data": {},
            "fedwatch_data": None,
            "fed_llm_data": None,
        }

        with patch.object(model._extractor, "extract", return_value=test_features):
            model.predict_full("KXGDP-26OCT30-T2.0", metadata, context=context)

        cached = model.get_cached_features("KXGDP-26OCT30-T2.0")
        assert cached is not None
        assert cached == test_features

    def test_cache_ttl_expiry(self, model_dir: Path) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        model.cache_features("test_contract", {"x": 1.0})

        # Should be cached
        assert model.get_cached_features("test_contract") is not None

        # Simulate TTL expiry by backdating the timestamp
        ts, feats = model._prediction_cache["test_contract"]
        model._prediction_cache["test_contract"] = (
            ts - model._CACHE_TTL_SECONDS - 1,
            feats,
        )
        assert model.get_cached_features("test_contract") is None
