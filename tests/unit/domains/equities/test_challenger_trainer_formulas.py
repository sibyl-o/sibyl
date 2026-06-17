"""Approach C-A: ChallengerSpec.formula_features + train-config threading."""

from __future__ import annotations

import json


def test_challenger_spec_carries_formula_features():
    from sibyl.research.tournament import ChallengerSpec

    s = ChallengerSpec(name="c", formula_features=[{"name": "x", "formula": "sign(a)"}])
    assert s.formula_features == [{"name": "x", "formula": "sign(a)"}]
    # default empty (back-compat)
    assert ChallengerSpec(name="d").formula_features == []


def test_build_config_includes_formula_name_and_derived(tmp_path):
    from sibyl.domains.equities.challenger_trainer import build_challenger_trainer_config

    parent = tmp_path / "equities_v7"
    parent.mkdir()
    feats = [f"f{i}" for i in range(12)]
    (parent / "feature_names.json").write_text(json.dumps(feats))
    out = tmp_path / "cand"
    cfg = build_challenger_trainer_config(
        parent_model_dir=str(parent),
        feature_additions=[],
        output_dir=str(out),
        formula_features=[{"name": "interaction", "formula": "ratio(f0, f1)"}],
    )
    allow = (out / "feature_allowlist.txt").read_text().split()
    assert "interaction" in allow  # formula name in allowlist → trainer keeps the column
    assert cfg.derived_formulas == [("interaction", "ratio(f0, f1)")]


def test_build_config_no_formulas_leaves_derived_none(tmp_path):
    from sibyl.domains.equities.challenger_trainer import build_challenger_trainer_config

    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(json.dumps([f"f{i}" for i in range(12)]))
    cfg = build_challenger_trainer_config(
        parent_model_dir=str(parent),
        feature_additions=["f0"],
        output_dir=str(tmp_path / "c2"),
    )
    assert cfg.derived_formulas is None  # v7-faithful default
