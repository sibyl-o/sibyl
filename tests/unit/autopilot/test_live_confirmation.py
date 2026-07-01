"""Tests for the Layer-1 live-settled confirmation gate (ADR-021 Phase-2 PR-C).

Covers the graduated decision rule (INSUFFICIENT / NON-INFERIORITY / SUPERIORITY /
FAIL-on-mismatch), the pre-registration store (idempotent, frozen incumbent), the
``live_confirmation`` DB entry point (no-pre-reg → INSUFFICIENT; frozen incumbent
used), and the advisory-vs-mandatory AND-gate combinator.
"""

from __future__ import annotations

from typing import Any

from sibyl.autopilot.live_confirmation import (
    DEFERRED_DOMAIN,
    FAIL_DEGRADATION,
    FAIL_SUPERIORITY,
    FAIL_UNIVERSE_MISMATCH,
    INSUFFICIENT,
    INSUFFICIENT_DATA_QUALITY_HALT,
    NO_PRE_REGISTRATION,
    PASS_NON_INFERIORITY,
    PASS_SUPERIORITY,
    LiveConfirmation,
    LiveGateConfig,
    decide_live_confirmation,
    live_confirmation,
    live_gate_outcome,
    pre_register_trial,
    read_pre_registration,
)
from sibyl.monitoring.scoreboard_pairs import PairedComparison

# ── PairedComparison factory (the decision rule's input) ────────────────────


def _pc(
    *,
    n_matched: int,
    n_dropped: int = 0,
    mean_delta: float | None = 0.0,
    ci_low: float | None = None,
    ci_high: float | None = None,
    sufficient: bool = True,
    low_sample: bool = False,
    min_n: int = 12,
) -> PairedComparison:
    return PairedComparison(
        domain="equities",
        metric_kind="composite_rank_ic",
        higher_is_better=True,
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="equities_v7",
        incumbent_version=7,
        match_key=("window_anchor", "horizon_bucket", "window_days"),
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_dropped,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=sufficient,
        min_n=min_n,
        verdict_inputs={},
    )


_CFG = LiveGateConfig(
    min_n=12, superiority_n=26, epsilon_degradation=0.01, margin=0.005, max_mismatch_frac=0.5
)


# ── The graduated decision rule (pure) ──────────────────────────────────────


def test_insufficient_below_min_n() -> None:
    # paired_comparison flags sufficient=False below min_n.
    pc = _pc(n_matched=5, sufficient=False, low_sample=True, ci_low=0.05, ci_high=0.07)
    lc = decide_live_confirmation(pc, _CFG)
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert lc.stage == "insufficient"


def test_insufficient_on_low_sample_even_above_min_n() -> None:
    # n clears the count floor but the CI is too wide → low_sample → INSUFFICIENT.
    pc = _pc(n_matched=20, sufficient=True, low_sample=True, ci_low=0.02, ci_high=0.5)
    lc = decide_live_confirmation(pc, _CFG)
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False


def test_non_inferiority_passes_on_not_worse_at_mid_n() -> None:
    # n in [min_n, superiority_n): "not worse" graduates (ci_low > -epsilon).
    pc = _pc(n_matched=15, mean_delta=0.0, ci_low=-0.005, ci_high=0.01)
    lc = decide_live_confirmation(pc, _CFG)
    assert lc.verdict == PASS_NON_INFERIORITY
    assert lc.passed is True
    assert lc.stage == "non_inferiority"


def test_non_inferiority_fails_on_meaningful_degradation() -> None:
    pc = _pc(n_matched=15, mean_delta=-0.015, ci_low=-0.02, ci_high=-0.01)
    lc = decide_live_confirmation(pc, _CFG)
    assert lc.verdict == FAIL_DEGRADATION
    assert lc.passed is False


