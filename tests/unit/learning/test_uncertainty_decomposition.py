"""Tests for uncertainty decomposition."""

import json

import pytest

from sibyl.learning.uncertainty_decomposition import (
    UncertaintyConfig,
    UncertaintyDecomposer,
    UncertaintyEstimate,
)


class TestUncertaintyEstimate:
    """Test the frozen dataclass."""

    def test_fields(self):
        est = UncertaintyEstimate(0.1, 0.05, 0.15, 0.333, 0.9)
        assert est.aleatoric == 0.1
        assert est.epistemic == 0.05
        assert est.total == 0.15
        assert est.epistemic_ratio == 0.333
        assert est.kelly_scale == 0.9

    def test_frozen(self):
        est = UncertaintyEstimate(0.1, 0.05, 0.15, 0.333, 0.9)
        with pytest.raises(AttributeError):
            est.aleatoric = 0.2


class TestUncertaintyConfig:
    """Test config validation."""

    def test_defaults(self):
        cfg = UncertaintyConfig()
        assert cfg.epistemic_weight == 2.0
        assert cfg.min_scale == 0.3

    def test_negative_weight_rejected(self):
        with pytest.raises(ValueError, match="epistemic_weight"):
            UncertaintyConfig(epistemic_weight=-1.0)

    def test_zero_weight_accepted(self):
        cfg = UncertaintyConfig(epistemic_weight=0.0)
        assert cfg.epistemic_weight == 0.0

    def test_min_scale_zero_rejected(self):
        with pytest.raises(ValueError, match="min_scale"):
            UncertaintyConfig(min_scale=0.0)

    def test_min_scale_above_one_rejected(self):
        with pytest.raises(ValueError, match="min_scale"):
            UncertaintyConfig(min_scale=1.5)


class TestDecompose:
    """Test the core decomposition math."""

    def test_experts_agree_perfectly(self):
        """All experts give same prediction -> zero epistemic."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": 0.7, "b": 0.7, "c": 0.7})
        assert est.epistemic == pytest.approx(0.0, abs=1e-15)
        assert est.aleatoric == pytest.approx(0.7 * 0.3)
        assert est.total == pytest.approx(0.7 * 0.3)
        assert est.epistemic_ratio == pytest.approx(0.0, abs=1e-15)
        assert est.kelly_scale == 1.0  # No epistemic -> full sizing

    def test_experts_disagree(self):
        """Experts disagree -> positive epistemic."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": 0.9, "b": 0.1})
        # aleatoric = mean(0.9*0.1, 0.1*0.9) = 0.09
        assert est.aleatoric == pytest.approx(0.09)
        # epistemic = mean((0.9-0.5)^2, (0.1-0.5)^2) = mean(0.16, 0.16) = 0.16
        assert est.epistemic == pytest.approx(0.16)
        assert est.total == pytest.approx(0.25)
        assert est.epistemic_ratio == pytest.approx(0.64)
        # kelly_scale = max(0.3, 1.0 - 2.0 * 0.64) = max(0.3, -0.28) = 0.3
        assert est.kelly_scale == pytest.approx(0.3)

    def test_single_expert(self):
        """Single expert -> zero epistemic (no disagreement possible)."""
        d = UncertaintyDecomposer()
        est = d.decompose({"only": 0.6})
        assert est.epistemic == 0.0
        assert est.aleatoric == pytest.approx(0.6 * 0.4)
        assert est.kelly_scale == 1.0

    def test_all_predict_zero(self):
        """All predict 0 -> zero aleatoric, zero epistemic."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": 0.0, "b": 0.0})
        assert est.aleatoric == 0.0
        assert est.epistemic == 0.0
        assert est.total == 0.0
        assert est.epistemic_ratio == 0.0  # 0/0 -> 0
        assert est.kelly_scale == 1.0

    def test_all_predict_one(self):
        """All predict 1 -> zero aleatoric, zero epistemic."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": 1.0, "b": 1.0})
        assert est.aleatoric == 0.0
        assert est.epistemic == 0.0
        assert est.kelly_scale == 1.0

    def test_law_of_total_variance(self):
        """total = aleatoric + epistemic (law of total variance)."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": 0.3, "b": 0.7, "c": 0.5})
        assert est.total == pytest.approx(est.aleatoric + est.epistemic)

    def test_clamps_out_of_range_predictions(self):
        """Predictions outside [0,1] are clamped."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": -0.5, "b": 1.5})
        # Clamped to 0.0, 1.0: aleatoric = mean(0, 0) = 0
        assert est.aleatoric == 0.0
        # epistemic = mean((0-0.5)^2, (1-0.5)^2) = 0.25
        assert est.epistemic == pytest.approx(0.25)

    def test_moderate_disagreement_kelly_scale(self):
        """Moderate disagreement: kelly_scale between min and 1."""
        d = UncertaintyDecomposer()
        est = d.decompose({"a": 0.6, "b": 0.8})
        assert 0.3 < est.kelly_scale < 1.0

    def test_empty_predictions_rejected(self):
        """Empty dict raises ValueError."""
        d = UncertaintyDecomposer()
        with pytest.raises(ValueError, match="at least 1"):
            d.decompose({})


