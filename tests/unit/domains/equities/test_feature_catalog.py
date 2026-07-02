"""Equities computable-feature catalog oracle."""

from __future__ import annotations

import json

import pytest

from sibyl.domains.equities.feature_catalog import (
    assert_computable_additions,
    equities_feature_catalog,
    non_computable_additions,
    parent_features,
    under_used_features,
)


def test_catalog_is_union_of_extractor_and_parent(tmp_path):
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(
        json.dumps(["momentum_252d", "gkx_beta", "made_up_v7_only"])
    )
    cat = equities_feature_catalog(parent_model_dir=str(parent))
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    ext = set(EquitiesFeatureExtractor().feature_names())
    assert cat == ext | {"momentum_252d", "gkx_beta", "made_up_v7_only"}
    assert "made_up_v7_only" in cat  # v7-only names are included (the gkx_* case)
    assert len(cat) > 300  # real extractor catalog is ~325


def test_parent_features_is_the_v7_json(tmp_path):
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(json.dumps(["a", "b", "c"]))
    assert parent_features(parent_model_dir=str(parent)) == ["a", "b", "c"]


def test_under_used_excludes_parent_and_is_extractor_only(tmp_path):
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    ext = list(EquitiesFeatureExtractor().feature_names())
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    # parent = first 5 extractor features + one v7-only name
    (parent / "feature_names.json").write_text(json.dumps(ext[:5] + ["gkx_only_in_v7"]))
    uu = under_used_features(parent_model_dir=str(parent))
    assert set(uu) == set(ext) - set(ext[:5])  # extractor minus parent
    assert "gkx_only_in_v7" not in uu  # v7-only is not "addable"
    assert all(f not in ext[:5] for f in uu)  # excludes parent features
    assert uu == sorted(uu)  # deterministic order


# ── E1: hard-validate feature_additions at materialization ────────────


def _parent_with(tmp_path, names):
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(json.dumps(names))
    return str(parent)


def test_non_computable_flags_fictions_only(tmp_path):
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    real = next(iter(EquitiesFeatureExtractor().feature_names()))
    parent = _parent_with(tmp_path, ["v7_only_name"])
    # a real extractor column + a parent-trained name are computable; the fiction isn't
    bad = non_computable_additions([real, "v7_only_name", "totally_made_up_feat"], parent)
    assert bad == ["totally_made_up_feat"]


def test_assert_raises_on_a_fiction_naming_it(tmp_path):
    parent = _parent_with(tmp_path, ["v7_only_name"])
    with pytest.raises(ValueError, match="non-computable feature_additions"):
        assert_computable_additions(["v7_only_name", "made_up_xyz"], parent)


def test_assert_passes_real_additions_and_empty(tmp_path):
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    real = list(EquitiesFeatureExtractor().feature_names())[:2]
    parent = _parent_with(tmp_path, ["v7_only_name"])
    # real extractor columns + a parent-trained name all pass; empty is a no-op
    assert_computable_additions([*real, "v7_only_name"], parent)  # no raise
    assert_computable_additions([], parent)  # no additions → no-op
