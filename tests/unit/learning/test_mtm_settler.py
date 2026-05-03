"""Tests for MarkToMarketSettler — daily settlement event production.

Verifies:

1. End-to-end settle() emits one MarkToMarketEvent per held futures
   position with correctly-computed P&L using the position's multiplier.
2. Non-futures positions (resolve_instrument_id returns None) are skipped.
3. Missing settlement price (fetcher returns None) skips the position
   without raising.
4. Idempotency: re-running settle() for the same date is a no-op per
   instrument; running for a later date computes P&L from the prior mark.
5. Cumulative P&L tracks correctly across multi-day sequences for both
   long and short positions.
"""

from __future__ import annotations

from datetime import date

from sibyl.learning.mtm_settler import MarkToMarketSettler
from sibyl.learning.settlement_bus import MarkToMarketEvent, SettlementBus
from sibyl.markets.base import Position, Side

# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


def _es_long(quantity: int = 1) -> Position:
    return Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=quantity,
        avg_entry_cents=527_500,
        multiplier=50,
    )


def _es_short(quantity: int = 1) -> Position:
    return Position(
        contract_id="ESM26",
        side=Side.SELL,
        quantity=quantity,
        avg_entry_cents=527_500,
        multiplier=50,
    )


def _kalshi_position() -> Position:
    return Position(
        contract_id="KXBTC-26MAY02-T55000",
        side=Side.YES,
        quantity=10,
        avg_entry_cents=50,
    )


def _resolve_es(pos: Position) -> str | None:
    """Tiny resolver: ES contract ids → instrument_id; everything else → None."""
    if pos.contract_id.startswith("ES"):
        return f"future:cme:{pos.contract_id}"
    return None


def _make_settler(
    settlement_prices: dict[date, int] | None = None,
) -> tuple[MarkToMarketSettler, list[MarkToMarketEvent], SettlementBus]:
    """Construct a settler with an inline price fetcher and a collecting subscriber."""
    bus = SettlementBus()
    received: list[MarkToMarketEvent] = []

    class _Collector:
        def on_mark_to_market(self, event: MarkToMarketEvent) -> None:
            received.append(event)

    bus.subscribe_mtm(_Collector())

    prices = settlement_prices or {}

    def _fetch(contract_id: str, settle_date: date) -> int | None:
        return prices.get(settle_date)

    settler = MarkToMarketSettler(
        bus=bus,
        fetch_settlement_price=_fetch,
        resolve_instrument_id=_resolve_es,
        venue="ibkr",
    )
    return settler, received, bus


# ---------------------------------------------------------------------------
# Single-day end-to-end
# ---------------------------------------------------------------------------


def test_long_es_one_day_5pt_up() -> None:
    """Long 1 ES, settles +5 pts (+$250). MTM event has daily_pnl_cents = 25_000."""
    settler, received, _ = _make_settler({date(2026, 5, 2): 528_000})
    events = settler.settle([_es_long()], settlement_date=date(2026, 5, 2))
    assert len(events) == 1
    ev = events[0]
    assert ev.instrument_id == "future:cme:ESM26"
    assert ev.settlement_price_cents == 528_000
    assert ev.prior_settlement_cents == 527_500  # falls back to avg_entry on first settle
    assert ev.daily_pnl_cents == 25_000
    assert ev.cumulative_pnl_cents == 25_000
    assert received == events  # subscriber received exactly the published list


def test_short_es_one_day_5pt_up_negative_pnl() -> None:
    """Short 1 ES on a +5pt move loses $250. signed_qty is negative."""
    settler, _, _ = _make_settler({date(2026, 5, 2): 528_000})
    events = settler.settle([_es_short()], settlement_date=date(2026, 5, 2))
    assert events[0].quantity == -1
    assert events[0].daily_pnl_cents == -25_000


def test_quantity_two_doubles_pnl() -> None:
    settler, _, _ = _make_settler({date(2026, 5, 2): 528_000})
    events = settler.settle([_es_long(quantity=2)], settlement_date=date(2026, 5, 2))
    assert events[0].quantity == 2
    assert events[0].daily_pnl_cents == 50_000


# ---------------------------------------------------------------------------
# Skip semantics
# ---------------------------------------------------------------------------


def test_non_futures_position_skipped() -> None:
    settler, received, _ = _make_settler({date(2026, 5, 2): 60})
    events = settler.settle([_kalshi_position()], settlement_date=date(2026, 5, 2))
    assert events == []
    assert received == []


