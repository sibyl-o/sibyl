"""PnLTracker primitives for the #2358 restatement: preview, keyed adjustment, bankroll re-seed.

The restatement writes the SAME keyed adjustment to the ledger and to the checkpoint, and
re-runs after a partial apply. These pin the checkpoint half: a key books once and
survives a save/load round trip, and a re-seed moves bankroll, never P&L.
"""

from __future__ import annotations

import copy
import json

from hypothesis import given, settings
from hypothesis import strategies as st

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker


def _tracker_with_position() -> PnLTracker:
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill("KXHIGHNY-26SEP26-B80.5", Side.YES, 30, 10)
    return t


class TestKeyedAdjustment:
    def test_a_key_books_once(self) -> None:
        t = PnLTracker(initial_equity_cents=100_000)
        assert t.record_adjustment(-700, key="s1:venue_restatement") is True
        assert t.record_adjustment(-700, key="s1:venue_restatement") is False
        assert t.realized_pnl_cents == -700
        assert t._cash_cents == 99_300  # noqa: SLF001

    def test_different_keys_both_book(self) -> None:
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_adjustment(-700, key="s1:venue_restatement")
        t.record_adjustment(250, key="s2:venue_restatement")
        assert t.realized_pnl_cents == -450

    def test_an_unkeyed_adjustment_still_repeats(self) -> None:
        """The fold replays unkeyed adjustments; each one is a real event and must book."""
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_adjustment(100)
        t.record_adjustment(100)
        assert t.realized_pnl_cents == 200


class TestBankrollReseed:
    def test_a_deposit_moves_initial_and_cash_never_realized(self) -> None:
        t = _tracker_with_position()
        t.record_adjustment(5_000)
        before_realized = t.realized_pnl_cents
        before_equity = t.total_equity_cents
        ok_before, residual_before = t.check_accounting_consistency()
        assert t.record_bankroll_reseed(-20_000, key="weather:bankroll_reseed:2026-09-27") is True
        assert t.realized_pnl_cents == before_realized
        assert t._initial_equity_cents == 80_000  # noqa: SLF001
        assert t.total_equity_cents == before_equity - 20_000
        assert t.check_accounting_consistency() == (ok_before, residual_before)

    def test_a_withdrawal_brings_equity_to_the_bankroll_exactly(self) -> None:
        """Ruling 2: both books end at EXACTLY the bankroll, so D may be negative."""
        t = _tracker_with_position()
        t.record_adjustment(3_534_582)
        t.update_unrealized_from_market({"KXHIGHNY-26SEP26-B80.5": 25})
        d = 100_000 - t.total_equity_cents
        assert d < 0
        t.record_bankroll_reseed(d, key="weather_ensemble:bankroll_reseed:2026-09-27")
        assert t.total_equity_cents == 100_000

    def test_a_reseed_key_applies_once(self) -> None:
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_bankroll_reseed(5_000, key="k")
        assert t.record_bankroll_reseed(5_000, key="k") is False
        assert t._initial_equity_cents == 105_000  # noqa: SLF001

    def test_adjustment_and_reseed_share_one_key_space(self) -> None:
        """A key is an event identity. The same identity must not book as two kinds of event."""
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_adjustment(10, key="k")
        assert t.record_bankroll_reseed(10, key="k") is False


class TestCheckpointRoundTrip:
    def test_applied_keys_survive_save_and_load(self, tmp_path) -> None:
        t = _tracker_with_position()
        t.record_adjustment(-700, key="s1:venue_restatement")
        t.record_bankroll_reseed(-1_000, key="weather:bankroll_reseed:2026-09-27")
        p = tmp_path / "ckpt.json"
        t.save_checkpoint(p)
        back = PnLTracker.from_checkpoint(p)
        assert back.applied_adjustment_keys == {
            "s1:venue_restatement",
            "weather:bankroll_reseed:2026-09-27",
        }
        assert back.record_adjustment(-700, key="s1:venue_restatement") is False
        assert back._initial_equity_cents == 99_000  # noqa: SLF001

    def test_a_book_never_restated_writes_the_same_keys_as_before(self, tmp_path) -> None:
        """Every other book's checkpoint keeps its exact shape: the new key is written only when used."""
        t = _tracker_with_position()
        p = tmp_path / "ckpt.json"
        t.save_checkpoint(p)
        assert "applied_adjustment_keys" not in json.loads(p.read_text())

    def test_a_checkpoint_from_before_the_field_loads_with_no_keys(self, tmp_path) -> None:
        t = _tracker_with_position()
        p = tmp_path / "ckpt.json"
        t.save_checkpoint(p)
        assert PnLTracker.from_checkpoint(p).applied_adjustment_keys == frozenset()


# ── preview_settlement is settle_contract without the side effects ──────────────────

_fill = st.tuples(
    st.sampled_from([Side.YES, Side.NO]),
    st.integers(min_value=1, max_value=99),
    st.integers(min_value=1, max_value=200),
)


@settings(deadline=None, max_examples=300)
@given(fills=st.lists(_fill, min_size=1, max_size=8), outcome_yes=st.booleans())
def test_preview_equals_what_settle_contract_books(fills, outcome_yes) -> None:
    """Over random fill streams (including opposite-side netting and flips), the
    preview is exactly what settling books, and previewing changes nothing."""
    t = PnLTracker(initial_equity_cents=100_000, log_flips=False)
    for side, px, q in fills:
        t.record_fill("C", side, px, q)
    before = copy.deepcopy(t.__dict__)
    preview = t.preview_settlement("C", outcome_yes)
    assert t.__dict__ == before
    assert preview == t.settle_contract("C", outcome_yes)


def test_preview_of_a_directional_position_is_zero_as_settle_refuses_it() -> None:
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill("VXU26", Side.BUY, 2_000, 1)
    assert t.preview_settlement("VXU26", True) == 0
    assert t.preview_settlement("VXU26", False) == 0


def test_preview_of_no_position_is_none() -> None:
    assert PnLTracker(initial_equity_cents=100_000).preview_settlement("C", True) is None
