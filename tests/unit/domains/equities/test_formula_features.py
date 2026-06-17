"""Approach C-A: pointwise formula validator + vocabulary."""

from __future__ import annotations

from sibyl.domains.equities.formula_features import (
    POINTWISE_FUNCTIONS,
    derived_formulas_enabled,
    validate_pointwise_formula,
)


def test_accepts_pointwise_over_vocabulary():
    ok, reason = validate_pointwise_formula(
        "ratio(mom_21d, mom_252d)", vocabulary={"mom_21d", "mom_252d"}
    )
    assert ok, reason


def test_accepts_arithmetic_and_nested_pointwise():
    ok, reason = validate_pointwise_formula(
        "clip(sign(value) * abs(quality), -1, 1)", vocabulary={"value", "quality"}
    )
    assert ok, reason


def test_rejects_temporal_function():
    ok, reason = validate_pointwise_formula("rolling_mean(mom_21d, 30)", vocabulary={"mom_21d"})
    assert not ok and "rolling_mean" in reason  # temporal → 1-row-collapse skew


def test_rejects_zscore_pct_change():
    for f in ("z_score(mom_21d, 20)", "pct_change(mom_21d, 5)", "rolling_std(mom_21d, 10)"):
        ok, reason = validate_pointwise_formula(f, vocabulary={"mom_21d"})
        assert not ok, f"{f} should be rejected (temporal)"


def test_rejects_non_vocabulary_identifier():
    ok, reason = validate_pointwise_formula("ratio(close, volume)", vocabulary={"mom_21d"})
    assert not ok and ("close" in reason or "volume" in reason)


def test_rejects_unparseable_or_dangerous():
    for f in ("__import__('os')", "a.b.c", "[x for x in y]", "lambda x: x"):
        ok, reason = validate_pointwise_formula(f, vocabulary={"a", "x", "y"})
        assert not ok, f"{f} should be rejected"


def test_pointwise_set_excludes_temporal():
    assert "ratio" in POINTWISE_FUNCTIONS
    assert "clip" in POINTWISE_FUNCTIONS
    for t in ("rolling_mean", "rolling_std", "pct_change", "z_score"):
        assert t not in POINTWISE_FUNCTIONS


def test_flag_default_off(monkeypatch):
    monkeypatch.delenv("SIBYL_EQUITIES_FORMULA_CHALLENGERS", raising=False)
    assert derived_formulas_enabled() is False
    monkeypatch.setenv("SIBYL_EQUITIES_FORMULA_CHALLENGERS", "1")
    assert derived_formulas_enabled() is True
    monkeypatch.setenv("SIBYL_EQUITIES_FORMULA_CHALLENGERS", "0")
    assert derived_formulas_enabled() is False


def test_vocabulary_excludes_cohort_dependent(tmp_path):
    import json

    from sibyl.domains.equities.feature_catalog import equities_formula_vocabulary

    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(
        json.dumps(
            ["mom_21d", "sr_momentum", "gkx_beta", "fwd_return", "target", "value_composite"]
        )
    )
    vocab = equities_formula_vocabulary(parent_model_dir=str(parent))
    assert "mom_21d" in vocab and "value_composite" in vocab
    assert "sr_momentum" not in vocab  # sector-relative: absent on single-ticker score
    assert "gkx_beta" not in vocab  # gkx: full-vs-windowed price history → train/score skew
    assert "fwd_return" not in vocab and "target" not in vocab
