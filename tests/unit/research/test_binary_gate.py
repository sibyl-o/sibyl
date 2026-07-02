"""Binary-domain (crypto) backtest promotion gate — PAIRED fold scoring over the
pre-logged validator_outcomes ledger, feeding the shared backtest_gate stats core.

Each fold scores challenger AND incumbent on the INTERSECTION of contracts BOTH
models scored (disjoint universes measure contract easiness, not skill), failing
closed (Δ=None) when the paired overlap is below BOTH panel-required floors:
``max(MIN_OVERLAP_ABS, MIN_OVERLAP_FRAC * min(universe sizes))``. The stats verdict
itself is covered in test_backtest_gate.py. Brier-skill is higher-is-better (like
rank-IC), so the SAME Δ-vs-incumbent machinery applies — no sign flip.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import binary_gate

CHAL = "crypto_v17"
INC = "crypto_v16b"
_IN_WINDOW = "2026-05-25T00:00:00+00:00"  # inside [2026-05-02, 2026-06-01]


def _row(
    cid: str,
    model_id: str,
    prob: float,
    outcome: bool,
    *,
    settled_at: str = _IN_WINDOW,
    domain: str = "crypto",
) -> dict[str, Any]:
    return {
        "contract_id": cid,
        "model_id": model_id,
        "domain": domain,
        "signal_predicted_prob": prob,
        "actual_outcome_yes": outcome,
        "settled_at": settled_at,
    }


def _shared_rows(
    n: int, *, chal_prob: float = 0.8, inc_prob: float = 0.6, outcome: bool = True
) -> list[dict[str, Any]]:
    """n settled contracts BOTH models scored."""
    rows: list[dict[str, Any]] = []
    for i in range(n):
        rows.append(_row(f"KXBTC-S{i}", CHAL, chal_prob, outcome))
        rows.append(_row(f"KXBTC-S{i}", INC, inc_prob, outcome))
    return rows


def _fold(rows: list[dict[str, Any]], **kwargs: Any) -> binary_gate.BinaryFoldOutcome:
    return binary_gate.evaluate_binary_fold(
        CHAL,
        INC,
        fold_as_of="2026-06-01",
        _load_rows_fn=lambda path, domain, start, end: rows,
        **kwargs,
    )


def test_folds_have_no_forward_offset_latest_is_as_of_end():
    # Binary outcomes in a window are already settled, so the latest fold ends at
    # as_of_end itself (NOT as_of_end - horizon, the equities forward-realization anchor).
    folds = binary_gate._binary_folds("2026-07-01", n_folds=6, step_days=30)
    assert folds[0] == "2026-07-01"
    assert len(folds) == 6
    import pandas as pd

    gaps = [(pd.Timestamp(folds[i]) - pd.Timestamp(folds[i + 1])).days for i in range(5)]
    assert all(g == 30 for g in gaps)


# ── Paired fold scoring ──────────────────────────────────────────────────────


def test_fold_scores_both_models_on_the_intersection_only():
    # 40 shared contracts + universe-only extras that would inflate the naive
    # per-model Brier: the challenger's extras are PERFECT scores, the incumbent's
    # extras are TERRIBLE — none of them may leak into the paired skills.
    rows = _shared_rows(40)  # y=1: chal brier .04, inc brier .16 per contract
    rows += [_row(f"KXBTC-CONLY{i}", CHAL, 1.0, True) for i in range(10)]  # perfect
    rows += [_row(f"KXBTC-IONLY{i}", INC, 1.0, False) for i in range(10)]  # terrible
    out = _fold(rows)
    assert out.n_obs == 40  # intersection, not either universe
    assert out.challenger_skill == pytest.approx(1.0 - 0.04)
    assert out.incumbent_skill == pytest.approx(1.0 - 0.16)
    assert out.delta_skill == pytest.approx(0.12)


def test_disjoint_universes_yield_none():
    # The old per-model scoring would happily produce a Δ here; paired scoring
    # refuses — zero shared contracts is no comparison at all.
    rows = [_row(f"KXBTC-C{i}", CHAL, 0.9, True) for i in range(40)]
    rows += [_row(f"KXBTC-I{i}", INC, 0.5, True) for i in range(40)]
    out = _fold(rows)
    assert out.delta_skill is None
    assert out.challenger_skill is None
    assert out.incumbent_skill is None
    assert out.n_obs == 0
    assert "insufficient_overlap" in out.note


def test_overlap_absolute_floor_fails_closed():
    # 29 matched < MIN_OVERLAP_ABS=30 → fail-closed, even though the fractional
    # floor (0.3 * 29 ≈ 8.7) would allow it.
    out = _fold(_shared_rows(29))
    assert out.delta_skill is None
    assert out.n_obs == 29
    assert "insufficient_overlap" in out.note
    # 30 matched meets the floor exactly → scored.
    out_ok = _fold(_shared_rows(30))
    assert out_ok.delta_skill == pytest.approx(0.12)
    assert out_ok.n_obs == 30


def test_overlap_fractional_floor_fails_closed():
    # Universes of 200 each but only 40 shared: 40 >= abs floor 30, but
    # 40 < 0.3 * min(200, 200) = 60 → an unrepresentative sliver → fail-closed.
    rows = _shared_rows(40)
    rows += [_row(f"KXBTC-CONLY{i}", CHAL, 0.7, True) for i in range(160)]
    rows += [_row(f"KXBTC-IONLY{i}", INC, 0.7, True) for i in range(160)]
    out = _fold(rows)
    assert out.delta_skill is None
    assert out.n_obs == 40
    assert "insufficient_overlap" in out.note


def test_outcome_disagreement_dropped_from_intersection():
    # A shared contract whose two rows disagree on the settled outcome is
    # non-comparable → dropped from the scored intersection (never silently picked).
    rows = _shared_rows(30)
    rows.append(_row("KXBTC-CONFLICT", CHAL, 0.8, True))
    rows.append(_row("KXBTC-CONFLICT", INC, 0.6, False))  # conflicting outcome
    out = _fold(rows)
    assert out.n_obs == 30  # the conflicting contract did not score
    assert out.delta_skill == pytest.approx(0.12)
    assert "outcome_disagreements=1" in out.note


def test_duplicate_rows_last_write_wins():
    rows = _shared_rows(30)
    # A stale challenger re-decision on S0 must be superseded by the later row.
    rows.insert(0, _row("KXBTC-S0", CHAL, 0.01, True))
    out = _fold(rows)
    assert out.n_obs == 30
    assert out.delta_skill == pytest.approx(0.12)


def test_out_of_window_and_foreign_domain_rows_excluded():
    rows = _shared_rows(30)
    # 31st shared contract settled OUTSIDE the fold window → excluded.
    rows.append(_row("KXBTC-OLD", CHAL, 0.8, True, settled_at="2026-04-01T00:00:00+00:00"))
    rows.append(_row("KXBTC-OLD", INC, 0.6, True, settled_at="2026-04-01T00:00:00+00:00"))
    # Non-crypto rows never leak in, even with matching model_ids.
    rows.append(_row("NFLGAME-X", CHAL, 0.9, True, domain="nfl"))
    rows.append(_row("NFLGAME-X", INC, 0.1, True, domain="nfl"))
    out = _fold(rows)
    assert out.n_obs == 30


def test_fold_failclosed_on_load_error():
    def _boom(path, domain, start, end):
        raise RuntimeError("outcomes read failed")

    out = binary_gate.evaluate_binary_fold("c", "i", fold_as_of="2026-06-01", _load_rows_fn=_boom)
    assert out.delta_skill is None  # dropped, never scored as the incumbent
    assert "fold_error" in out.note


def test_self_comparison_fold_yields_none():
    # challenger == incumbent is Δ≡0 by construction — refused, never scored.
    out = binary_gate.evaluate_binary_fold(
        CHAL,
        CHAL,
        fold_as_of="2026-06-01",
        _load_rows_fn=lambda path, domain, start, end: _shared_rows(50),
    )
    assert out.delta_skill is None
    assert "self_comparison" in out.note


def test_fold_default_loader_reads_bounded_window(tmp_path: Path):
    # End-to-end through the real bounded load_outcomes read (no seam).
    rows = _shared_rows(30)
    rows.append(_row("KXBTC-OLD", CHAL, 0.8, True, settled_at="2026-01-01T00:00:00+00:00"))
    rows.append(_row("KXBTC-OLD", INC, 0.6, True, settled_at="2026-01-01T00:00:00+00:00"))
    p = tmp_path / "validator_outcomes.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = binary_gate.evaluate_binary_fold(CHAL, INC, fold_as_of="2026-06-01", outcomes_path=str(p))
    assert out.n_obs == 30
    assert out.delta_skill == pytest.approx(0.12)


# ── Gate orchestration over the Δ-skill series ───────────────────────────────


def test_gate_promotes_a_strong_consistent_challenger():
    def _fold_fn(challenger_id, incumbent_id, *, fold_as_of, **k):
        return binary_gate.BinaryFoldOutcome(fold_as_of, 0.62, 0.57, 0.05, 200)

    report = binary_gate.evaluate_binary_challenger_gate(
        "crypto_v17",
        "crypto_v16b",
        as_of_end="2026-07-01",
        n_folds=6,
        step_days=30,
        _fold_fn=_fold_fn,
    )
    assert report.verdict.n_folds == 6
    assert report.promote_to_shadow is True
    assert report.to_dict()["ci_low"] > 0.02
    assert report.to_dict()["mean_delta_skill"] == pytest.approx(0.05)


def test_gate_holds_a_challenger_that_only_ties():
    # the binary clone-guard analog: no distinct predictions → same Brier on the
    # paired intersection → Δ≈0 → HELD
    def _fold_fn(challenger_id, incumbent_id, *, fold_as_of, **k):
        return binary_gate.BinaryFoldOutcome(fold_as_of, 0.58, 0.58, 0.0, 200)

    report = binary_gate.evaluate_binary_challenger_gate(
        "crypto_clone",
        "crypto_v16b",
        as_of_end="2026-07-01",
        n_folds=6,
        step_days=30,
        _fold_fn=_fold_fn,
    )
    assert report.promote_to_shadow is False


def test_gate_fails_closed_below_min_folds():
    def _fold_fn(challenger_id, incumbent_id, *, fold_as_of, **k):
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
        "c", "i", as_of_end="2026-07-01", n_folds=6, step_days=30, min_folds=4, _fold_fn=_fold_fn
    )
    assert report.promote_to_shadow is False
    assert "insufficient_folds" in report.verdict.reason


def test_gate_thin_overlap_folds_drop_out_of_the_delta_series():
    # Folds that fail the overlap floor contribute None — the gate must treat them
    # as MISSING (insufficient_folds when too many), never as Δ=0 ties.
    def _fold_fn(challenger_id, incumbent_id, *, fold_as_of, **k):
        good = fold_as_of >= "2026-06-01"
        if good:
            return binary_gate.BinaryFoldOutcome(fold_as_of, 0.62, 0.57, 0.05, 200)
        return binary_gate.BinaryFoldOutcome(
            fold_as_of, None, None, None, 12, note="insufficient_overlap: 12 matched"
        )

    report = binary_gate.evaluate_binary_challenger_gate(
        "c", "i", as_of_end="2026-07-01", n_folds=6, step_days=30, min_folds=4, _fold_fn=_fold_fn
    )
    assert report.verdict.n_folds == 2  # only the trustworthy paired folds count
    assert report.promote_to_shadow is False
    assert "insufficient_folds" in report.verdict.reason