def test_superiority_requires_margin_at_high_n() -> None:
    # Mature (n >= superiority_n): "not worse" is no longer enough.
    not_enough = _pc(n_matched=30, mean_delta=0.004, ci_low=0.001, ci_high=0.01)
    lc = decide_live_confirmation(not_enough, _CFG)
    assert lc.verdict == FAIL_SUPERIORITY
    assert lc.passed is False
    assert lc.stage == "superiority"

    clears = _pc(n_matched=30, mean_delta=0.02, ci_low=0.01, ci_high=0.03)
    lc2 = decide_live_confirmation(clears, _CFG)
    assert lc2.verdict == PASS_SUPERIORITY
    assert lc2.passed is True


def test_fail_on_excessive_universe_mismatch() -> None:
    # A great delta is irrelevant if most would-be pairs were non-comparable.
    pc = _pc(n_matched=15, n_dropped=20, mean_delta=0.05, ci_low=0.04, ci_high=0.06)
    lc = decide_live_confirmation(pc, _CFG)
    assert lc.verdict == FAIL_UNIVERSE_MISMATCH
    assert lc.passed is False
    assert lc.mismatch_frac > 0.5


def test_undefined_ci_is_insufficient_not_a_pass() -> None:
    pc = _pc(n_matched=20, mean_delta=0.05, ci_low=None, ci_high=None)
    lc = decide_live_confirmation(pc, _CFG)
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False


# ── The AND-gate combinator (advisory vs mandatory) ─────────────────────────


def _lc(passed: bool, reason: str = "x") -> LiveConfirmation:
    return LiveConfirmation(
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="equities_v7",
        incumbent_version=7,
        metric_kind="composite_rank_ic",
        verdict=PASS_NON_INFERIORITY if passed else FAIL_DEGRADATION,
        stage="non_inferiority",
        passed=passed,
        pre_registered=True,
        n_matched=15,
        n_dropped_universe_mismatch=0,
        mismatch_frac=0.0,
        mean_delta=0.0,
        delta_ci_low=0.0,
        delta_ci_high=0.0,
        low_sample=False,
        min_n=12,
        superiority_n=26,
        reason=reason,
    )


def test_live_gate_outcome_none_is_noop() -> None:
    assert live_gate_outcome(True, None, "mandatory") == (True, "")
    assert live_gate_outcome(False, None, "advisory") == (False, "")


def test_live_gate_outcome_advisory_never_flips() -> None:
    promote, annotation = live_gate_outcome(True, _lc(passed=False), "advisory")
    assert promote is True  # advisory cannot block
    assert "advisory" in annotation


def test_live_gate_outcome_mandatory_blocks_on_fail() -> None:
    promote, annotation = live_gate_outcome(True, _lc(passed=False), "mandatory")
    assert promote is False
    assert "BLOCK" in annotation


def test_live_gate_outcome_mandatory_passes_on_pass() -> None:
    promote, annotation = live_gate_outcome(True, _lc(passed=True), "mandatory")
    assert promote is True
    assert "PASS" in annotation


def test_live_gate_outcome_mandatory_cannot_cause_promotion() -> None:
    # Layer 0 already rejected → live gate can never turn it into a promotion.
    promote, _ = live_gate_outcome(False, _lc(passed=True), "mandatory")
    assert promote is False


# ── Pre-registration store + live_confirmation DB entry point ────────────────


