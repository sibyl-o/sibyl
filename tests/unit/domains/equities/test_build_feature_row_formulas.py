"""Approach C-A: derived-formula block in the shared builder (train==score invariant).

These exercise `_apply_derived_formulas` — the pointwise block computed inside
`build_feature_row`, the ONE builder both the trainer and ValueScorer call, so a
challenger's formula column is identical at train and score by construction.
"""

from __future__ import annotations

import sibyl.domains.equities.equity_feature_assembly as efa


def test_derived_formula_computed_pointwise():
    feats = {"mom_21d": 2.0, "mom_252d": 4.0}
    out = efa._apply_derived_formulas(feats, [("mr", "ratio(mom_21d, mom_252d)")])
    assert out["mr"] == 0.5


def test_derived_formula_none_is_noop():
    feats = {"a": 1.0}
    assert efa._apply_derived_formulas(dict(feats), None) == feats
    assert efa._apply_derived_formulas(dict(feats), []) == feats


def test_bad_formula_failsoft():
    feats = {"a": 1.0}
    out = efa._apply_derived_formulas(feats, [("bad", "ratio(missing_col, a)")])
    assert "bad" not in out  # failed formula skipped, row not crashed
    assert out["a"] == 1.0  # untouched


def test_parity_same_inputs_same_value():
    """The invariant in miniature: identical inputs → identical derived value,
    regardless of which call site (train matrix row vs single score row) built the
    features dict. Pointwise functions have no cross-row dependency, so a 1-row
    frame at score equals the per-row value in the train matrix.

    SCOPE: this proves the *pointwise determinism* of the derived block given equal
    inputs. It does NOT prove the upstream feature dicts are equal — that is why the
    vocabulary excludes gkx_* (full-vs-windowed price history can make a gkx input
    differ train-vs-score; heavy review 2026-06-17) and sr_* (cohort-only). A full
    two-builder (ticker, as_of) parity test through the real trainer + ValueScorer
    is a data-dependent integration follow-up."""
    formula = ("interaction", "clip(sign(value) * abs(quality), -1, 1)")
    train_row = {"value": -2.0, "quality": 3.0, "extra_train_only": 9.0}
    score_row = {"value": -2.0, "quality": 3.0}  # score lacks a train-only column
    t = efa._apply_derived_formulas(dict(train_row), [formula])
    s = efa._apply_derived_formulas(dict(score_row), [formula])
    assert t["interaction"] == s["interaction"] == -1.0  # clip(-1*3, -1, 1) = -1


def test_multiple_formulas_independent():
    feats = {"a": 6.0, "b": 2.0, "c": -5.0}
    out = efa._apply_derived_formulas(feats, [("q", "ratio(a, b)"), ("s", "sign(c)")])
    assert out["q"] == 3.0
    assert out["s"] == -1.0
