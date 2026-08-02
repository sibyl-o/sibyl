from sibyl.execution.trade_executor import (
    ALPACA_COSTS,
    ALPACA_OPTIONS_COSTS,
    IBKR_FUTURES_COSTS,
    KALSHI_COSTS,
    KRAKEN_COSTS,
    cost_model_for_exchange,
)


def test_kalshi_variable_fee_is_max_at_midpoint():
    # ceil(0.07 * C * P * (1-P)) on the ORDER aggregate (ADR-027: rounded UP).
    # ceil(7 * 100 * 50 * 50 / 10_000) = ceil(175) = 175c  (was 2c/contract = 200c)
    assert KALSHI_COSTS.fee_cents(50, 100) == 175
    # ceil(7 * 100 * 10 * 90 / 10_000) = ceil(63) = 63c  (was 1c/contract = 100c)
    assert KALSHI_COSTS.fee_cents(10, 100) == 63


def test_kalshi_fee_is_never_negative_on_an_out_of_range_price():
    """The unknown-exchange default is KALSHI_COSTS, so a non-prediction-market
    price (equities in cents) reaches this model. The old
    ``round(0.07*p*(1-p)*100)`` went hugely NEGATIVE above 100c — a fee CREDIT
    that inflated P&L. Degenerate prices must floor at 0, never pay the book.
    """
    for price in (0, 100, 15_000, 5_000_000):
        assert KALSHI_COSTS.fee_cents(price, 10) >= 0


def test_alpaca_equities_is_free_options_is_65c():
    assert ALPACA_COSTS.fee_cents(15000, 10) == 0
    assert ALPACA_OPTIONS_COSTS.fee_cents(200, 3) == 195  # 65 * 3


def test_kraken_is_pct_of_notional():
    # ceil(5_000_000 * 0.0026) = 13_000 cents/contract * 2
    assert KRAKEN_COSTS.fee_cents(5_000_000, 2) == 26_000


def test_ibkr_futures_is_flat_per_contract():
    assert IBKR_FUTURES_COSTS.fee_cents(100, 5) == IBKR_FUTURES_COSTS.exchange_fee_cents * 5


def test_resolver_maps_exchange_and_product():
    assert cost_model_for_exchange("kalshi") is KALSHI_COSTS
    assert cost_model_for_exchange("kraken") is KRAKEN_COSTS
    assert cost_model_for_exchange("ibkr", product="futures") is IBKR_FUTURES_COSTS
    assert cost_model_for_exchange("alpaca") is ALPACA_COSTS
    assert cost_model_for_exchange("alpaca", product="options") is ALPACA_OPTIONS_COSTS
    assert cost_model_for_exchange("totally-unknown") is KALSHI_COSTS  # safe default
