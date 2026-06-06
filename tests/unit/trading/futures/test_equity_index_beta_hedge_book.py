"""EquityIndexBetaHedge ← canonical book entry point (Phase 3 / WS-D, D1)."""

from __future__ import annotations

from sibyl.ipc.book_state import BookPosition, BookState
from sibyl.markets.base import Side
from sibyl.trading.futures.equity_index_beta_hedge import (
    EquityIndexBetaHedge,
    EquityIndexBetaHedgeConfig,
    equity_positions_from_book,
    hedge_signal_from_book,
)


def _strategy(beta_fetcher=None) -> EquityIndexBetaHedge:
    return EquityIndexBetaHedge(
        config=EquityIndexBetaHedgeConfig(hedge_root="MES", max_hedge_contracts=20),
        beta_fetcher=beta_fetcher,
    )


def _book(*positions: BookPosition) -> BookState:
    return BookState(
        sequence=1,
        writer_id="test",
        written_at="2026-06-05T00:00:00.000000Z",
        positions=positions,
    )


class TestEquityPositionsFromBook:
    def test_takes_only_equity_legs(self) -> None:
        book = _book(
            BookPosition("equity:AAPL", 200, 18_000, kind="equity", underlying="AAPL"),
            BookPosition("option:AAPL-C", 1, 500, kind="option", underlying="AAPL"),
            BookPosition("future:MESM26", -1, 528_000, kind="future", underlying="MES"),
        )
        out = equity_positions_from_book(book)
        assert [p.contract_id for p in out] == ["AAPL"]
        assert out[0].quantity == 200 and out[0].side == Side.BUY
        assert out[0].avg_entry_cents == 18_000 and out[0].multiplier == 1

    def test_ticker_falls_back_to_instrument_id_tail(self) -> None:
        book = _book(BookPosition("equity:SPY", 10, 45_000, kind="equity"))  # no underlying
        assert equity_positions_from_book(book)[0].contract_id == "SPY"

    def test_short_equity_maps_to_sell_side(self) -> None:
        book = _book(BookPosition("equity:AAPL", -50, 18_000, kind="equity", underlying="AAPL"))
        p = equity_positions_from_book(book)[0]
        assert p.side == Side.SELL and p.quantity == 50

    def test_empty_book_yields_no_positions(self) -> None:
        assert equity_positions_from_book(_book()) == []


class TestHedgeSignalFromBook:
    def test_long_book_emits_short_hedge(self) -> None:
        # Mirrors test_long_book_beta_1_emits_short_signal, sourced from a book:
        # 200 AAPL @ $180 × beta 1.0 = $36k → -1 MES contract.
        book = _book(BookPosition("equity:AAPL", 200, 18_000, kind="equity", underlying="AAPL"))
        sig = hedge_signal_from_book(_strategy(), book, latest_index_price_cents=528_000)
        assert sig is not None
        assert sig.side == Side.SELL
        assert sig.quantity == 1

    def test_no_equity_in_book_returns_none(self) -> None:
        book = _book(BookPosition("option:AAPL-C", 1, 500, kind="option", underlying="AAPL"))
        assert hedge_signal_from_book(_strategy(), book, latest_index_price_cents=528_000) is None

    def test_missing_index_price_returns_none(self) -> None:
        book = _book(BookPosition("equity:AAPL", 200, 18_000, kind="equity", underlying="AAPL"))
        assert hedge_signal_from_book(_strategy(), book, latest_index_price_cents=None) is None
