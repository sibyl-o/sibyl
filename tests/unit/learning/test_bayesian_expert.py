"""Tests for BayesianExpert base class."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert, _sigmoid

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_expert(
    n_draws: int = 100,
    n_features: int = 3,
    seed: int = 42,
) -> BayesianExpert:
    """Create a BayesianExpert with synthetic posterior draws."""
    rng = np.random.default_rng(seed)
    feature_names = [f"feat_{i}" for i in range(n_features)]
    intercept_draws = rng.normal(0, 0.5, size=n_draws)
    coef_draws = rng.normal(0, 1.0, size=(n_draws, n_features))

    return BayesianExpert(
        model_type="test_logistic",
        domain="test",
        n_draws=n_draws,
        feature_names=feature_names,
        intercept_draws=intercept_draws,
        coef_draws=coef_draws,
        diagnostics={"rhat_max": 1.01, "ess_bulk_min": 800},
    )


def _make_features(n_features: int = 3) -> dict[str, float]:
    """Create a sample feature dict."""
    return {f"feat_{i}": float(i + 1) for i in range(n_features)}


# ---------------------------------------------------------------------------
# Tests: Core functionality
# ---------------------------------------------------------------------------


class TestBayesianExpertPredict:
    def test_predict_single_returns_probability(self):
        expert = _make_expert()
        prob = expert.predict_single(_make_features(), ["feat_0", "feat_1", "feat_2"])
        assert 0.0 <= prob <= 1.0

    def test_predict_single_unfitted_raises(self):
        expert = BayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.predict_single({"x": 1.0}, ["x"])

    def test_predict_proba_batch(self):
        expert = _make_expert()
        X = np.array([[1.0, 2.0, 3.0], [0.5, 1.5, 2.5]])
        probs = expert.predict_proba(X)
        assert probs.shape == (2,)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_predict_proba_unfitted_raises(self):
        expert = BayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.predict_proba(np.array([[1.0]]))

    def test_predict_single_missing_feature_uses_zero(self):
        expert = _make_expert()
        # Only provide 1 of 3 features
        prob = expert.predict_single({"feat_0": 1.0}, ["feat_0", "feat_1", "feat_2"])
        assert 0.0 <= prob <= 1.0

    def test_predict_deterministic_with_same_draws(self):
        expert = _make_expert(seed=42)
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        p1 = expert.predict_single(features, names)
        p2 = expert.predict_single(features, names)
        assert p1 == p2


class TestBayesianExpertCredibleInterval:
    def test_credible_interval_bounds(self):
        expert = _make_expert()
        lo, hi = expert.credible_interval(_make_features(), ["feat_0", "feat_1", "feat_2"])
        assert 0.0 <= lo <= hi <= 1.0

    def test_credible_interval_contains_mean(self):
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        mean_prob = expert.predict_single(features, names)
        lo, hi = expert.credible_interval(features, names, alpha=0.05)
        assert lo <= mean_prob <= hi

    def test_credible_interval_wider_with_more_uncertainty(self):
        # Expert with high-variance draws should have wider CI
        rng = np.random.default_rng(42)
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]

        # Low variance expert
        expert_low = BayesianExpert(
            model_type="test",
            domain="test",
            n_draws=100,
            feature_names=names,
            intercept_draws=rng.normal(0, 0.01, size=100),
            coef_draws=rng.normal(0, 0.01, size=(100, 3)),
        )
        lo1, hi1 = expert_low.credible_interval(features, names)

        # High variance expert
        expert_high = BayesianExpert(
            model_type="test",
            domain="test",
            n_draws=100,
            feature_names=names,
            intercept_draws=rng.normal(0, 5.0, size=100),
            coef_draws=rng.normal(0, 5.0, size=(100, 3)),
        )
        lo2, hi2 = expert_high.credible_interval(features, names)

        assert (hi2 - lo2) >= (hi1 - lo1)

    def test_credible_interval_unfitted_raises(self):
        expert = BayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.credible_interval({"x": 1.0}, ["x"])


class TestBayesianExpertLivePosterior:
    """roadmap B2 — drift-aware live posterior interval."""

    def test_drift_scale_one_matches_credible_interval(self):
        # Parity guarantee: drift_scale == 1.0 must equal the static interval.
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        lo_static, hi_static = expert.credible_interval(features, names, alpha=0.05)
        lo_live, hi_live = expert.credible_interval_live(
            features, names, alpha=0.05, drift_scale=1.0
        )
        assert lo_live == pytest.approx(lo_static, abs=1e-12)
        assert hi_live == pytest.approx(hi_static, abs=1e-12)

    def test_drift_widens_interval(self):
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        lo1, hi1 = expert.credible_interval_live(features, names, drift_scale=1.0)
        lo2, hi2 = expert.credible_interval_live(features, names, drift_scale=2.0)
        # Wider (or equal at the [0,1] clip boundary), never narrower.
        assert (hi2 - lo2) >= (hi1 - lo1)

    def test_interval_stays_in_unit_range(self):
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        lo, hi = expert.credible_interval_live(features, names, drift_scale=10.0)
        assert 0.0 <= lo <= hi <= 1.0

    def test_predict_live_point_is_drift_invariant(self):
        # Widening inflates dispersion, not the posterior mean.
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        point_single = expert.predict_single(features, names)
        point1, _, _ = expert.predict_live(features, names, drift_scale=1.0)
        point2, _, _ = expert.predict_live(features, names, drift_scale=3.0)
        assert point1 == pytest.approx(point_single, abs=1e-12)
        assert point2 == pytest.approx(point_single, abs=1e-12)

    def test_predict_live_interval_brackets_point(self):
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        point, lo, hi = expert.predict_live(features, names, drift_scale=1.5)
        assert lo <= point <= hi

    def test_drift_scale_below_one_raises(self):
        expert = _make_expert()
        with pytest.raises(ValueError, match="drift_scale must be"):
            expert.credible_interval_live(
                _make_features(), ["feat_0", "feat_1", "feat_2"], drift_scale=0.5
            )

    def test_live_unfitted_raises(self):
        expert = BayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.credible_interval_live({"x": 1.0}, ["x"])


class TestBayesianExpertOnObservation:
    def test_on_observation_is_noop(self):
        expert = _make_expert()
        # Should not raise
        expert.on_observation(1.0, 0.7)

    def test_on_observation_unfitted_is_noop(self):
        expert = BayesianExpert()
        # Should not raise even when unfitted
        expert.on_observation(1.0, 0.5)


class TestBayesianExpertProperties:
    def test_is_fitted(self):
        expert = _make_expert()
        assert expert.is_fitted is True

    def test_not_fitted_default(self):
        expert = BayesianExpert()
        assert expert.is_fitted is False

    def test_model_type(self):
        expert = _make_expert()
        assert expert.model_type == "test_logistic"

    def test_domain(self):
        expert = _make_expert()
        assert expert.domain == "test"

    def test_n_draws(self):
        expert = _make_expert(n_draws=200)
        assert expert.n_draws == 200

    def test_feature_names(self):
        expert = _make_expert(n_features=5)
        assert expert.feature_names == [f"feat_{i}" for i in range(5)]

    def test_diagnostics(self):
        expert = _make_expert()
        diag = expert.diagnostics
        assert diag["rhat_max"] == 1.01
        assert diag["ess_bulk_min"] == 800


# ---------------------------------------------------------------------------
# Tests: Persistence
# ---------------------------------------------------------------------------


class TestBayesianExpertPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path):
        expert = _make_expert(n_draws=50, n_features=4)
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert loaded.n_draws == 50
        assert loaded.feature_names == expert.feature_names
        assert loaded.model_type == expert.model_type
        assert loaded.domain == expert.domain
        assert loaded.diagnostics == expert.diagnostics

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_expert()
        features = _make_features()
        names = ["feat_0", "feat_1", "feat_2"]
        p_before = expert.predict_single(features, names)

        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, names)

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)

    def test_save_unfitted_raises(self, tmp_path: Path):
        expert = BayesianExpert()
        with pytest.raises(ValueError, match="Cannot save unfitted"):
            expert.save(tmp_path / "model")

    def test_load_missing_file_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            BayesianExpert.load(tmp_path / "nonexistent")

    def test_save_creates_directory(self, tmp_path: Path):
        expert = _make_expert()
        deep_path = tmp_path / "a" / "b" / "c"
        expert.save(deep_path)
        assert (deep_path / "posterior.json").exists()

    def test_artifact_json_format(self, tmp_path: Path):
        expert = _make_expert(n_draws=10, n_features=2)
        expert.save(tmp_path / "model")

        with open(tmp_path / "model" / "posterior.json") as f:
            artifact = json.load(f)

        assert artifact["model_type"] == "test_logistic"
        assert artifact["domain"] == "test"
        assert artifact["n_draws"] == 10
        assert artifact["feature_names"] == ["feat_0", "feat_1"]
        assert len(artifact["fixed_effects"]["intercept"]) == 10
        assert len(artifact["fixed_effects"]["feat_0"]) == 10
        assert len(artifact["fixed_effects"]["feat_1"]) == 10

    def test_save_load_with_random_effects(self, tmp_path: Path):
        rng = np.random.default_rng(42)
        expert = BayesianExpert(
            model_type="test",
            domain="test",
            n_draws=20,
            feature_names=["x"],
            intercept_draws=rng.normal(0, 1, size=20),
            coef_draws=rng.normal(0, 1, size=(20, 1)),
            random_effects={
                "team": {
                    "KC": rng.normal(0, 0.5, size=20),
                    "BUF": rng.normal(0, 0.5, size=20),
                },
            },
        )
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert "team" in loaded.random_effects
        assert "KC" in loaded.random_effects["team"]
        assert "BUF" in loaded.random_effects["team"]
        assert len(loaded.random_effects["team"]["KC"]) == 20


# ---------------------------------------------------------------------------
# Tests: Sigmoid
# ---------------------------------------------------------------------------


class TestSigmoid:
    def test_sigmoid_zero(self):
        result = _sigmoid(np.array([0.0]))
        np.testing.assert_almost_equal(result, [0.5])

    def test_sigmoid_large_positive(self):
        result = _sigmoid(np.array([100.0]))
        np.testing.assert_almost_equal(result, [1.0])

    def test_sigmoid_large_negative(self):
        result = _sigmoid(np.array([-100.0]))
        np.testing.assert_almost_equal(result, [0.0])

    def test_sigmoid_symmetry(self):
        x = np.array([1.0, 2.0, 3.0])
        assert np.allclose(_sigmoid(x) + _sigmoid(-x), 1.0)

    def test_sigmoid_no_overflow(self):
        """Numerically stable sigmoid should not overflow."""
        x = np.array([1000.0, -1000.0])
        result = _sigmoid(x)
        assert np.all(np.isfinite(result))
        np.testing.assert_almost_equal(result, [1.0, 0.0])


# ---------------------------------------------------------------------------
# Tests: load() schema validation
# ---------------------------------------------------------------------------


def _write_artifact(tmp_path: Path, artifact: dict) -> Path:
    """Write a JSON artifact dict to tmp_path/posterior.json."""
    d = tmp_path / "model"
    d.mkdir(exist_ok=True)
    with open(d / "posterior.json", "w") as f:
        json.dump(artifact, f)
    return d


def _minimal_valid_artifact() -> dict:
    """Smallest valid artifact that load() accepts."""
    return {
        "feature_names": ["x"],
        "fixed_effects": {
            "intercept": [0.1, 0.2],
            "x": [0.3, 0.4],
        },
        "n_draws": 2,
    }


class TestBayesianExpertLoadValidation:
    def test_load_missing_keys(self, tmp_path: Path):
        art = {"feature_names": ["x"]}  # missing fixed_effects, n_draws
        d = _write_artifact(tmp_path, art)
        with pytest.raises(ValueError, match="missing required keys"):
            BayesianExpert.load(d)

    def test_load_missing_intercept(self, tmp_path: Path):
        art = _minimal_valid_artifact()
        del art["fixed_effects"]["intercept"]
        d = _write_artifact(tmp_path, art)
        with pytest.raises(ValueError, match="must contain 'intercept'"):
            BayesianExpert.load(d)

    def test_load_invalid_json(self, tmp_path: Path):
        d = tmp_path / "model"
        d.mkdir()
        (d / "posterior.json").write_text("{bad json")
        with pytest.raises(ValueError, match="Invalid JSON"):
            BayesianExpert.load(d)

    def test_load_bad_feature_names_type(self, tmp_path: Path):
        art = _minimal_valid_artifact()
        art["feature_names"] = "not_a_list"
        d = _write_artifact(tmp_path, art)
        with pytest.raises(ValueError, match="feature_names must be a list"):
            BayesianExpert.load(d)

    def test_load_bad_fixed_effects_type(self, tmp_path: Path):
        art = _minimal_valid_artifact()
        art["fixed_effects"] = [[1, 2], [3, 4]]
        d = _write_artifact(tmp_path, art)
        with pytest.raises(ValueError, match="fixed_effects must be a dict"):
            BayesianExpert.load(d)

    def test_load_rhat_warning(self, tmp_path: Path, caplog):
        art = _minimal_valid_artifact()
        art["diagnostics"] = {"max_rhat": 1.2}
        d = _write_artifact(tmp_path, art)
        with caplog.at_level(logging.WARNING, logger="sibyl.learning.bayesian_expert"):
            expert = BayesianExpert.load(d)
        assert expert.is_fitted
        # Threshold tightened to >1.01 (matches the export-side convergence gate).
        assert "Rhat" in caplog.text
        assert "1.2000" in caplog.text

    def test_load_ess_warning(self, tmp_path: Path, caplog):
        art = _minimal_valid_artifact()
        art["diagnostics"] = {"min_ess_ratio": 0.05}
        d = _write_artifact(tmp_path, art)
        with caplog.at_level(logging.WARNING, logger="sibyl.learning.bayesian_expert"):
            expert = BayesianExpert.load(d)
        assert expert.is_fitted
        assert "ESS ratio < 0.1" in caplog.text

    def test_load_no_diagnostics_no_warning(self, tmp_path: Path, caplog):
        art = _minimal_valid_artifact()
        # No diagnostics key at all
        d = _write_artifact(tmp_path, art)
        with caplog.at_level(logging.WARNING, logger="sibyl.learning.bayesian_expert"):
            BayesianExpert.load(d)
        assert "Rhat" not in caplog.text
        assert "ESS" not in caplog.text

    def test_load_good_diagnostics_no_warning(self, tmp_path: Path, caplog):
        art = _minimal_valid_artifact()
        art["diagnostics"] = {"max_rhat": 1.01, "min_ess_ratio": 0.5}
        d = _write_artifact(tmp_path, art)
        with caplog.at_level(logging.WARNING, logger="sibyl.learning.bayesian_expert"):
            BayesianExpert.load(d)
        assert "Rhat" not in caplog.text
        assert "ESS" not in caplog.text

    def test_load_minimal_valid(self, tmp_path: Path):
        art = _minimal_valid_artifact()
        d = _write_artifact(tmp_path, art)
        expert = BayesianExpert.load(d)
        assert expert.is_fitted
        assert expert.feature_names == ["x"]
        assert expert.n_draws == 2


# ---------------------------------------------------------------------------
# find_bayesian_artifact
# ---------------------------------------------------------------------------


class TestFindBayesianArtifact:
    """Resolves Bayesian artifact dir from co-located or sibling-dir layouts.

    Eliminates the silent loading bug where a domain's model.py only checked
    <model_dir>/bayesian/ but the artifact lived in a sibling directory like
    models/<domain>_bayesian_v1/.
    """

    def test_returns_none_when_no_artifact(self, tmp_path: Path) -> None:
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        result = find_bayesian_artifact(tmp_path / "model_v1")
        assert result is None

    def test_finds_colocated(self, tmp_path: Path) -> None:
        """Co-located <model_dir>/bayesian/posterior.json wins."""
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        model_dir = tmp_path / "model_v1"
        (model_dir / "bayesian").mkdir(parents=True)
        (model_dir / "bayesian" / "posterior.json").write_text("{}")

        result = find_bayesian_artifact(model_dir)
        assert result == model_dir / "bayesian"

    def test_finds_sibling(self, tmp_path: Path) -> None:
        """Sibling-dir fallback when no co-located artifact exists."""
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        model_dir = tmp_path / "models" / "model_v1"
        model_dir.mkdir(parents=True)
        sibling = tmp_path / "models" / "model_bayesian_v1" / "bayesian"
        sibling.mkdir(parents=True)
        (sibling / "posterior.json").write_text("{}")

        result = find_bayesian_artifact(model_dir, sibling_dirs=("model_bayesian_v1",))
        assert result == sibling

    def test_colocated_takes_precedence_over_sibling(self, tmp_path: Path) -> None:
        """If both exist, co-located wins (preferred path documented first)."""
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        model_dir = tmp_path / "models" / "model_v1"
        colocated = model_dir / "bayesian"
        colocated.mkdir(parents=True)
        (colocated / "posterior.json").write_text('{"colocated": true}')

        sibling = tmp_path / "models" / "model_bayesian_v1" / "bayesian"
        sibling.mkdir(parents=True)
        (sibling / "posterior.json").write_text('{"sibling": true}')

        result = find_bayesian_artifact(model_dir, sibling_dirs=("model_bayesian_v1",))
        assert result == colocated

    def test_first_matching_sibling_wins(self, tmp_path: Path) -> None:
        """When multiple siblings provided, first existing wins."""
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        model_dir = tmp_path / "models" / "model_v1"
        model_dir.mkdir(parents=True)

        # Only the second sibling has the artifact
        (tmp_path / "models" / "model_bayesian_v2" / "bayesian").mkdir(parents=True)
        (tmp_path / "models" / "model_bayesian_v2" / "bayesian" / "posterior.json").write_text("{}")

        result = find_bayesian_artifact(
            model_dir,
            sibling_dirs=("model_bayesian_v1", "model_bayesian_v2"),
        )
        assert result == tmp_path / "models" / "model_bayesian_v2" / "bayesian"

    def test_accepts_string_path(self, tmp_path: Path) -> None:
        """model_dir can be passed as str, not just Path."""
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        model_dir = tmp_path / "model_v1"
        (model_dir / "bayesian").mkdir(parents=True)
        (model_dir / "bayesian" / "posterior.json").write_text("{}")

        result = find_bayesian_artifact(str(model_dir))
        assert result == model_dir / "bayesian"

    def test_dir_without_posterior_json_is_skipped(self, tmp_path: Path) -> None:
        """A bayesian/ directory without posterior.json doesn't count."""
        from sibyl.learning.bayesian_expert import find_bayesian_artifact

        model_dir = tmp_path / "model_v1"
        (model_dir / "bayesian").mkdir(parents=True)
        # Note: no posterior.json written

        result = find_bayesian_artifact(model_dir)
        assert result is None
