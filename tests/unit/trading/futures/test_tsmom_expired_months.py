"""TSMOM nets only LIVE contract months, and never leaves the live position beyond the cap.

futures-01 (2026-10-09 dashboard inspection, #2479 D2): the index book held VXN26 +5,
VXQ26 +3 and VXU26 -3, which settled 2026-07-22, 08-19 and 09-16 by the registry's own
VIX rule, plus the live VXV26 -11. ``_group_positions_by_root`` summed every month
(+5 +3 -3 -11 = -6), so current equalled the -6 target, delta was 0, and the live short
sat at 1.8x target, over ``max_contracts_per_family = 10``. The commodity book's expired
NGN26 -10 did the opposite: it turned a +10 target into a BUY 20 (the NGV26 buy-20 in the
book's signal registry, 2026-09-28).

The positions below are the two live checkpoints read read-only from gmk on 2026-10-09
(data/paper_futures_state.json, data/paper_futures_commodity_state.json; avg entry =
floor of the FIFO lots' volume-weighted cost, as PnLTracker.open_positions computes it).
The equities are the books' last-day equity in the same files.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.markets.base import Position, Side
from sibyl.markets.continuous_series import ContinuousPoint
from sibyl.trading.futures.tsmom_strategy import TSMOMConfig, TSMOMStrategy

AS_OF = datetime(2026, 10, 9, 16, 0, tzinfo=UTC)
INDEX_EQUITY = 10_200_673
COMMODITY_EQUITY = 50_000_693


def _pos(cid: str, side: Side, qty: int, avg: int) -> Position:
    return Position(contract_id=cid, side=side, quantity=qty, avg_entry_cents=avg)


# data/paper_futures_state.json @ 2026-10-09 (mtime 12:29 EDT).
INDEX_BOOK = [
    _pos("VXN26", Side.BUY, 5, 50),  # fills [[50,5]]; settled 2026-07-22
    _pos("VXQ26", Side.BUY, 3, 50),  # fills [[50,1]]x3; settled 2026-08-19
    _pos("VXU26", Side.SELL, 3, 1720),  # fills [[1720,3]]; settled 2026-09-16
    _pos("VXV26", Side.SELL, 11, 1590),  # fills [[1544,4],[1487,1],[1639,6]]; LTD 10-21
    _pos("ZBZ26", Side.SELL, 1, 10200),
]
# data/paper_futures_commodity_state.json @ 2026-10-09.
COMMODITY_BOOK = [
    _pos("NGN26", Side.SELL, 10, 322),  # NG rule: LTD 2026-06-26
    _pos("6EZ26", Side.SELL, 3, 115),  # 6E rule: LTD 2026-12-14, live
]


def _trend(start: int, end: int, n: int = 260) -> list[ContinuousPoint]:
    base = date(2025, 9, 1)
    return [
        ContinuousPoint(
            observation_date=base + timedelta(days=i),
            adjusted_settle_cents=start + (end - start) * i // (n - 1),
            raw_settle_cents=start + (end - start) * i // (n - 1),
            front_month="continuous",
        )
        for i in range(n)
    ]


# VX falls to 1508 (the books' mark), NG rises to 328, 6E falls to 112, ES rises.
SERIES = {
    "VX": _trend(1_800, 1_508),
    "NG": _trend(280, 328),
    "6E": _trend(118, 112),
    "ES": _trend(500_000, 600_000),
}


def _strategy(roots: tuple[str, ...], tmp_path: Path, *, at: datetime = AS_OF, **cfg):
    config = TSMOMConfig(
        enabled_roots=roots,
        max_contracts_per_family=cfg.pop("cap", 10),
        state_dir=str(tmp_path),
        **cfg,
    )
    return TSMOMStrategy(config=config, series_fetcher=SERIES.get, clock=lambda: at)


def _last_row(tmp_path: Path) -> dict:
    lines = (tmp_path / "tsmom_state.jsonl").read_text().splitlines()
    return json.loads(lines[-1])["by_root"]


def _orders(signals) -> list[tuple[str, str, int]]:
    return [(s.contract_id, s.side.value, s.quantity) for s in signals]


# ---------------------------------------------------------------------------
# The live checkpoints, through the cycle entry point the LiveTrader calls
# ---------------------------------------------------------------------------


async def test_index_book_reduces_the_live_vx_short_to_target(tmp_path) -> None:
    strat = _strategy(("VX",), tmp_path)
    signals = await strat.generate_cycle_signals(positions=INDEX_BOOK, equity_cents=INDEX_EQUITY)

    # Live VXV26 -11 against a -6 target: buy 5 back. Netting the expired months in
    # made current -6, delta 0, and no order at all.
    assert _orders(signals) == [("VXV26", "buy", 5)]
    vx = _last_row(tmp_path)["VX"]
    assert (vx["target_quantity"], vx["current_quantity"], vx["delta"]) == (-6, -11, 5)
    # The expired months are a distinct state, not a silent drop.
    assert vx["expired_quantity"] == 5
    assert vx["expired_contracts"] == {"VXN26": 5, "VXQ26": 3, "VXU26": -3}


async def test_commodity_book_opens_ng_from_flat_not_from_the_expired_short(tmp_path) -> None:
    strat = _strategy(("NG", "6E"), tmp_path)
    signals = await strat.generate_cycle_signals(
        positions=COMMODITY_BOOK, equity_cents=COMMODITY_EQUITY
    )

    # NG target +10 (15 by vol, capped). Nothing live in NG, so buy 10 of the front
    # month, not 20: the expired NGN26 -10 cannot be closed by buying NGX26.
    # 6EZ26 -3 is live and already at its -3 target, so 6E emits nothing.
    assert _orders(signals) == [("NGX26", "buy", 10)]
    rows = _last_row(tmp_path)
    assert (rows["NG"]["current_quantity"], rows["NG"]["expired_quantity"]) == (0, -10)
    assert rows["NG"]["expired_contracts"] == {"NGN26": -10}
    assert (rows["6E"]["current_quantity"], rows["6E"]["delta"]) == (-3, 0)
    assert (rows["6E"]["expired_quantity"], rows["6E"]["expired_contracts"]) == (0, {})


# ---------------------------------------------------------------------------
# The expiry bound, pinned from both sides (registry: live while LTD >= as_of)
# ---------------------------------------------------------------------------


def _vxv_only() -> list[Position]:
    return [_pos("VXV26", Side.SELL, 11, 1590)]


def test_a_contract_is_live_on_its_last_trading_day(tmp_path) -> None:
    on_ltd = datetime(2026, 10, 21, 20, 0, tzinfo=UTC)  # VXV26 LTD = 2026-10-21
    strat = _strategy(("VX",), tmp_path, at=on_ltd)
    signals = strat.generate_signals(positions=_vxv_only(), equity_cents=INDEX_EQUITY)
    assert _orders(signals) == [("VXV26", "buy", 5)]
    assert _last_row(tmp_path)["VX"]["expired_quantity"] == 0


def test_a_contract_is_expired_the_day_after(tmp_path) -> None:
    day_after = datetime(2026, 10, 22, 0, 30, tzinfo=UTC)
    strat = _strategy(("VX",), tmp_path, at=day_after)
    signals = strat.generate_signals(positions=_vxv_only(), equity_cents=INDEX_EQUITY)
    # VXV26 is no longer live: the -6 target is opened in the new front month.
    assert _orders(signals) == [("VXX26", "sell", 6)]
    vx = _last_row(tmp_path)["VX"]
    assert (vx["current_quantity"], vx["expired_contracts"]) == (0, {"VXV26": -11})


def test_an_undatable_month_stops_its_root_trading(tmp_path) -> None:
    # F is outside ES's H/M/U/Z cycle: the registry cannot date ESF27. Counted as live
    # it would buy 2 (an expired +1 would then leave the book short of target); dropped
    # it would buy 3. Either guess can over-trade the cap, so ES places no order.
    strat = _strategy(("ES",), tmp_path)
    held = [_pos("ESF27", Side.BUY, 1, 550_000), _pos("ESZ26", Side.BUY, 1, 590_000)]
    signals = strat.generate_signals(positions=held, equity_cents=100_000_000)
    assert signals == []
    es = _last_row(tmp_path)["ES"]
    assert (es["target_quantity"], es["current_quantity"], es["delta"]) == (3, 1, 2)
    assert (es["undatable_contracts"], es["expired_quantity"]) == ({"ESF27": 1}, 0)


def test_a_datable_book_reports_no_undatable_months(tmp_path) -> None:
    strat = _strategy(("ES",), tmp_path)
    signals = strat.generate_signals(
        positions=[_pos("ESZ26", Side.BUY, 1, 590_000)], equity_cents=100_000_000
    )
    assert _orders(signals) == [("ESZ26", "buy", 2)]
    assert _last_row(tmp_path)["ES"]["undatable_contracts"] == {}


# ---------------------------------------------------------------------------
# max_contracts_per_family binds the LIVE position the order leaves behind
# ---------------------------------------------------------------------------

HUGE = 10_000_000_000  # vol sizing wants hundreds of VX contracts


def test_opening_order_stops_at_the_cap(tmp_path) -> None:
    strat = _strategy(("VX",), tmp_path)
    signals = strat.generate_signals(positions=[], equity_cents=HUGE)
    assert _orders(signals) == [("VXV26", "sell", 10)]


def test_a_live_position_beyond_the_cap_is_only_reduced(tmp_path) -> None:
    # The live checkpoint again, with sizing that wants far more than the cap. Netting
    # the expired months in read current as -6 and SOLD 4 more (live -15).
    strat = _strategy(("VX",), tmp_path)
    signals = strat.generate_signals(positions=INDEX_BOOK, equity_cents=HUGE)
    assert _orders(signals) == [("VXV26", "buy", 1)]
    vx = _last_row(tmp_path)["VX"]
    assert (vx["target_quantity"], vx["current_quantity"]) == (-10, -11)


def test_a_flip_lands_exactly_on_the_cap(tmp_path) -> None:
    SERIES_UP = {"VX": _trend(1_200, 1_508)}
    config = TSMOMConfig(
        enabled_roots=("VX",), max_contracts_per_family=10, state_dir=str(tmp_path)
    )
    strat = TSMOMStrategy(config=config, series_fetcher=SERIES_UP.get, clock=lambda: AS_OF)
    signals = strat.generate_signals(positions=_vxv_only(), equity_cents=HUGE)
    assert _orders(signals) == [("VXV26", "buy", 21)]  # -11 -> +10, never +11


def test_a_smaller_cap_binds_the_same_way(tmp_path) -> None:
    strat = _strategy(("VX",), tmp_path, cap=4)
    signals = strat.generate_signals(positions=[], equity_cents=HUGE)
    assert _orders(signals) == [("VXV26", "sell", 4)]


# ---------------------------------------------------------------------------
# Round-1 panel SHOULDs: a signed year is undatable; per-cycle logs fire per change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cid", ["VXZ+6", "VXZ-6", "VXZ 6", "VXZ٢٦"])
def test_a_signed_or_padded_year_is_undatable_not_2006(tmp_path, cid) -> None:
    # int() takes '+6', '-6' and ' 6'. VXZ+6 was dated 2006, so expired, so not
    # netted, and VX opened a full +10 beside the +10 it held (OpenAI, round 1).
    # It also takes non-ASCII digits: VXZ with Arabic-Indic 26 read as December 2026.
    up = {"VX": _trend(1_200, 1_508)}
    config = TSMOMConfig(
        enabled_roots=("VX",), max_contracts_per_family=10, state_dir=str(tmp_path)
    )
    strat = TSMOMStrategy(config=config, series_fetcher=up.get, clock=lambda: AS_OF)
    signals = strat.generate_signals(positions=[_pos(cid, Side.BUY, 10, 1_500)], equity_cents=HUGE)
    assert signals == []
    assert _last_row(tmp_path)["VX"]["undatable_contracts"] == {cid: 10}


def test_an_expired_leg_is_warned_once_per_change_not_every_cycle(tmp_path, caplog) -> None:
    strat = _strategy(("VX",), tmp_path)
    smaller = [
        _pos("VXU26", Side.SELL, 2, 1720) if p.contract_id == "VXU26" else p for p in INDEX_BOOK
    ]
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.futures.tsmom_strategy"):
        for book in (INDEX_BOOK, INDEX_BOOK, INDEX_BOOK, smaller):
            strat.generate_signals(positions=book, equity_cents=INDEX_EQUITY)
    held = [m.split()[2:4] for r in caplog.records if "past its last" in (m := r.getMessage())]
    assert held == [["VXN26", "+5"], ["VXQ26", "+3"], ["VXU26", "-3"], ["VXU26", "-2"]]


def test_the_cap_is_logged_once_per_change_not_every_cycle(tmp_path, caplog) -> None:
    strat = _strategy(("VX",), tmp_path)
    with caplog.at_level(logging.INFO, logger="sibyl.trading.futures.tsmom_strategy"):
        # Capped, capped again, within the cap (-6), capped again, capped from further.
        for equity in (HUGE, HUGE, INDEX_EQUITY, HUGE, 2 * HUGE):
            strat.generate_signals(positions=[], equity_cents=equity)
    capped = [m.split()[3:6] for r in caplog.records if "capped to" in (m := r.getMessage())]
    assert len(capped) == 3
    assert capped[0] == capped[1] != capped[2]
    assert all(c[1:] == ["capped", "to"] for c in capped)
    assert int(capped[2][0]) < int(capped[0][0]) < -10


def test_one_roots_cap_log_is_not_reset_by_anothers(tmp_path, caplog) -> None:
    # NG is capped (+15 wanted, +10 allowed) and 6E is not: two cycles, one NG line.
    strat = _strategy(("NG", "6E"), tmp_path)
    with caplog.at_level(logging.INFO, logger="sibyl.trading.futures.tsmom_strategy"):
        for _ in range(2):
            strat.generate_signals(positions=COMMODITY_BOOK, equity_cents=COMMODITY_EQUITY)
    capped = [m for r in caplog.records if "capped to" in (m := r.getMessage())]
    assert len(capped) == 1 and capped[0].startswith("TSMOM: NG target +15 capped to +10")
