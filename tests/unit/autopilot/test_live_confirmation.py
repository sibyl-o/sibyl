"""Tests for the Layer-1 live-settled confirmation gate (ADR-021 Phase-2 PR-C).

Covers the graduated decision rule (INSUFFICIENT / NON-INFERIORITY / SUPERIORITY /
FAIL-on-mismatch), the pre-registration store (idempotent, frozen incumbent), the
``live_confirmation`` DB entry point (no-pre-reg → INSUFFICIENT; frozen incumbent
used), and the advisory-vs-mandatory AND-gate combinator.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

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
    metric_kind_for_domain,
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


def test_metric_kind_for_domain_crypto_is_rps() -> None:
    # Task 2: crypto's LIVE-gate metric flips from the entry-gate Brier to the
    # shadow-forecaster ledger's event-level RPS (CRYPTO_LEDGER_METRIC_KIND) — the
    # quantity the stage-2 paired comparison now actually confirms on.
    assert metric_kind_for_domain("crypto") == "rps"


def test_crypto_stage1_brier_stage2_rps_are_distinct_by_construction() -> None:
    # FIX D (panel regression-lock): the two crypto gate stages measure DIFFERENT
    # metrics by construction and must not silently converge. Stage 2 (the live
    # gate / new pre-registration default) freezes RPS; stage 1 (the entry gate /
    # validator-outcomes constant) stays Brier. If a future edit collapses these,
    # this test goes red before the gate silently double-scores one metric.
    from sibyl.monitoring.scoreboard_pairs import CRYPTO_METRIC_KIND

    assert metric_kind_for_domain("crypto") == "rps"  # stage-2 live gate
    assert CRYPTO_METRIC_KIND == "brier"  # stage-1 entry gate, unchanged
    assert metric_kind_for_domain("crypto") != CRYPTO_METRIC_KIND


def test_pre_register_trial_crypto_defaults_to_live_rps_metric() -> None:
    # Both real callers (retrain_loop.py, tournament.py) omit metric_kind and rely
    # on this default — a fresh crypto trial must freeze the LIVE metric (rps), not
    # the stage-1 entry-gate Brier.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=100)
    created = pre_register_trial(
        db,
        model_id="crypto_shadow_v1",
        model_version=1,
        domain="crypto",
        incumbent_id="crypto_v16b",
        incumbent_version=16,
        config=cfg,
    )
    assert created is True
    prereg = read_pre_registration(
        db, domain="crypto", model_id="crypto_shadow_v1", model_version=1
    )
    assert prereg is not None
    assert prereg.metric_kind == "rps"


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
    # A domain with no paired read. Weather was this example until RSI S2' gated it
    # (research.weather_live_gate); futures has none.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=3, superiority_n=10)
    pre_register_trial(
        db,
        model_id="futures_v3",
        model_version=3,
        domain="futures",
        incumbent_id="futures_v2",
        incumbent_version=2,
        config=cfg,
        metric_kind="rps",
    )
    lc = live_confirmation(
        db, domain="futures", challenger_id="futures_v3", challenger_version=3, config=cfg
    )
    assert lc.verdict == DEFERRED_DOMAIN
    assert lc.passed is False


# ── Data-quality-halt taint veto (promotion-gate hardening) ─────────────────

from datetime import UTC, datetime, timedelta  # noqa: E402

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


def test_a_multi_look_domains_halt_read_stays_fail_open(monkeypatch):
    """S2' round-3 verify N12: only a single-look domain (weather) reads its halt history
    strictly. Equities re-looks, so its read keeps the default fail-open ``strict=False``;
    the stubs above swallow the kwarg, so this records it."""
    db = FakeDb()
    cfg = _prereg_passing_challenger(db)
    monkeypatch.setattr(
        lc_mod,
        "_live_settled_window",
        lambda *a, **k: (datetime(2026, 3, 6, tzinfo=UTC), datetime(2026, 3, 27, tzinfo=UTC)),
    )
    asked: list[dict] = []

    def was_halted_during(db, *, domain, start, end, env, strict=False):
        asked.append({"domain": domain, "strict": strict})
        return False

    monkeypatch.setattr(lc_mod, "was_halted_during", was_halted_during)
    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert asked == [{"domain": "equities", "strict": False}]
    assert lc.verdict == PASS_NON_INFERIORITY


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


# ── Crypto: pre-registration + early guards (unaffected by Task 3 routing) ──
#
# ``live_confirmation`` checks pre-registration existence and a missing
# ``registered_at`` BEFORE branching by domain, so these two guard tests keep
# using a validator-outcomes JSONL fixture purely as an ``outcomes_path``
# no-op passthrough — they return before ever reaching the domain branch that
# would call either matcher.


def _crypto_rows(
    n_contracts: int, *, chal_prob: float = 0.8, inc_prob: float = 0.6, prefix: str = "KXBTC-C"
) -> list[dict[str, Any]]:
    """n settled contracts BOTH models scored (challenger closer to the outcome)."""
    rows = []
    for i in range(n_contracts):
        for model_id, prob in (("crypto_tft_v17", chal_prob), ("crypto_v16b", inc_prob)):
            rows.append(
                {
                    "contract_id": f"{prefix}{i}",
                    "model_id": model_id,
                    "domain": "crypto",
                    "side": "yes",
                    "signal_predicted_prob": prob,
                    "yes_prob": prob,
                    "actual_outcome_yes": True,
                    "decided_at": "2026-06-29T00:00:00+00:00",
                    "settled_at": "2026-06-30T00:00:00+00:00",
                }
            )
    return rows


def _write_rows(tmp_path: Path, rows: list[dict[str, Any]]) -> str:
    p = tmp_path / "validator_outcomes.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(p)


def _crypto_outcomes_file(
    tmp_path: Path, n_contracts: int, *, chal_prob: float = 0.8, inc_prob: float = 0.6
) -> str:
    return _write_rows(tmp_path, _crypto_rows(n_contracts, chal_prob=chal_prob, inc_prob=inc_prob))


def _crypto_prereg(db: FakeDb, cfg: LiveGateConfig) -> None:
    created = pre_register_trial(
        db,
        model_id="crypto_tft_v17",
        model_version=1,
        domain="crypto",
        incumbent_id="crypto_v16b",
        incumbent_version=16,
        config=cfg,
    )
    assert created is True
    prereg = read_pre_registration(db, domain="crypto", model_id="crypto_tft_v17", model_version=1)
    assert prereg is not None
    assert prereg.metric_kind == "rps"  # the live-gate quantity (Task 2), frozen into the trial


def test_crypto_no_pre_registration_is_insufficient(tmp_path: Path) -> None:
    db = FakeDb()  # nothing registered — an unregistered trial cannot be confirmed
    path = _crypto_outcomes_file(tmp_path, 60)
    lc = live_confirmation(
        db,
        domain="crypto",
        challenger_id="crypto_tft_v17",
        challenger_version=1,
        outcomes_path=path,
    )
    assert lc.verdict == NO_PRE_REGISTRATION
    assert lc.passed is False


def test_crypto_missing_registered_at_fails_closed(tmp_path: Path) -> None:
    # registered_at is NOT NULL DEFAULT now() in migration 044 — a missing value
    # means a broken read; the gate must refuse to confirm in-sample.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=5, superiority_n=100, epsilon_degradation=0.02, margin=0.01)
    _crypto_prereg(db, cfg)
    for row in db.prereg.values():
        row["registered_at"] = None
    path = _crypto_outcomes_file(tmp_path, 30)

    lc = live_confirmation(
        db,
        domain="crypto",
        challenger_id="crypto_tft_v17",
        challenger_version=1,
        config=cfg,
        outcomes_path=path,
    )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "registered_at" in lc.reason


# ── Crypto: live_confirmation routes to the ledger matcher (Task 3, #1198) ──
#
# ``crypto_paired_comparison_ledger``'s own OOS SQL semantics (predicted_at AND
# settled_at >= since, at both query levels) are unit-tested at the matcher
# level in tests/unit/monitoring/test_scoreboard_pairs_ledger.py (Task 1) with
# a SQL-aware fake db. Here we test ONLY what Task 3 adds on top of that: the
# routing itself — the frozen-metric guard, the None-guard, `since` forwarding
# from the frozen `registered_at`, the sign convention end-to-end, and that
# the equities path is untouched. The matcher is monkeypatched, never
# re-derived (the old validator-outcomes JSONL fixtures above are irrelevant
# to this branch — crypto no longer reads that file through this entry point).


def _ledger_pc(
    *,
    n_matched: int,
    mean_delta: float | None = 0.02,
    ci_low: float | None = 0.01,
    ci_high: float | None = 0.03,
    sufficient: bool = True,
    low_sample: bool = False,
    min_n: int = 10,
) -> PairedComparison:
    """A ``PairedComparison`` shaped like the real ledger matcher's return value:
    event-level RPS, lower-is-better, positive delta = challenger better."""
    return PairedComparison(
        domain="crypto",
        metric_kind="rps",
        higher_is_better=False,
        challenger_id="crypto_tft_v17",
        challenger_version=1,
        incumbent_id="crypto_v16b",
        incumbent_version=16,
        match_key=("scalar_bracket_event_id",),
        n_matched=n_matched,
        n_dropped_universe_mismatch=0,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=sufficient,
        min_n=min_n,
        verdict_inputs={"source": "alpha_ledger"},
    )


def test_crypto_ledger_superior_comparison_passes(monkeypatch) -> None:
    # (a) LOCKS the sign convention end-to-end: the matcher's own inc-chal delta
    # (positive = challenger better, lower RPS) clears the margin at a mature n
    # -> a PASS_* verdict, read straight off the matcher's PairedComparison
    # exactly like the equities path already does.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20, epsilon_degradation=0.02, margin=0.01)
    _crypto_prereg(db, cfg)

    def _fake_matcher(db_arg: Any, **kwargs: Any) -> PairedComparison:
        return _ledger_pc(n_matched=25, mean_delta=0.05, ci_low=0.03, ci_high=0.07, min_n=10)

    monkeypatch.setattr(lc_mod, "crypto_paired_comparison_ledger", _fake_matcher)

    lc = live_confirmation(
        db, domain="crypto", challenger_id="crypto_tft_v17", challenger_version=1, config=cfg
    )
    assert lc.verdict == PASS_SUPERIORITY
    assert lc.passed is True
    assert lc.metric_kind == "rps"


def test_crypto_ledger_none_is_insufficient_no_exception_warning_logged(
    monkeypatch, caplog
) -> None:
    # (b) matcher returns None (empty ledger window) -> INSUFFICIENT, reason
    # mentions "no paired ledger rows", never an exception, WARNING logged.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    _crypto_prereg(db, cfg)
    monkeypatch.setattr(lc_mod, "crypto_paired_comparison_ledger", lambda db_arg, **kw: None)

    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.live_confirmation"):
        lc = live_confirmation(
            db, domain="crypto", challenger_id="crypto_tft_v17", challenger_version=1, config=cfg
        )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "no paired ledger rows" in lc.reason
    assert any("ledger matcher returned None" in rec.message for rec in caplog.records)


def test_crypto_frozen_brier_prereg_is_insufficient_matcher_never_called(monkeypatch) -> None:
    # (c) an in-flight crypto pre-reg frozen with the OLD entry-gate metric
    # (metric_kind="brier", pre-Task-2) is permanently unconfirmable via the
    # ledger source — the operator re-registers or cancels it; NEVER re-frozen.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    pre_register_trial(
        db,
        model_id="crypto_tft_v17",
        model_version=1,
        domain="crypto",
        incumbent_id="crypto_v16b",
        incumbent_version=16,
        config=cfg,
        metric_kind="brier",
    )
    calls: list[dict[str, Any]] = []

    def _fake_matcher(db_arg: Any, **kwargs: Any) -> PairedComparison:
        calls.append(kwargs)
        return _ledger_pc(n_matched=25)

    monkeypatch.setattr(lc_mod, "crypto_paired_comparison_ledger", _fake_matcher)

    lc = live_confirmation(
        db, domain="crypto", challenger_id="crypto_tft_v17", challenger_version=1, config=cfg
    )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "unconfirmable via the ledger source" in lc.reason
    assert len(calls) == 0  # the frozen-metric guard runs BEFORE the matcher call


def test_crypto_unparseable_registered_at_fails_closed_matcher_never_called(monkeypatch) -> None:
    # Fail-closed on a NON-EMPTY but garbage registered_at (distinct from the
    # missing/None guard, which trips earlier): _parse_registered_at raises
    # ValueError -> None -> the parse guard returns INSUFFICIENT BEFORE the
    # ledger matcher is ever called. Never a crash, never a pass.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    _crypto_prereg(db, cfg)
    for row in db.prereg.values():
        row["registered_at"] = "not-a-date"
    calls: list[dict[str, Any]] = []

    def _fake_matcher(db_arg: Any, **kwargs: Any) -> PairedComparison:
        calls.append(kwargs)
        return _ledger_pc(n_matched=25)

    monkeypatch.setattr(lc_mod, "crypto_paired_comparison_ledger", _fake_matcher)

    lc = live_confirmation(
        db, domain="crypto", challenger_id="crypto_tft_v17", challenger_version=1, config=cfg
    )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "registered_at" in lc.reason and "unparseable" in lc.reason
    assert len(calls) == 0  # the parse guard returns BEFORE the matcher call


def test_crypto_ledger_matcher_called_with_since_from_registered_at(monkeypatch) -> None:
    # (d) the ledger matcher is called with `since` == the prereg's registered_at
    # (parsed to a datetime), plus the frozen challenger/incumbent identities.
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    _crypto_prereg(db, cfg)
    prereg = read_pre_registration(db, domain="crypto", model_id="crypto_tft_v17", model_version=1)
    assert prereg is not None
    expected_since = lc_mod._parse_registered_at(prereg.registered_at)
    assert expected_since is not None

    captured: dict[str, Any] = {}

    def _fake_matcher(db_arg: Any, **kwargs: Any) -> PairedComparison:
        captured.update(kwargs)
        return _ledger_pc(n_matched=5, sufficient=False, low_sample=True, min_n=10)

    monkeypatch.setattr(lc_mod, "crypto_paired_comparison_ledger", _fake_matcher)
    live_confirmation(
        db, domain="crypto", challenger_id="crypto_tft_v17", challenger_version=1, config=cfg
    )
    assert captured["since"] == expected_since
    assert captured["challenger"] == ("crypto_tft_v17", 1)
    assert captured["incumbent"] == ("crypto_v16b", 16)


def test_equities_still_routes_to_paired_comparison_unchanged(monkeypatch) -> None:
    # (e) regression: a crypto-branch change must not touch the equities path —
    # it must still call `paired_comparison` (never the crypto ledger matcher).
    db = FakeDb()
    cfg = _prereg_passing_challenger(db)
    real_paired_comparison = lc_mod.paired_comparison  # capture before patching
    calls: list[dict[str, Any]] = []

    def _spy(db_arg: Any, **kwargs: Any) -> PairedComparison:
        calls.append(kwargs)
        return real_paired_comparison(db_arg, **kwargs)

    monkeypatch.setattr(lc_mod, "paired_comparison", _spy)
    monkeypatch.setattr(
        lc_mod,
        "crypto_paired_comparison_ledger",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("equities must not call the crypto ledger matcher")
        ),
    )
    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert lc.verdict == PASS_NON_INFERIORITY
    assert lc.passed is True
    assert len(calls) == 1
    assert calls[0]["domain"] == "equities"
    assert calls[0]["since"] is None


# ── Panel wave: defense-in-depth guards (PR #1205 merge-gate) ───────────────


def test_equities_paired_comparison_none_is_insufficient_not_crash(monkeypatch) -> None:
    # FIX A: the equities else-branch must be SYMMETRIC with the crypto None-guard.
    # paired_comparison never returns None today, but a capital gate must not rely
    # on an implicit invariant — a None must fail-closed to INSUFFICIENT, never
    # AttributeError inside decide_live_confirmation (pc.n_matched on None).
    db = FakeDb()
    cfg = _prereg_passing_challenger(db)
    monkeypatch.setattr(lc_mod, "paired_comparison", lambda *a, **k: None)

    lc = live_confirmation(
        db, domain="equities", challenger_id="eq_v8", challenger_version=8, config=cfg
    )
    assert lc.verdict == INSUFFICIENT  # fail-closed, NOT a crash, NOT a pass
    assert lc.passed is False
    assert lc.pre_registered is True
    assert "no paired rows" in lc.reason


def test_crypto_stale_registration_beyond_ceiling_fails_closed(monkeypatch) -> None:
    # FIX B: a trial registered older than the ledger window ceiling (365d) would
    # have `cutoff = now-365d` silently TIGHTEN past `since`, dropping valid
    # post-registration evidence. Make it explicit + fail-closed BEFORE the matcher
    # is called (a 400-day-old registration → INSUFFICIENT, matcher 0 calls).
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    _crypto_prereg(db, cfg)
    stale = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    for row in db.prereg.values():
        row["registered_at"] = stale
    calls: list[dict[str, Any]] = []

    def _fake_matcher(db_arg: Any, **kwargs: Any) -> PairedComparison:
        calls.append(kwargs)
        return _ledger_pc(n_matched=25)

    monkeypatch.setattr(lc_mod, "crypto_paired_comparison_ledger", _fake_matcher)

    lc = live_confirmation(
        db, domain="crypto", challenger_id="crypto_tft_v17", challenger_version=1, config=cfg
    )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "older than" in lc.reason and "ceiling" in lc.reason
    assert len(calls) == 0  # the ceiling guard returns BEFORE the matcher call


def test_parse_registered_at_accepts_z_suffix_and_datetime_input() -> None:
    # FIX C: harden the parse against a trailing-Z string and a datetime input
    # (defense-in-depth — the real read always str()s, but a capital gate should
    # not depend on that). Keep the ValueError→None fail-closed contract.
    z = lc_mod._parse_registered_at("2026-06-28T00:00:00Z")
    assert z == datetime(2026, 6, 28, tzinfo=UTC)  # "Z" normalized, not None

    naive = lc_mod._parse_registered_at(datetime(2026, 6, 28))
    assert naive == datetime(2026, 6, 28, tzinfo=UTC)  # datetime input → UTC-aware

    aware = datetime(2026, 6, 28, 12, tzinfo=UTC)
    assert lc_mod._parse_registered_at(aware) is aware  # already tz-aware, returned as-is

    assert lc_mod._parse_registered_at(None) is None  # empty → None
    assert lc_mod._parse_registered_at("not-a-date") is None  # unparseable → None (fail-closed)


# ── Binary domains (WS1 PR-3): routing to binary_paired_comparison_ledger ──
# The matcher's own semantics (pairing, Brier sign, fairness predicate, event
# dedup) are unit-tested in tests/unit/monitoring/test_scoreboard_pairs_binary.py.
# Here: only the routing — LIVE_GATE_DOMAINS membership, the frozen "brier"
# metric, since-forwarding, the None-guard, and the frozen-metric guard.


def _binary_pc(*, n_matched: int, mean_delta: float = 0.03) -> PairedComparison:
    return PairedComparison(
        domain="mlb",
        metric_kind="brier",
        higher_is_better=False,
        challenger_id="mlb_chal",
        challenger_version=2,
        incumbent_id="mlb_20260712",
        incumbent_version=1,
        match_key=("contract_id",),
        n_matched=n_matched,
        n_dropped_universe_mismatch=0,
        mean_delta=mean_delta,
        delta_ci_low=mean_delta - 0.01,
        delta_ci_high=mean_delta + 0.01,
        low_sample=False,
        sufficient=True,
        min_n=10,
        verdict_inputs={"source": "alpha_ledger"},
    )


def _binary_prereg(db: FakeDb, cfg: LiveGateConfig) -> None:
    created = pre_register_trial(
        db,
        model_id="mlb_chal",
        model_version=2,
        domain="mlb",
        incumbent_id="mlb_20260712",
        incumbent_version=1,
        config=cfg,
    )
    assert created is True
    prereg = read_pre_registration(db, domain="mlb", model_id="mlb_chal", model_version=2)
    assert prereg is not None
    assert prereg.metric_kind == "brier"  # metric_kind_for_domain froze the ledger quantity


def test_binary_domains_are_live_gated_and_weather_since_rsi_s2() -> None:
    for d in ("mlb", "nfl", "nhl", "economics"):
        assert d in lc_mod.LIVE_GATE_DOMAINS
        assert lc_mod.metric_kind_for_domain(d) == "brier"
    assert "weather" in lc_mod.LIVE_GATE_DOMAINS
    assert lc_mod.metric_kind_for_domain("weather") == "weather_event_brier_look1"
    assert "futures" not in lc_mod.LIVE_GATE_DOMAINS


def test_binary_ledger_superior_comparison_passes(monkeypatch) -> None:
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20, epsilon_degradation=0.02, margin=0.01)
    _binary_prereg(db, cfg)
    captured: list[dict[str, Any]] = []

    def _fake_matcher(db_arg: Any, **kwargs: Any) -> PairedComparison:
        captured.append(kwargs)
        return _binary_pc(n_matched=25, mean_delta=0.05)

    monkeypatch.setattr(lc_mod, "binary_paired_comparison_ledger", _fake_matcher)

    lc = live_confirmation(
        db, domain="mlb", challenger_id="mlb_chal", challenger_version=2, config=cfg
    )
    assert lc.verdict == PASS_SUPERIORITY
    assert lc.passed is True
    assert lc.metric_kind == "brier"
    # since forwarded from the frozen registered_at (the OOS window).
    assert captured and captured[0].get("since") is not None
    assert captured[0].get("domain") == "mlb"


def test_binary_ledger_none_is_insufficient(monkeypatch, caplog) -> None:
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    _binary_prereg(db, cfg)
    monkeypatch.setattr(lc_mod, "binary_paired_comparison_ledger", lambda db_arg, **kw: None)

    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.live_confirmation"):
        lc = live_confirmation(
            db, domain="mlb", challenger_id="mlb_chal", challenger_version=2, config=cfg
        )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "no paired ledger rows" in lc.reason


def test_binary_frozen_rank_ic_prereg_unconfirmable_matcher_never_called(monkeypatch) -> None:
    """A stale pre-PR-3 sports trial frozen with the old default metric
    ("rank_ic") is permanently unconfirmable — re-register or cancel."""
    db = FakeDb()
    cfg = LiveGateConfig(min_n=10, superiority_n=20)
    pre_register_trial(
        db,
        model_id="mlb_chal",
        model_version=2,
        domain="mlb",
        incumbent_id="mlb_20260712",
        incumbent_version=1,
        config=cfg,
        metric_kind="rank_ic",
    )
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        lc_mod,
        "binary_paired_comparison_ledger",
        lambda db_arg, **kw: calls.append(kw) or _binary_pc(n_matched=25),
    )
    lc = live_confirmation(
        db, domain="mlb", challenger_id="mlb_chal", challenger_version=2, config=cfg
    )
    assert lc.verdict == INSUFFICIENT
    assert lc.passed is False
    assert "unconfirmable" in lc.reason
    assert calls == []  # the matcher is never consulted on a stale-metric trial


# ── RSI S3a-1 (b): the pre-registration on the caller's cursor ───────────────────────


class _Cursor:
    """A DB-API cursor over :class:`FakeDb`'s pre-registration table."""

    def __init__(self, db: FakeDb, *, down: bool = False) -> None:
        self.db, self.down, self.sql, self._one = db, down, [], None

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        if self.down:
            raise RuntimeError("current transaction is aborted")
        self.sql.append(query)
        self._one = self.db.execute_returning(query, params)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._one