class FakeDb:
    """In-memory stand-in for SibylDatabase covering the live gate's needs."""

    def __init__(self) -> None:
        self.prereg: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.series: dict[str, list[dict[str, Any]]] = {}

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        assert params is not None
        key = (params[0], params[1], params[2], params[3])  # (id, ver, domain, metric)
        if key in self.prereg:
            return None  # ON CONFLICT DO NOTHING
        trial_id = len(self.prereg) + 1
        self.prereg[key] = {
            "model_id": params[0],
            "model_version": params[1],
            "domain": params[2],
            "metric_kind": params[3],
            "min_n": params[4],
            "superiority_n": params[5],
            "epsilon_degradation": params[6],
            "margin": params[7],
            "max_mismatch_frac": params[8],
            "incumbent_id": params[9],
            "incumbent_version": params[10],
            "registered_at": "2026-06-28T00:00:00+00:00",
        }
        return (trial_id,)

    def fetch_one_dict(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> dict[str, Any] | None:
        assert params is not None
        domain, model_id, model_version = params
        for (mid, mv, dom, _mk), row in self.prereg.items():
            if mid == model_id and mv == model_version and dom == domain:
                return dict(row)
        return None

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        assert params is not None
        return list(self.series.get(params[0], []))


def _series_row(anchor: str, ic: float, uhash: str) -> dict[str, Any]:
    return {
        "window_anchor": anchor,
        "horizon_bucket": "252d",
        "window_days": 252,
        "universe_hash": uhash,
        "rank_ic": ic,
        "n_observations": 480,
        "low_sample": False,
    }


def test_pre_register_trial_is_idempotent_first_wins() -> None:
    db = FakeDb()
    cfg = LiveGateConfig(min_n=3, superiority_n=10)
    created = pre_register_trial(
        db,
        model_id="eq_v8",
        model_version=8,
        domain="equities",
        incumbent_id="equities_v7",
        incumbent_version=7,
        config=cfg,
    )
    assert created is True
    # A second registration (e.g. a different "current production") must NOT win.
    again = pre_register_trial(
        db,
        model_id="eq_v8",
        model_version=8,
        domain="equities",
        incumbent_id="equities_v99",  # goalpost-move attempt
        incumbent_version=99,
        config=cfg,
    )
    assert again is False
    prereg = read_pre_registration(db, domain="equities", model_id="eq_v8", model_version=8)
    assert prereg is not None
    assert prereg.incumbent_id == "equities_v7"  # frozen at the first registration
    assert prereg.incumbent_version == 7


def test_live_confirmation_no_pre_registration_is_insufficient() -> None:
    db = FakeDb()  # nothing registered
    lc = live_confirmation(db, domain="equities", challenger_id="eq_v8", challenger_version=8)
    assert lc.verdict == NO_PRE_REGISTRATION
    assert lc.passed is False
    assert lc.pre_registered is False


def test_live_confirmation_uses_frozen_incumbent_not_current_production() -> None:
    db = FakeDb()
    cfg = LiveGateConfig(min_n=3, superiority_n=10, epsilon_degradation=0.01, margin=0.005)
    pre_register_trial(
        db,
        model_id="eq_v8",
        model_version=8,
        domain="equities",
        incumbent_id="equities_v7",
        incumbent_version=7,
        config=cfg,
    )
    anchors = ["2026-03-06", "2026-03-13", "2026-03-20", "2026-03-27"]
    db.series["eq_v8"] = [_series_row(a, 0.15, f"u{i}") for i, a in enumerate(anchors)]
    db.series["equities_v7"] = [_series_row(a, 0.10, f"u{i}") for i, a in enumerate(anchors)]
    # A decoy "current production" that should be IGNORED (only the frozen incumbent
    # from the pre-registration is read).
    db.series["equities_v9"] = [_series_row(a, 0.99, f"u{i}") for i, a in enumerate(anchors)]

    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert lc.pre_registered is True
    assert lc.incumbent_id == "equities_v7"
    assert lc.n_matched == 4
    # challenger 0.15 vs frozen incumbent 0.10 → +0.05 delta, mid-n → non-inferiority pass.
    assert lc.passed is True
    assert lc.verdict == PASS_NON_INFERIORITY


def test_live_confirmation_deferred_domain_is_insufficient() -> None:
    db = FakeDb()
    cfg = LiveGateConfig(min_n=3, superiority_n=10)
    pre_register_trial(
        db,
        model_id="crypto_v2",
        model_version=2,
        domain="crypto",
        incumbent_id="crypto_v1",
        incumbent_version=1,
        config=cfg,
        metric_kind="rps",
    )
    lc = live_confirmation(
        db, domain="crypto", challenger_id="crypto_v2", challenger_version=2, config=cfg
    )
    assert lc.verdict == DEFERRED_DOMAIN
    assert lc.passed is False


# ── Data-quality-halt taint veto (promotion-gate hardening) ─────────────────

from datetime import UTC, datetime  # noqa: E402

import sibyl.autopilot.live_confirmation as lc_mod  # noqa: E402


def _prereg_passing_challenger(db: FakeDb) -> LiveGateConfig:
    """Register + seed a challenger that WOULD pass non-inferiority (0.15 vs 0.10)."""
    cfg = LiveGateConfig(min_n=3, superiority_n=10, epsilon_degradation=0.01, margin=0.005)
    pre_register_trial(
        db,
        model_id="eq_v8",
        model_version=8,
        domain="equities",
        incumbent_id="equities_v7",
        incumbent_version=7,
        config=cfg,
    )
    anchors = ["2026-03-06", "2026-03-13", "2026-03-20", "2026-03-27"]
    db.series["eq_v8"] = [_series_row(a, 0.15, f"u{i}") for i, a in enumerate(anchors)]
    db.series["equities_v7"] = [_series_row(a, 0.10, f"u{i}") for i, a in enumerate(anchors)]
    return cfg


def test_live_confirmation_vetoes_when_window_overlaps_halt(monkeypatch):
    db = FakeDb()
    cfg = _prereg_passing_challenger(db)
    # Force a resolved window + an overlapping halt (the substrate is unit-tested
    # separately; here we assert the VETO WIRING short-circuits a would-be pass).
    monkeypatch.setattr(
        lc_mod,
        "_live_settled_window",
        lambda *a, **k: (datetime(2026, 3, 6, tzinfo=UTC), datetime(2026, 3, 27, tzinfo=UTC)),
    )
    monkeypatch.setattr(lc_mod, "was_halted_during", lambda *a, **k: True)
    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert lc.verdict == INSUFFICIENT_DATA_QUALITY_HALT
    assert lc.passed is False  # a halt-tainted window is NEVER a pass
    assert lc.pre_registered is True
    assert "data-quality halt" in lc.reason


def test_live_confirmation_passes_when_no_halt_overlap(monkeypatch):
    db = FakeDb()
    cfg = _prereg_passing_challenger(db)
    monkeypatch.setattr(
        lc_mod,
        "_live_settled_window",
        lambda *a, **k: (datetime(2026, 3, 6, tzinfo=UTC), datetime(2026, 3, 27, tzinfo=UTC)),
    )
    monkeypatch.setattr(lc_mod, "was_halted_during", lambda *a, **k: False)  # clean window
    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert lc.verdict == PASS_NON_INFERIORITY  # veto absent → normal graduated verdict
    assert lc.passed is True


def test_live_confirmation_skips_veto_when_no_window(monkeypatch):
    db = FakeDb()
    cfg = _prereg_passing_challenger(db)
    monkeypatch.setattr(lc_mod, "_live_settled_window", lambda *a, **k: None)  # no scored window
    # was_halted_during must not even be consulted when there is no window.
    monkeypatch.setattr(
        lc_mod,
        "was_halted_during",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not query halts")),
    )
    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert lc.passed is True


def test_live_settled_window_aggregates_min_max():
    class _AggDb:
        def fetch_all_dicts(self, query, params=None):
            assert "MIN(window_anchor)" in query and "MAX(window_anchor)" in query
            return [
                {"lo": datetime(2026, 3, 6, tzinfo=UTC), "hi": datetime(2026, 3, 27, tzinfo=UTC)}
            ]

    win = lc_mod._live_settled_window(
        _AggDb(), challenger_id="eq_v8", challenger_version=8, metric_kind="composite_rank_ic"
    )
    assert win == (datetime(2026, 3, 6, tzinfo=UTC), datetime(2026, 3, 27, tzinfo=UTC))


def test_live_settled_window_none_on_empty_or_null():
    class _EmptyDb:
        def fetch_all_dicts(self, query, params=None):
            return [{"lo": None, "hi": None}]

    assert (
        lc_mod._live_settled_window(
            _EmptyDb(), challenger_id="x", challenger_version=1, metric_kind="composite_rank_ic"
        )
        is None
    )