class TestKellyScale:
    """Test kelly_scale computation with different configs."""

    def test_zero_weight_always_full(self):
        """epistemic_weight=0 -> kelly_scale always 1.0."""
        d = UncertaintyDecomposer(UncertaintyConfig(epistemic_weight=0.0))
        est = d.decompose({"a": 0.9, "b": 0.1})
        assert est.kelly_scale == 1.0

    def test_high_weight_hits_floor(self):
        """High weight -> clamps to min_scale."""
        d = UncertaintyDecomposer(UncertaintyConfig(epistemic_weight=10.0))
        est = d.decompose({"a": 0.9, "b": 0.1})
        assert est.kelly_scale == pytest.approx(0.3)

    def test_custom_min_scale(self):
        """Custom min_scale is respected."""
        d = UncertaintyDecomposer(UncertaintyConfig(min_scale=0.5))
        est = d.decompose({"a": 0.9, "b": 0.1})
        assert est.kelly_scale >= 0.5


class TestDecomposeBatch:
    """Test batch decomposition."""

    def test_batch_matches_individual(self):
        d = UncertaintyDecomposer()
        batch = [
            {"a": 0.7, "b": 0.7},
            {"a": 0.9, "b": 0.1},
        ]
        results = d.decompose_batch(batch)
        assert len(results) == 2
        individual_0 = d.decompose(batch[0])
        individual_1 = d.decompose(batch[1])
        assert results[0].aleatoric == individual_0.aleatoric
        assert results[1].epistemic == individual_1.epistemic

    def test_empty_batch(self):
        d = UncertaintyDecomposer()
        assert d.decompose_batch([]) == []


class TestPersistence:
    """Test save/load roundtrip."""

    def test_roundtrip(self, tmp_path):
        cfg = UncertaintyConfig(epistemic_weight=3.0, min_scale=0.5)
        d = UncertaintyDecomposer(cfg)
        d.save(tmp_path / "unc.json")

        loaded = UncertaintyDecomposer.load(tmp_path / "unc.json")
        est_original = d.decompose({"a": 0.6, "b": 0.8})
        est_loaded = loaded.decompose({"a": 0.6, "b": 0.8})
        assert est_original.kelly_scale == est_loaded.kelly_scale

    def test_save_creates_dirs(self, tmp_path):
        d = UncertaintyDecomposer()
        d.save(tmp_path / "nested" / "dir" / "unc.json")
        assert (tmp_path / "nested" / "dir" / "unc.json").exists()

    def test_save_format(self, tmp_path):
        d = UncertaintyDecomposer()
        d.save(tmp_path / "unc.json")
        raw = json.loads((tmp_path / "unc.json").read_text())
        assert "epistemic_weight" in raw
        assert "min_scale" in raw