def test_pre_register_trial_on_is_the_same_trial_on_the_callers_cursor() -> None:
    """One parameter builder for both writers: the cursor-level write freezes exactly the
    trial ``pre_register_trial`` freezes, with the same first-wins INSERT."""
    from sibyl.autopilot.live_confirmation import _PREREG_INSERT, pre_register_trial_on

    cfg = LiveGateConfig(min_n=60, superiority_n=60, epsilon_degradation=0.02, margin=0.02)
    kw = {"model_id": "theta_a", "model_version": 3, "domain": "weather",
          "incumbent_id": "weather_v2", "incumbent_version": 2, "config": cfg}  # fmt: skip
    via_db, via_cur = FakeDb(), FakeDb()
    assert pre_register_trial(via_db, **kw) is True
    cur = _Cursor(via_cur)
    assert pre_register_trial_on(cur, **kw) is True
    assert via_cur.prereg == via_db.prereg and cur.sql == [_PREREG_INSERT]
    assert pre_register_trial_on(cur, **{**kw, "incumbent_id": "weather_v9"}) is False
    (row,) = via_cur.prereg.values()
    assert row["incumbent_id"] == "weather_v2" and row["metric_kind"] == "weather_event_brier_look1"


def test_both_writers_return_the_id_their_own_insert_created() -> None:
    """PR-B round 5: ``pre_register_trial_id`` and its cursor twin (the weather flip's
    ``then=``) return the INSERT's own ``RETURNING trial_id``, and None on a conflict,
    never the id of the row an EARLIER call froze. The bool writers keep their answer."""
    from sibyl.autopilot.live_confirmation import (
        pre_register_trial_id,
        pre_register_trial_id_on,
        pre_register_trial_on,
    )

    cfg = LiveGateConfig(min_n=60, superiority_n=60, epsilon_degradation=0.02, margin=0.02)
    kw = {"model_id": "theta_a", "model_version": 3, "domain": "weather",
          "incumbent_id": "weather_v2", "incumbent_version": 2, "config": cfg}  # fmt: skip
    via_db, via_cur = FakeDb(), FakeDb()
    assert pre_register_trial_id(via_db, **kw) == 1
    assert pre_register_trial_id(via_db, **{**kw, "model_id": "theta_b"}) == 2
    assert pre_register_trial_id(via_db, **kw) is None  # theta_a's trial is id 1: not this call's
    cur = _Cursor(via_cur)
    assert pre_register_trial_id_on(cur, **kw) == 1
    assert pre_register_trial_id_on(cur, **{**kw, "model_id": "theta_b"}) == 2
    assert pre_register_trial_id_on(cur, **kw) is None
    assert pre_register_trial_on(cur, **{**kw, "model_id": "theta_c"}) is True
    assert pre_register_trial_on(cur, **kw) is False


def test_pre_register_trial_on_raises_so_the_callers_transaction_rolls_back() -> None:
    from sibyl.autopilot.live_confirmation import pre_register_trial_on

    db = FakeDb()
    with pytest.raises(RuntimeError, match="aborted"):
        pre_register_trial_on(
            _Cursor(db, down=True), model_id="theta_a", model_version=1, domain="weather",
            incumbent_id="weather_v2", incumbent_version=2, config=LiveGateConfig(),
        )  # fmt: skip
    assert db.prereg == {}
