from __future__ import annotations

import pytest

from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent
from sibyl.trading.crypto_rv_overlay.paired_stats import (
    _dedup_settled_rows,
    compute_paired_comparison,
    evaluate_stop_go,
)


def _settled(
    event_ticker,
    variant,
    pnl,
    *,
    cycle="c1",
    outcome_yes=True,
    side="yes",
    opened_at="2026-07-22T00:00:00+00:00",
    settled_at="2026-07-22T01:00:00+00:00",
):
    return SoakEvent(
        event_ticker=event_ticker,
        density_variant=variant,
        cycle_id=cycle,
        traded=True,
        side=side,
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        picked_off=False,
        as_halted=False,
        skip_reason=None,
        opened_at=opened_at,
        settled_at=settled_at,
        outcome_yes=outcome_yes,
        event_pnl_cents=float(pnl),
    )


def _skip(event_ticker, variant, reason, *, cycle="c1"):
    return SoakEvent(
        event_ticker=event_ticker,
        density_variant=variant,
        cycle_id=cycle,
        traded=False,
        side=None,
        entry_price_cents=None,
        n_contracts=None,
        fee_cents=None,
        picked_off=False,
        as_halted=False,
        skip_reason=reason,
        opened_at=None,
        settled_at=None,
        outcome_yes=None,
        event_pnl_cents=None,
    )


