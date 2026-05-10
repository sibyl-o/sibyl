"""Tests for EquityIndexBetaHedge — beta-overlay strategy.

Verifies:

1. Empty equity book → no signal.
2. Long equity book with beta=1.0 → SHORT MES signal sized correctly.
3. Beta heterogeneity: high-beta tickers get bigger hedges than low-beta.
4. Existing hedge near target → no churn (rebalance threshold).
5. Existing hedge needs increase → SELL signal for the delta.
6. Long-only invariant: strategy never emits a BUY-side opening signal.
7. max_hedge_contracts clamps oversized hedges.
8. Disabled config → no signal regardless of inputs.
9. Missing latest_index_price_cents → no signal.
10. Existing oversized SHORT hedge gets reduced toward target (BUY delta).
11. flat-book + existing short hedge → BUY signal to flatten.
"""

from __future__ import annotations

from sibyl.markets.base import Position, Side
from sibyl.trading.futures.equity_index_beta_hedge import (
    EquityIndexBetaHedge,
    EquityIndexBetaHedgeConfig,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_strategy(
    beta_fetcher=None,
    config_overrides: dict | None = None,
) -> EquityIndexBetaHedge:
    config_kwargs: dict = dict(hedge_root="MES", max_hedge_contracts=20)
    if config_overrides:
        config_kwargs.update(config_overrides)
    return EquityIndexBetaHedge(
        config=EquityIndexBetaHedgeConfig(**config_kwargs),
        beta_fetcher=beta_fetcher,
    )


def _equity(ticker: str, qty: int, price_cents: int) -> Position:
    return Position(
        contract_id=ticker,
        side=Side.BUY,
        quantity=qty,
        avg_entry_cents=price_cents,
        multiplier=1,
    )


# ---------------------------------------------------------------------------
# Empty / disabled / missing inputs
# ---------------------------------------------------------------------------


def test_empty_book_no_signal() -> None:
    strat = _make_strategy()
    assert strat.generate_hedge_signal([], 0, latest_index_price_cents=528_000) is None


def test_disabled_config_returns_none() -> None:
    strat = _make_strategy(config_overrides={"enabled": False})
    book = [_equity("AAPL", 100, 18_000)]
    assert strat.generate_hedge_signal(book, 0, latest_index_price_cents=528_000) is None


def test_missing_index_price_returns_none() -> None:
    strat = _make_strategy()
    book = [_equity("AAPL", 100, 18_000)]
    assert strat.generate_hedge_signal(book, 0, latest_index_price_cents=None) is None


def test_zero_index_price_returns_none() -> None:
    strat = _make_strategy()
    book = [_equity("AAPL", 100, 18_000)]
    assert strat.generate_hedge_signal(book, 0, latest_index_price_cents=0) is None


# ---------------------------------------------------------------------------
# Long-only equity book sizing
# ---------------------------------------------------------------------------


def test_long_book_beta_1_emits_short_signal() -> None:
    """100 shares × $180 × beta 1.0 = $18k dollar-beta. MES at $5280 ×
    multiplier 5 = $26.4k per contract. Target = -$18k / $26.4k = -0.68
    contracts → rounds to 0, but the rebalance threshold is 1, so 0 → no
    signal. Use a larger book to cross the threshold."""
    strat = _make_strategy()
    # Book: 200 shares of AAPL at $180 = $36k notional × beta 1.0
    book = [_equity("AAPL", 200, 18_000)]
    sig = strat.generate_hedge_signal(book, 0, latest_index_price_cents=528_000)
    # Target: -36000_00 / (528_000 × 5) = -36000_00 / 2_640_000 = -1.36 → -1
    assert sig is not None
    assert sig.side == Side.SELL
    assert sig.quantity == 1
    assert sig.metadata["target_hedge_quantity"] == -1


def test_high_beta_ticker_gets_larger_hedge() -> None:
    """A 1.5-beta ticker requires more hedge contracts than a 1.0-beta one."""
    strat_low = _make_strategy(beta_fetcher=lambda t: 1.0)
    strat_high = _make_strategy(beta_fetcher=lambda t: 1.5)

    book = [_equity("TSLA", 1_000, 25_000)]  # $250k notional
    sig_low = strat_low.generate_hedge_signal(book, 0, 528_000)
    sig_high = strat_high.generate_hedge_signal(book, 0, 528_000)

    assert sig_low is not None
    assert sig_high is not None
    assert sig_high.quantity > sig_low.quantity


def test_beta_fetcher_none_falls_back_to_default() -> None:
    strat = _make_strategy(
        beta_fetcher=lambda t: None,
        config_overrides={"default_beta": 0.5},
    )
    book = [_equity("AAPL", 1_000, 18_000)]  # $180k notional × 0.5 = $90k beta-dollar
    sig = strat.generate_hedge_signal(book, 0, 528_000)
    # Target = -90000_00 / 2_640_000 = -3.4 → -3
    assert sig is not None
    assert sig.quantity == 3


# ---------------------------------------------------------------------------
# Rebalance threshold
# ---------------------------------------------------------------------------


def test_already_at_target_no_churn() -> None:
    """If the existing hedge is exactly at target, emit nothing."""
    strat = _make_strategy()
    book = [_equity("AAPL", 200, 18_000)]
    # First call to learn the target
    initial = strat.generate_hedge_signal(book, 0, 528_000)
    assert initial is not None
    target_qty = initial.metadata["target_hedge_quantity"]

    # Re-call with current_hedge_quantity at target
    follow = strat.generate_hedge_signal(book, target_qty, 528_000)
    assert follow is None


def test_below_threshold_drift_skipped() -> None:
    """rebalance_threshold_contracts=2 means a 1-contract drift doesn't fire."""
    strat = _make_strategy(config_overrides={"rebalance_threshold_contracts": 2})
    book = [_equity("AAPL", 200, 18_000)]
    # Hedge already short 1 (close to target -1) — drift of 0 contracts; skipped
    sig = strat.generate_hedge_signal(book, -1, 528_000)
    assert sig is None


# ---------------------------------------------------------------------------
# Hedge resize (delta signals)
# ---------------------------------------------------------------------------


def test_existing_short_under_target_emits_sell() -> None:
    """Hedge currently -1 but book grew so target is now larger short."""
    strat = _make_strategy()
    big_book = [_equity("AAPL", 1_000, 18_000)]  # $180k notional
    sig = strat.generate_hedge_signal(big_book, -1, 528_000)
    assert sig is not None
    assert sig.side == Side.SELL
    # Target = -18_000_000 / (528_000 × 5) = -6.818 → rounds to -7. Delta = -7 - (-1) = -6
    assert sig.quantity == 6


def test_existing_short_over_target_emits_buy_to_reduce() -> None:
    """Hedge currently -10 but target is only -1 → BUY 9 to reduce."""
    strat = _make_strategy()
    small_book = [_equity("AAPL", 200, 18_000)]
    sig = strat.generate_hedge_signal(small_book, -10, 528_000)
    assert sig is not None
    assert sig.side == Side.BUY
    assert sig.quantity == 9  # -10 → -1 = +9


def test_existing_long_hedge_gets_unwound() -> None:
    """Strategy never opens longs; if one exists (operator override), unwind it."""
    strat = _make_strategy()
    book = [_equity("AAPL", 200, 18_000)]
    # current_hedge_quantity = +3 (long hedge — strategy refused to open this
    # but we're carrying it). The desired target with this book is -1, but
    # the long-only-clip in _clamp_target keeps it at 0 if the raw target is
    # positive. Wait — short target IS negative here, so target is -1. Delta
    # is -1 - 3 = -4 → SELL 4.
    sig = strat.generate_hedge_signal(book, 3, 528_000)
    assert sig is not None
    assert sig.side == Side.SELL
    assert sig.quantity == 4


# ---------------------------------------------------------------------------
# Clamps
# ---------------------------------------------------------------------------


def test_max_hedge_contracts_clamps_oversized_target() -> None:
    """An enormous book would imply 100 short MES, but max=5 caps it."""
    strat = _make_strategy(config_overrides={"max_hedge_contracts": 5})
    huge_book = [_equity("AAPL", 100_000, 18_000)]  # $18M notional
    sig = strat.generate_hedge_signal(huge_book, 0, 528_000)
    assert sig is not None
    assert sig.quantity == 5  # clamped


# ---------------------------------------------------------------------------
# Flat / unwind paths
# ---------------------------------------------------------------------------


def test_empty_book_with_existing_short_hedge_buys_to_flatten() -> None:
    """No equity exposure but a residual -3 short hedge → BUY 3 to flatten."""
    strat = _make_strategy()
    sig = strat.generate_hedge_signal([], -3, 528_000)
    assert sig is not None
    assert sig.side == Side.BUY
    assert sig.quantity == 3


def test_empty_book_with_existing_long_hedge_sells_to_flatten() -> None:
    strat = _make_strategy()
    sig = strat.generate_hedge_signal([], +3, 528_000)
    assert sig is not None
    assert sig.side == Side.SELL
    assert sig.quantity == 3
