"""Tests for predictor shrinkage applier."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.predictor_shrinkage import (
    PEER_REVIEWED_PREDICTORS,
    PredictorCategory,
    PredictorShrinkageApplier,
    PredictorShrinkageConfig,
    ShrinkageResult,
)

# ---------------------------------------------------------------------------
# PredictorCategory
# ---------------------------------------------------------------------------


class TestPredictorCategory:
    def test_values(self):
        assert PredictorCategory.PEER_REVIEWED == "peer_reviewed"
        assert PredictorCategory.DATA_MINED == "data_mined"
        assert PredictorCategory.UNKNOWN == "unknown"

    def test_is_str(self):
        assert isinstance(PredictorCategory.PEER_REVIEWED, str)

    def test_members(self):
        assert len(PredictorCategory) == 3


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self):
        cfg = PredictorShrinkageConfig()
        assert cfg.peer_reviewed_shrink == 1.0
        assert cfg.data_mined_shrink == 0.6
        assert cfg.unknown_shrink == 0.8
        assert cfg.min_importance == pytest.approx(1e-6)

    def test_custom(self):
        cfg = PredictorShrinkageConfig(
            peer_reviewed_shrink=0.9,
            data_mined_shrink=0.3,
            unknown_shrink=0.5,
            min_importance=0.01,
        )
        assert cfg.peer_reviewed_shrink == 0.9
        assert cfg.data_mined_shrink == 0.3
        assert cfg.unknown_shrink == 0.5
        assert cfg.min_importance == 0.01

    def test_frozen(self):
        cfg = PredictorShrinkageConfig()
        with pytest.raises(AttributeError):
            cfg.peer_reviewed_shrink = 0.5  # type: ignore[misc]


# ---------------------------------------------------------------------------
# ShrinkageResult
# ---------------------------------------------------------------------------


class TestShrinkageResult:
    def test_defaults(self):
        r = ShrinkageResult()
        assert r.original_importances == {}
        assert r.shrunk_importances == {}
        assert r.categories == {}
        assert r.n_peer_reviewed == 0
        assert r.n_data_mined == 0
        assert r.n_unknown == 0

    def test_mutable(self):
        r = ShrinkageResult()
        r.n_peer_reviewed = 5
        assert r.n_peer_reviewed == 5


# ---------------------------------------------------------------------------
# Categorize features
# ---------------------------------------------------------------------------


class TestCategorizeFeatures:
    def setup_method(self):
        self.applier = PredictorShrinkageApplier()

    def test_known_feature_exact(self):
        cats = self.applier.categorize_features(["momentum"])
        assert cats["momentum"] == PredictorCategory.PEER_REVIEWED

    def test_known_feature_substring(self):
        """Feature name containing a catalog entry should be PEER_REVIEWED."""
        cats = self.applier.categorize_features(["rolling_momentum_21d"])
        assert cats["rolling_momentum_21d"] == PredictorCategory.PEER_REVIEWED

    def test_known_feature_case_insensitive(self):
        cats = self.applier.categorize_features(["Dividend_Yield"])
        assert cats["Dividend_Yield"] == PredictorCategory.PEER_REVIEWED

    def test_unknown_feature(self):
        cats = self.applier.categorize_features(["obscure_xyz_signal"])
        assert cats["obscure_xyz_signal"] == PredictorCategory.DATA_MINED

    def test_mixed_features(self):
        cats = self.applier.categorize_features(
            ["momentum", "roe", "my_custom_signal", "beta_regime"]
        )
        assert cats["momentum"] == PredictorCategory.PEER_REVIEWED
        assert cats["roe"] == PredictorCategory.PEER_REVIEWED
        assert cats["my_custom_signal"] == PredictorCategory.DATA_MINED
        assert cats["beta_regime"] == PredictorCategory.PEER_REVIEWED

    def test_empty(self):
        cats = self.applier.categorize_features([])
        assert cats == {}

    def test_catalog_has_expected_size(self):
        assert len(PEER_REVIEWED_PREDICTORS) == 29


# ---------------------------------------------------------------------------
# Apply shrinkage
# ---------------------------------------------------------------------------


class TestApplyShrinkage:
    def setup_method(self):
        self.applier = PredictorShrinkageApplier()

    def test_basic(self):
        importances = {"momentum": 0.10, "obscure_signal": 0.05}
        result = self.applier.apply_shrinkage(importances)
        # momentum is peer-reviewed → shrink=1.0 → 0.10
        assert result.shrunk_importances["momentum"] == pytest.approx(0.10)
        # obscure_signal is data-mined → shrink=0.6 → 0.03
        assert result.shrunk_importances["obscure_signal"] == pytest.approx(0.03)
        assert result.n_peer_reviewed == 1
        assert result.n_data_mined == 1
        assert result.n_unknown == 0

    def test_auto_categorize(self):
        """Without explicit categories, auto-categorization should work."""
        importances = {"roe": 0.20, "xyz": 0.10}
        result = self.applier.apply_shrinkage(importances)
        assert result.categories["roe"] == PredictorCategory.PEER_REVIEWED
        assert result.categories["xyz"] == PredictorCategory.DATA_MINED

    def test_explicit_categories(self):
        """Passing explicit categories overrides auto-categorization."""
        importances = {"feat_a": 0.10, "feat_b": 0.10}
        cats = {
            "feat_a": PredictorCategory.PEER_REVIEWED,
            "feat_b": PredictorCategory.UNKNOWN,
        }
        result = self.applier.apply_shrinkage(importances, categories=cats)
        assert result.shrunk_importances["feat_a"] == pytest.approx(0.10)
        assert result.shrunk_importances["feat_b"] == pytest.approx(0.08)
        assert result.n_peer_reviewed == 1
        assert result.n_unknown == 1

    def test_min_importance_floor(self):
        """Very small importances should be floored at min_importance."""
        cfg = PredictorShrinkageConfig(data_mined_shrink=0.01, min_importance=0.001)
        applier = PredictorShrinkageApplier(config=cfg)
        importances = {"tiny_signal": 0.001}
        result = applier.apply_shrinkage(importances)
        # 0.001 * 0.01 = 0.00001 → floored to 0.001
        assert result.shrunk_importances["tiny_signal"] == pytest.approx(0.001)

    def test_empty_importances(self):
        result = self.applier.apply_shrinkage({})
        assert result.shrunk_importances == {}
        assert result.n_peer_reviewed == 0
        assert result.n_data_mined == 0
        assert result.n_unknown == 0

    def test_original_importances_preserved(self):
        importances = {"beta": 0.15}
        result = self.applier.apply_shrinkage(importances)
        assert result.original_importances["beta"] == 0.15

    def test_unknown_category_fallback(self):
        """Feature present in importances but missing from categories dict
        should get UNKNOWN shrinkage."""
        importances = {"feat_x": 0.10}
        cats: dict[str, PredictorCategory] = {}  # no entry for feat_x
        result = self.applier.apply_shrinkage(importances, categories=cats)
        assert result.shrunk_importances["feat_x"] == pytest.approx(0.08)
        assert result.n_unknown == 1


# ---------------------------------------------------------------------------
# Get effective weights
# ---------------------------------------------------------------------------


class TestGetEffectiveWeights:
    def setup_method(self):
        self.applier = PredictorShrinkageApplier()

    def test_peer_reviewed_weight(self):
        weights = self.applier.get_effective_weights(["momentum"])
        assert weights["momentum"] == pytest.approx(1.0)

    def test_data_mined_weight(self):
        weights = self.applier.get_effective_weights(["custom_signal"])
        assert weights["custom_signal"] == pytest.approx(0.6)

    def test_mixed_weights(self):
        weights = self.applier.get_effective_weights(
            ["dividend_yield", "magic_number"]
        )
        assert weights["dividend_yield"] == pytest.approx(1.0)
        assert weights["magic_number"] == pytest.approx(0.6)

    def test_custom_config_weights(self):
        cfg = PredictorShrinkageConfig(
            peer_reviewed_shrink=0.9, data_mined_shrink=0.4
        )
        applier = PredictorShrinkageApplier(config=cfg)
        weights = applier.get_effective_weights(["roe", "xyz"])
        assert weights["roe"] == pytest.approx(0.9)
        assert weights["xyz"] == pytest.approx(0.4)