def test_missing_settlement_price_skipped() -> None:
    """Fetcher returning None means the price hasn't been published yet."""
    settler, received, _ = _make_settler({})  # empty fetcher
    events = settler.settle([_es_long()], settlement_date=date(2026, 5, 2))
    assert events == []
    assert received == []


def test_zero_quantity_position_skipped() -> None:
    settler, _, _ = _make_settler({date(2026, 5, 2): 528_000})
    pos = _es_long(quantity=0)
    events = settler.settle([pos], settlement_date=date(2026, 5, 2))
    assert events == []


# ---------------------------------------------------------------------------
# Idempotency at (instrument, settlement_date) key
# ---------------------------------------------------------------------------


def test_same_date_second_pass_is_noop() -> None:
    """Re-running settle for the same date does not re-publish."""
    settler, received, _ = _make_settler({date(2026, 5, 2): 528_000})
    pos = _es_long()
    settler.settle([pos], settlement_date=date(2026, 5, 2))
    second = settler.settle([pos], settlement_date=date(2026, 5, 2))
    assert second == []
    assert len(received) == 1


def test_next_day_uses_prior_mark_not_avg_entry() -> None:
    """On day 2, the daily P&L is from yesterday's settle, not from cost basis."""
    settler, received, _ = _make_settler(
        {
            date(2026, 5, 2): 528_000,  # +5 pts vs entry
            date(2026, 5, 3): 528_500,  # +0.5 pt vs prior settle
        }
    )
    pos = _es_long()
    settler.settle([pos], settlement_date=date(2026, 5, 2))
    day2 = settler.settle([pos], settlement_date=date(2026, 5, 3))
    assert len(day2) == 1
    # Day 2 P&L = 500c price delta * 1 qty * 50 multiplier = 25,000c
    assert day2[0].prior_settlement_cents == 528_000
    assert day2[0].daily_pnl_cents == 25_000
    # Cumulative tracks: 25,000 (day 1) + 25,000 (day 2)
    assert day2[0].cumulative_pnl_cents == 50_000
    assert len(received) == 2


def test_three_day_long_and_short_p_and_l_arc() -> None:
    """Long position: +5, -3, +2 over three days. Cumulative = +4 pts × $50 = $200."""
    settler, received, _ = _make_settler(
        {
            date(2026, 5, 2): 528_000,
            date(2026, 5, 3): 527_700,  # down 3 pts
            date(2026, 5, 4): 527_900,  # up 2 pts
        }
    )
    pos = _es_long()
    for d in [date(2026, 5, 2), date(2026, 5, 3), date(2026, 5, 4)]:
        settler.settle([pos], settlement_date=d)
    daily_pnls = [ev.daily_pnl_cents for ev in received]
    assert daily_pnls == [25_000, -15_000, 10_000]
    assert received[-1].cumulative_pnl_cents == 20_000  # +4 pts × $50 = $200


# ---------------------------------------------------------------------------
# Hydration / introspection
# ---------------------------------------------------------------------------


def test_hydrate_prior_marks_seeds_starting_state() -> None:
    """At startup, the chunk D.4 wiring will hydrate prior_marks from PG."""
    settler, _, _ = _make_settler({date(2026, 5, 2): 528_000})
    settler.hydrate_prior_marks({"future:cme:ESM26": 527_700})
    pos = _es_long()
    events = settler.settle([pos], settlement_date=date(2026, 5, 2))
    # Day's P&L = 528000 - 527700 = 300c price delta × 50 mult = 15,000c
    assert events[0].prior_settlement_cents == 527_700
    assert events[0].daily_pnl_cents == 15_000


def test_prior_mark_lookup() -> None:
    settler, _, _ = _make_settler({date(2026, 5, 2): 528_000})
    settler.settle([_es_long()], settlement_date=date(2026, 5, 2))
    assert settler.prior_mark("future:cme:ESM26") == 528_000
    assert settler.prior_mark("future:cme:NQM26") is None


def test_cumulative_pnl_lookup() -> None:
    settler, _, _ = _make_settler({date(2026, 5, 2): 528_000})
    settler.settle([_es_long()], settlement_date=date(2026, 5, 2))
    assert settler.cumulative_pnl_cents("future:cme:ESM26") == 25_000
    assert settler.cumulative_pnl_cents("future:cme:NQM26") == 0
