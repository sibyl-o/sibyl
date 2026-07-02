"""Binary-domain (crypto) backtest promotion gate — fold orchestration over the
pre-logged validator_outcomes Brier-skill, feeding the shared backtest_gate stats core.

The slow real scorer is an injected seam; the stats verdict itself is covered in
test_backtest_gate.py. Brier-skill is higher-is-better (like rank-IC), so the SAME
Δ-vs-incumbent machinery applies — no sign flip.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sibyl.research import binary_gate


def test_folds_have_no_forward_offset_latest_is_as_of_end():
    # Binary outcomes in a window are already settled, so the latest fold ends at
    # as_of_end itself (NOT as_of_end - horizon, the equities forward-realization anchor).
    folds = binary_gate._binary_folds("2026-07-01", n_folds=6, step_days=30)
    assert folds[0] == "2026-07-01"
    assert len(folds) == 6
    import pandas as pd

    gaps = [(pd.Timestamp(folds[i]) - pd.Timestamp(folds[i + 1])).days for i in range(5)]
    assert all(g == 30 for g in gaps)


def test_fold_scores_both_on_their_OWN_model_id():
    calls: list = []

    def _score(*, challenger_name, as_of, domain, window_days, outcomes_path, model_id_filter):
        calls.append(model_id_filter)
        # challenger beats incumbent on Brier-skill (higher = better)
        return SimpleNamespace(
            ic=0.62 if model_id_filter == "crypto_v17" else 0.58, n_observations=200
        )

    out = binary_gate.evaluate_binary_fold(
        "crypto_v17", "crypto_v16b", fold_as_of="2026-06-01", _score_fn=_score
    )
    # each model scored on its OWN model_id_filter (distinct predictions score distinctly)
    assert set(calls) == {"crypto_v17", "crypto_v16b"}
    assert out.challenger_skill == 0.62
    assert out.incumbent_skill == 0.58
    assert out.delta_skill == pytest.approx(0.04)


def test_fold_failclosed_on_score_error():
    def _boom(**k):
        raise RuntimeError("outcomes read failed")

    out = binary_gate.evaluate_binary_fold("c", "i", fold_as_of="2026-06-01", _score_fn=_boom)
    assert out.delta_skill is None  # dropped, never scored as the incumbent
    assert "fold_error" in out.note


def test_fold_none_skill_yields_none_delta():
    # an empty window (ic=None) → no Δ, not a fabricated 0
    out = binary_gate.evaluate_binary_fold(
        "c",
        "i",
        fold_as_of="2026-06-01",
        _score_fn=lambda **k: SimpleNamespace(ic=None, n_observations=0),
    )
    assert out.delta_skill is None


def test_gate_promotes_a_strong_consistent_challenger():
    def _fold(challenger_id, incumbent_id, *, fold_as_of, **k):
        return binary_gate.BinaryFoldOutcome(fold_as_of, 0.62, 0.57, 0.05, 200)

    report = binary_gate.evaluate_binary_challenger_gate(
        "crypto_v17", "crypto_v16b", as_of_end="2026-07-01", n_folds=6, step_days=30, _fold_fn=_fold
    )
    assert report.verdict.n_folds == 6
    assert report.promote_to_shadow is True
    assert report.to_dict()["ci_low"] > 0.02
    assert report.to_dict()["mean_delta_skill"] == pytest.approx(0.05)


def test_gate_holds_a_challenger_that_only_ties():
    # the binary clone-guard analog: no distinct predictions → same Brier → Δ≈0 → HELD
    def _fold(challenger_id, incumbent_id, *, fold_as_of, **k):
        return binary_gate.BinaryFoldOutcome(fold_as_of, 0.58, 0.58, 0.0, 200)

    report = binary_gate.evaluate_binary_challenger_gate(
        "crypto_clone",
        "crypto_v16b",
        as_of_end="2026-07-01",
        n_folds=6,
        step_days=30,
        _fold_fn=_fold,
    )
    assert report.promote_to_shadow is False


def test_gate_fails_closed_below_min_folds():
    def _fold(challenger_id, incumbent_id, *, fold_as_of, **k):
        # only the 2 newest windows have data
        good = fold_as_of >= "2026-05-01"
        return binary_gate.BinaryFoldOutcome(
            fold_as_of,
            0.6 if good else None,
            0.55 if good else None,
            0.05 if good else None,
            200 if good else 0,
        )

    report = binary_gate.evaluate_binary_challenger_gate(
        "c", "i", as_of_end="2026-07-01", n_folds=6, step_days=30, min_folds=4, _fold_fn=_fold
    )
    assert report.promote_to_shadow is False
    assert "insufficient_folds" in report.verdict.reason
