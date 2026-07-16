"""ADR-023 ECE re-gate recheck logic (pure)."""

from __future__ import annotations

import numpy as np

from sibyl.domains.crypto.diagnostics.ece_regate import (
    compute_model_stats,
    evaluate_ece_regate,
)


def _rows(probs, outcomes, events):
    return list(zip(probs, outcomes, events, strict=True))


def _skilled_rows(n_events: int, per_event: int = 3):
    """Confident-and-right bracket rows: positive skill, near-zero ECE."""
    rows = []
    for e in range(n_events):
        for _ in range(per_event):
            # half the events settle YES; predictions track the truth at 0.9/0.1
            yes = e % 2 == 0
            rows.append((0.9 if yes else 0.1, yes, f"EVT-{e}"))
    return rows


def _signalless_rows(n_events: int, per_event: int = 3):
    """Anti-correlated confident predictions: strongly negative skill."""
    rows = []
    for e in range(n_events):
        for _ in range(per_event):
            yes = e % 2 == 0
            rows.append((0.1 if yes else 0.9, yes, f"EVT-{e}"))
    return rows


class TestComputeModelStats:
    def test_empty(self):
        s = compute_model_stats("m", [])
        assert s.n_rows == 0 and s.n_events == 0
        assert s.brier is None and s.skill is None and s.ece is None

    def test_event_dedup(self):
        rows = _rows([0.5, 0.5, 0.5], [True, False, True], ["A", "A", "B"])
        s = compute_model_stats("m", rows)
        assert s.n_rows == 3
        assert s.n_events == 2

    def test_skill_sign_convention(self):
        good = compute_model_stats("good", _skilled_rows(20))
        bad = compute_model_stats("bad", _signalless_rows(20))
        assert good.skill is not None and good.skill > 0
        assert bad.skill is not None and bad.skill < 0
        # skill = clim_var - brier exactly
        assert np.isclose(good.skill, good.clim_var - good.brier)

    def test_ece_perfect_calibration_low(self):
        s = compute_model_stats("m", _skilled_rows(50))
        # 0.9-predictions with ~50% base rate per bin are miscalibrated per-bin
        # only if accuracy diverges from confidence; here 0.9-bin accuracy = 1.0
        assert s.ece is not None and 0.0 <= s.ece <= 0.15


class TestEvaluateEceRegate:
    def test_insufficient_n_defers(self):
        prod = compute_model_stats("prod", _signalless_rows(10))
        r = evaluate_ece_regate(prod, None, n_floor=150)
        assert r.verdict == "INSUFFICIENT_N"
        assert "deferred" in r.reason

    def test_kill_stands_on_nonpositive_skill(self):
        prod = compute_model_stats("prod", _signalless_rows(200))
        assert prod.n_events == 200
        r = evaluate_ece_regate(prod, None, n_floor=150)
        assert r.verdict == "KILL_STANDS"
        assert "signal-less" in r.reason

    def test_kill_stands_on_empty_production(self):
        prod = compute_model_stats("prod", [])
        r = evaluate_ece_regate(prod, None, n_floor=0)
        assert r.verdict == "KILL_STANDS"
        assert "no settled rows" in r.reason

    def test_revisit_on_positive_skill(self):
        prod = compute_model_stats("prod", _skilled_rows(200))
        r = evaluate_ece_regate(prod, None, n_floor=150)
        assert r.verdict == "REVISIT"
        assert "POSITIVE skill" in r.reason

    def test_shadow_context_in_reason(self):
        prod = compute_model_stats("prod", _signalless_rows(200))
        shadow = compute_model_stats("shadow_m", _skilled_rows(200))
        r = evaluate_ece_regate(prod, shadow, n_floor=150)
        assert r.verdict == "KILL_STANDS"
        assert "shadow shadow_m" in r.reason

    def test_to_dict_shape(self):
        prod = compute_model_stats("prod", _skilled_rows(200))
        r = evaluate_ece_regate(prod, None, n_floor=150)
        d = r.to_dict()
        assert d["verdict"] == "REVISIT"
        assert d["production"]["model_id"] == "prod"
        assert d["shadow"] is None
        assert d["n_floor"] == 150
