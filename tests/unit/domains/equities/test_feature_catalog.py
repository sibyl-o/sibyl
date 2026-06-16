"""Equities computable-feature catalog oracle."""

from __future__ import annotations

import json

from sibyl.domains.equities.feature_catalog import (
    equities_feature_catalog,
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
