"""Tests for the pure CSP decision core — selection, gates, first-class rejections."""

from __future__ import annotations

from datetime import date

from sibyl.execution.csp_executor.conviction import Conviction
from sibyl.execution.csp_executor.core import (
    BookState,
    ChainData,
    CSPParams,
    OptionQuote,
    RiskLimits,
    decide,
)

TODAY = date(2026, 6, 29)
EXPIRY = date(2026, 8, 3)  # 35 DTE


def _put(delta: float, bid_cents: int, strike_cents: int = 9200) -> OptionQuote:
    return OptionQuote(
        occ_symbol=f"AAPL260803P{strike_cents:08d}",
        expiry=EXPIRY,
        strike_cents=strike_cents,
        bid_cents=bid_cents,
        iv=0.30,
        delta=delta,
    )


def _chain(ticker: str = "AAPL", *puts: OptionQuote) -> ChainData:
    return ChainData(underlying=ticker, spot_cents=10000, puts=tuple(puts))


def _conv(ticker: str = "AAPL", composite: float = 0.80) -> Conviction:
    return Conviction(ticker=ticker, verdict="HOLD", composite=composite)


def test_happy_path_sells_one_put_with_real_greeks():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120), _put(-0.50, 300))}
    d = decide([_conv()], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert len(d.orders) == 1
    o = d.orders[0]
    assert o.ticker == "AAPL"
    assert o.quantity == 1
    assert o.est_premium_cents == 120 * 100
    # Real greeks attached, correct short-put signs
    assert o.greeks.delta > 0 and o.greeks.vega < 0
    # Book greeks aggregate to net long delta / short vega
    assert d.book_greeks.delta > 0 and d.book_greeks.vega < 0


def test_selects_closest_to_delta_target():
    # target abs delta 0.25 → the -0.22 put beats -0.38
    chains = {"AAPL": _chain("AAPL", _put(-0.22, 120, 9000), _put(-0.38, 200, 8500))}
    d = decide([_conv()], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders[0].strike_cents == 9000


def test_rejects_already_active():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    book = BookState(active_tickers=frozenset({"AAPL"}), active_sectors=("Tech",))
    d = decide([_conv()], chains, book, RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders == []
    assert any("already" in r.reason for r in d.rejections)


def test_rejects_below_conviction():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide([_conv(composite=0.40)], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders == []
    assert any("composite" in r.reason for r in d.rejections)


def test_rejects_low_iv_rank_when_supplied():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide(
        [_conv()],
        chains,
        BookState(),
        RiskLimits(),
        CSPParams(),
        today=TODAY,
        iv_rank={"AAPL": 30.0},
    )
    assert d.orders == []
    assert any("iv_rank" in r.reason for r in d.rejections)


def test_missing_iv_rank_does_not_reject():
    # IV-rank absent ⇒ gate skipped (NOT treated as 0 → reject-all).
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide([_conv()], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY, iv_rank={})
    assert len(d.orders) == 1


def test_rejects_no_chain():
    d = decide([_conv()], {}, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders == []
    assert any("chain" in r.reason for r in d.rejections)


def test_rejects_no_put_in_band():
    # only a -0.05 (too far OTM) and a -0.60 (too deep) put
    chains = {"AAPL": _chain("AAPL", _put(-0.05, 120), _put(-0.60, 400))}
    d = decide([_conv()], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders == []
    assert any("delta band" in r.reason for r in d.rejections)


def test_rejects_premium_too_low():
    # delta ok but bid below min_premium_cents (75) yet above min_bid (30)
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 50))}
    d = decide([_conv()], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders == []
    assert any("premium" in r.reason for r in d.rejections)


def test_respects_max_positions_budget():
    chains = {
        "AAPL": _chain("AAPL", _put(-0.25, 120)),
        "MSFT": _chain("MSFT", _put(-0.25, 120)),
    }
    convs = [_conv("AAPL", 0.9), _conv("MSFT", 0.8)]
    # book already holds 4 of 5 slots ⇒ only 1 new allowed
    book = BookState(
        active_tickers=frozenset({"A", "B", "C", "D"}), active_sectors=("x", "x", "y", "y")
    )
    d = decide(convs, chains, book, RiskLimits(max_positions=5), CSPParams(), today=TODAY)
    assert len(d.orders) == 1
    assert d.orders[0].ticker == "AAPL"  # highest composite wins the last slot
    assert any("max_positions" in r.reason for r in d.rejections)


def test_sector_cap_blocks_third_same_sector():
    chains = {t: _chain(t, _put(-0.25, 120)) for t in ("AAPL", "MSFT", "NVDA")}
    convs = [_conv("AAPL", 0.9), _conv("MSFT", 0.85), _conv("NVDA", 0.8)]
    sectors = {"AAPL": "Tech", "MSFT": "Tech", "NVDA": "Tech"}
    d = decide(
        convs,
        chains,
        BookState(),
        RiskLimits(max_positions=5, max_csp_per_sector=2),
        CSPParams(),
        today=TODAY,
        sector_of=sectors,
    )
    assert len(d.orders) == 2  # third Tech name capped
    assert any("sector cap" in r.reason for r in d.rejections)


def test_rejects_wide_spread_illiquid():
    wide = OptionQuote(
        occ_symbol="AAPL260803P00092000",
        expiry=EXPIRY,
        strike_cents=9200,
        bid_cents=120,
        iv=0.30,
        delta=-0.25,
        ask_cents=400,  # 120/400 → ~108% spread
    )
    chains = {"AAPL": ChainData(underlying="AAPL", spot_cents=10000, puts=(wide,))}
    d = decide([_conv()], chains, BookState(), RiskLimits(), CSPParams(), today=TODAY)
    assert d.orders == []
    assert any("spread" in r.reason for r in d.rejections)


def test_tight_spread_passes_and_tags_iv_rank_and_dte():
    tight = OptionQuote(
        occ_symbol="AAPL260803P00092000",
        expiry=EXPIRY,
        strike_cents=9200,
        bid_cents=120,
        iv=0.30,
        delta=-0.25,
        ask_cents=130,
    )
    chains = {"AAPL": ChainData(underlying="AAPL", spot_cents=10000, puts=(tight,))}
    d = decide(
        [_conv()],
        chains,
        BookState(),
        RiskLimits(),
        CSPParams(),
        today=TODAY,
        iv_rank={"AAPL": 60.0},
    )
    assert len(d.orders) == 1
    # regime tags flow onto the intent → through the ledger → to the scorer
    assert d.orders[0].dte == 35
    assert d.orders[0].iv_rank == 60.0


# ── event-calendar hard gate (Tier-1 data coupling) ──────────────────────
# An FOMC/CPI/earnings print inside the put's tenor demands a richer IV-rank.
FOMC = date(2026, 7, 15)  # inside TODAY(6/29)..EXPIRY(8/3)


def test_event_in_tenor_blocks_when_iv_rank_not_rich():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide(
        [_conv()],
        chains,
        BookState(),
        RiskLimits(),
        CSPParams(),
        today=TODAY,
        iv_rank={"AAPL": 55.0},  # clears base 50 but below event floor 70
        market_event_dates=frozenset({FOMC}),
    )
    assert d.orders == []
    assert any("event" in r.reason for r in d.rejections)


def test_event_in_tenor_allows_when_iv_rank_rich():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide(
        [_conv()],
        chains,
        BookState(),
        RiskLimits(),
        CSPParams(),
        today=TODAY,
        iv_rank={"AAPL": 75.0},  # clears the 70 event floor → richer premium paid for
        market_event_dates=frozenset({FOMC}),
    )
    assert len(d.orders) == 1


def test_earnings_in_tenor_blocks():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide(
        [_conv()],
        chains,
        BookState(),
        RiskLimits(),
        CSPParams(),
        today=TODAY,
        iv_rank={"AAPL": 55.0},
        earnings_dates={"AAPL": (date(2026, 7, 20),)},
    )
    assert d.orders == []
    assert any("event" in r.reason for r in d.rejections)


def test_no_event_means_no_extra_gate():
    chains = {"AAPL": _chain("AAPL", _put(-0.25, 120))}
    d = decide(
        [_conv()],
        chains,
        BookState(),
        RiskLimits(),
        CSPParams(),
        today=TODAY,
        iv_rank={"AAPL": 55.0},  # event dates empty → base gate only → fills
    )
    assert len(d.orders) == 1