class TestComputePairedComparison:
    def test_only_settled_traded_events_count(self):
        events = [
            _settled("E1", "v18", 100),
            SoakEvent(  # untraded skip -- must be excluded
                event_ticker="E2",
                density_variant="v18",
                cycle_id="c1",
                traded=False,
                side=None,
                entry_price_cents=None,
                n_contracts=None,
                fee_cents=None,
                picked_off=False,
                as_halted=False,
                skip_reason="spread_out_of_band",
                opened_at=None,
                settled_at=None,
                outcome_yes=None,
                event_pnl_cents=None,
            ),
        ]
        result = compute_paired_comparison(events)
        assert result.n_v18 == 1

    def test_v18_vs_no_trade_uses_v18_events_mean(self):
        events = [_settled(f"E{i}", "v18", 50) for i in range(20)]
        result = compute_paired_comparison(events)
        assert result.v18_mean_pnl_cents == 50.0

    def test_paired_v18_vs_lognormal_matches_by_event_and_cycle(self):
        events = [
            _settled("E1", "v18", 80, cycle="c1"),
            _settled("E1", "lognormal", 30, cycle="c1"),
            _settled("E2", "v18", 60, cycle="c2"),
            _settled("E2", "lognormal", 60, cycle="c2"),
            _settled("E3", "v18", 100, cycle="c3"),  # unmatched -- no lognormal leg
        ]
        result = compute_paired_comparison(events)
        assert result.n_paired == 2
        assert result.paired_mean_delta_cents == (80 - 30 + 60 - 60) / 2

    def test_adverse_selection_rate(self):
        # AS = a fill that settled OPPOSITE the trade's edge direction:
        # side=yes and outcome_yes=False, or side=no and outcome_yes=True.
        events = [
            _settled("E1", "v18", -45, side="yes", outcome_yes=False),  # adverse
            _settled("E2", "v18", 55, side="yes", outcome_yes=True),  # not adverse
        ]
        result = compute_paired_comparison(events)
        assert result.as_rate == 0.5

    def test_as_rate_is_v18_scoped_not_pooled(self):
        # panel-review fix: the gate-driving as_rate must reflect ONLY v18's
        # trades (the promotion decision is about v18). A lognormal adverse trade
        # must NOT inflate the gate's as_rate — but it IS visible in the pooled
        # diagnostic. Here v18 has 0 adverse (as_rate=0) while pooled sees 1/3.
        events = [
            _settled("E1", "v18", 55, side="yes", outcome_yes=True),  # v18, not adverse
            _settled("E2", "v18", 55, side="yes", outcome_yes=True),  # v18, not adverse
            _settled("E3", "lognormal", -45, side="yes", outcome_yes=False),  # lognormal adverse
        ]
        result = compute_paired_comparison(events)
        assert result.as_rate == 0.0  # v18-scoped: no v18 adverse
        assert result.as_rate_pooled == pytest.approx(1 / 3)  # pooled: the lognormal one

    def test_picked_off_rate(self):
        e1 = _settled("E1", "v18", 10)
        e2 = _settled("E2", "v18", 10)
        object.__setattr__(e1, "picked_off", True)
        result = compute_paired_comparison([e1, e2])
        assert result.picked_off_rate == 0.5

    def test_empty_events_gives_zero_counts(self):
        result = compute_paired_comparison([])
        assert result.n_v18 == 0
        assert result.n_paired == 0

    def test_duplicate_traded_row_from_crash_resettle_counted_once(self):
        # Simulates the settle-then-mark-closed crash window: append_soak_event
        # durably wrote the traded row, then the process died before
        # state.mark_closed removed the leg from the sidecar -- restart
        # re-settles the same rehydrated leg (same event_ticker/variant/
        # opened_at) and appends a second, duplicate traded row.
        events = [
            _settled(
                "E1",
                "v18",
                100,
                opened_at="2026-07-22T00:00:00+00:00",
                settled_at="2026-07-22T01:00:00+00:00",
            ),
            _settled(
                "E1",
                "v18",
                100,
                opened_at="2026-07-22T00:00:00+00:00",
                settled_at="2026-07-22T02:00:00+00:00",
            ),
            _settled("E1", "lognormal", 40, opened_at="2026-07-22T00:00:00+00:00"),
        ]
        result = compute_paired_comparison(events)
        assert result.n_v18 == 1
        assert result.v18_mean_pnl_cents == 100.0
        assert result.n_paired == 1
        assert result.paired_mean_delta_cents == 60.0

    def test_distinct_reentry_legs_both_counted(self):
        # Same event+variant but a DIFFERENT opened_at is a legitimate
        # re-entry (the bracket closed, then traded again later) -- the
        # dedup must not collapse these.
        events = [
            _settled("E1", "v18", 100, opened_at="2026-07-22T00:00:00+00:00"),
            _settled("E1", "v18", -50, opened_at="2026-07-22T05:00:00+00:00"),
        ]
        result = compute_paired_comparison(events)
        assert result.n_v18 == 2
        assert result.v18_mean_pnl_cents == 25.0

    def test_duplicate_skip_rows_not_deduped(self):
        # Multiple skip rows per (event, variant) across cycles are
        # legitimate (one per poll cycle the bracket was evaluated) and must
        # all be counted -- the dedup is traded-only.
        events = [
            _skip("E1", "v18", "spread_out_of_band", cycle="c1"),
            _skip("E1", "v18", "spread_out_of_band", cycle="c2"),
            _skip("E1", "v18", "spread_out_of_band", cycle="c3"),
            _settled("E1", "v18", 100),
        ]
        result = compute_paired_comparison(events)
        # Skip rows don't feed compute_paired_comparison's counters directly,
        # so assert via the dedup helper itself for a direct, unambiguous check.
        deduped = _dedup_settled_rows(events)
        skip_rows = [e for e in deduped if not e.traded]
        assert len(skip_rows) == 3
        assert result.n_v18 == 1


class TestEvaluateStopGo:
    def test_stop_on_high_as_rate_at_n100(self):
        events = [_settled(f"E{i}", "v18", -10, side="yes", outcome_yes=False) for i in range(100)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=100) == "STOP"

    def test_stop_on_bad_mean_pnl_at_n100(self):
        events = [_settled(f"E{i}", "v18", -400, side="yes", outcome_yes=True) for i in range(100)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=100) == "STOP"

    def test_continue_below_n100(self):
        events = [_settled(f"E{i}", "v18", -10, side="yes", outcome_yes=False) for i in range(50)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=50) == "CONTINUE"

    def test_continue_between_stop_and_go_windows(self):
        events = [_settled(f"E{i}", "v18", 50, side="yes", outcome_yes=True) for i in range(200)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=200) == "CONTINUE"

    def test_go_requires_full_criteria_at_n440(self):
        # Strong, consistent positive v18 PnL AND paired advantage over lognormal.
        events = []
        for i in range(440):
            events.append(_settled(f"E{i}", "v18", 50, cycle=f"c{i}", side="yes", outcome_yes=True))
            events.append(
                _settled(f"E{i}", "lognormal", 10, cycle=f"c{i}", side="yes", outcome_yes=True)
            )
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=440) == "GO"
