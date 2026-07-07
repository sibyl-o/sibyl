"""Tests for OptionsFetcher — Deribit book-summary → OptionSummary.

Focus: the book-summary endpoint (get_book_summary_by_currency) returns
``mark_iv`` but NO ``greeks`` object, so delta/gamma/vega/theta used to be None
for EVERY row — which the per-strike chain drops, starving the whole SVI/eSSVI
surface-feature family. The fetcher now computes greeks locally from the row's
own mark_iv (Deribit percent → fraction) via the canonical BS pricer.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher

pytestmark = pytest.mark.anyio


def _fetcher_with_rows(rows: list[dict]) -> OptionsFetcher:
    """Build an OptionsFetcher whose HTTP transport + rate limiter are stubbed
    to return ``rows`` as the Deribit ``result`` payload."""
    fetcher = OptionsFetcher()

    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value={"result": rows})

    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    fetcher._client = client

    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    limiter.handle_response = AsyncMock(return_value=False)  # no retry
    fetcher._limiter = limiter

    return fetcher


def _book_row(
    *,
    instrument: str = "BTC-28FEB27-100000-C",
    mark_iv: float | None = 65.0,
    mark_price: float = 0.05,
    underlying_price: float = 95000.0,
    with_greeks: bool = False,
) -> dict:
    """A Deribit book-summary row. By default it carries mark_iv but NO greeks —
    the exact shape that used to yield delta=None."""
    row: dict = {
        "instrument_name": instrument,
        "open_interest": 100,
        "volume": 10,
        "mark_price": mark_price,
        "underlying_price": underlying_price,
    }
    if mark_iv is not None:
        row["mark_iv"] = mark_iv
    if with_greeks:
        row["greeks"] = {"delta": 0.4, "gamma": 1e-5, "vega": 0.15, "theta": -0.02}
    return row


class TestGreeksFromMarkIV:
    async def test_call_delta_computed_from_mark_iv(self):
        """A call row with mark_iv but no greeks → non-None delta in (0, 1)."""
        fetcher = _fetcher_with_rows([_book_row(instrument="BTC-28FEB27-100000-C")])

        summaries = await fetcher.fetch_options_summary("BTC")

        assert len(summaries) == 1
        s = summaries[0]
        assert s.delta is not None
        assert 0.0 < s.delta < 1.0  # call delta sign sanity
        assert s.gamma is not None
        assert s.vega is not None
        assert s.mark_iv == pytest.approx(65.0)  # raw percent threaded through

    async def test_put_delta_computed_from_mark_iv(self):
        """A put row with mark_iv but no greeks → non-None delta in (-1, 0)."""
        fetcher = _fetcher_with_rows([_book_row(instrument="BTC-28FEB27-90000-P", mark_iv=70.0)])

        summaries = await fetcher.fetch_options_summary("BTC")

        assert len(summaries) == 1
        s = summaries[0]
        assert s.option_type == "put"
        assert s.delta is not None
        assert -1.0 < s.delta < 0.0  # put delta sign sanity
        assert s.mark_iv == pytest.approx(70.0)

    async def test_real_greeks_take_precedence_over_mark_iv(self):
        """If Deribit ever DOES return a greeks object, it wins — we don't
        recompute over the exchange's own delta."""
        fetcher = _fetcher_with_rows(
            [_book_row(instrument="BTC-28FEB27-100000-C", with_greeks=True)]
        )

        summaries = await fetcher.fetch_options_summary("BTC")

        assert summaries[0].delta == pytest.approx(0.4)

    async def test_no_mark_iv_and_no_greeks_leaves_delta_none(self):
        """Neither greeks nor mark_iv → delta stays None (graceful degradation)."""
        fetcher = _fetcher_with_rows([_book_row(instrument="BTC-28FEB27-100000-C", mark_iv=None)])

        summaries = await fetcher.fetch_options_summary("BTC")

        assert len(summaries) == 1
        assert summaries[0].delta is None
        assert summaries[0].mark_iv is None

    async def test_zero_underlying_price_leaves_delta_none(self):
        """A row with mark_iv but underlying_price=0 can't be priced → delta None."""
        fetcher = _fetcher_with_rows(
            [_book_row(instrument="BTC-28FEB27-100000-C", underlying_price=0.0)]
        )

        summaries = await fetcher.fetch_options_summary("BTC")

        assert summaries[0].delta is None
