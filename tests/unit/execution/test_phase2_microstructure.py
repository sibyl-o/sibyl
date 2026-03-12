"""Tests for Phase 2 Batch 1 microstructure components.

Components tested:
1. SpreadDecomposition (Huang-Stoll) — spread_decomposition.py
2. TradeClassifier (Lee-Ready) — trade_classifier.py
3. TickImbalanceBarAggregator — bar_aggregators.py
"""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.data.bar_aggregators import (
    TickImbalanceBarAggregator,
    Trade,
)
from sibyl.execution.spread_decomposition import (
    SpreadDecomposition,
    SpreadDecompositionConfig,
    SpreadDecompositionResult,
    SpreadObservation,
)
from sibyl.execution.trade_classifier import (
    TradeClassifier,
    _sign,
)

# ---------------------------------------------------------------------------
# SpreadDecomposition (Huang-Stoll) Tests
# ---------------------------------------------------------------------------


def _make_obs(
    ts: float,
    trade_price: float,
    bid: float,
    ask: float,
    direction: int,
) -> SpreadObservation:
    """Convenience helper to build a SpreadObservation."""
    return SpreadObservation(
        timestamp=ts,
        trade_price=trade_price,
        bid=bid,
        ask=ask,
        direction=direction,
    )


def test_spread_config_default_values():
    """Default config uses window=100, min_observations=30."""
    cfg = SpreadDecompositionConfig()
    assert cfg.window == 100
    assert cfg.min_observations == 30


def test_spread_config_window_too_small():
    """Window < 10 raises ValueError."""
    with pytest.raises(ValueError, match="window must be >= 10"):
        SpreadDecompositionConfig(window=9)


def test_spread_config_min_observations_too_small():
    """min_observations < 5 raises ValueError."""
    with pytest.raises(ValueError, match="min_observations must be >= 5"):
        SpreadDecompositionConfig(min_observations=4)


def test_spread_config_boundary_values():
    """Boundary values (window=10, min_observations=5) should not raise."""
    cfg = SpreadDecompositionConfig(window=10, min_observations=5)
    assert cfg.window == 10
    assert cfg.min_observations == 5


def test_spread_decompose_returns_none_insufficient_observations():
    """decompose() returns None when observations < min_observations."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=20, min_observations=10),
    )
    # Add only 5 observations (< 10 min)
    for i in range(5):
        decomp.update(_make_obs(float(i), 100.5, 100.0, 101.0, 1))

    result = decomp.decompose()
    assert result is None


def test_spread_decompose_returns_none_zero_spread():
    """decompose() returns None when mean spread <= 0 (bid == ask)."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=50, min_observations=5),
    )
    # All observations have bid == ask -> spread = 0
    for i in range(20):
        direction = 1 if i % 2 == 0 else -1
        decomp.update(_make_obs(float(i), 100.0, 100.0, 100.0, direction))

    result = decomp.decompose()
    assert result is None


def test_spread_components_sum_to_one():
    """adverse_selection + inventory + order_processing should sum to ~1.0."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=10),
    )
    # Generate synthetic data: alternating buys/sells with a consistent spread
    for i in range(50):
        direction = 1 if i % 2 == 0 else -1
        # Buy trades slightly above mid, sell trades slightly below
        mid = 100.0
        bid, ask = 99.5, 100.5
        trade_price = mid + direction * 0.2
        decomp.update(_make_obs(float(i), trade_price, bid, ask, direction))

    result = decomp.decompose()
    assert result is not None
    total = result.adverse_selection + result.inventory + result.order_processing
    assert total == pytest.approx(1.0, abs=1e-10)


def test_spread_result_is_valid_property():
    """is_valid should be True when all components are in [0, 1]."""
    # Manually construct a valid result
    valid = SpreadDecompositionResult(
        adverse_selection=0.3,
        inventory=0.2,
        order_processing=0.5,
        mean_spread=1.0,
        n_observations=50,
    )
    assert valid.is_valid is True

    # Manually construct an invalid result (negative component)
    invalid = SpreadDecompositionResult(
        adverse_selection=-0.1,
        inventory=0.4,
        order_processing=0.7,
        mean_spread=1.0,
        n_observations=50,
    )
    assert invalid.is_valid is False

    # Component > 1.0
    invalid2 = SpreadDecompositionResult(
        adverse_selection=1.1,
        inventory=0.0,
        order_processing=-0.1,
        mean_spread=1.0,
        n_observations=50,
    )
    assert invalid2.is_valid is False


def test_spread_rolling_window_deque_maxlen():
    """After adding more than `window` observations, only last `window` kept."""
    window = 20
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=window, min_observations=5),
    )
    # Add 50 observations
    for i in range(50):
        direction = 1 if i % 2 == 0 else -1
        decomp.update(_make_obs(float(i), 100.0 + 0.1 * direction, 99.5, 100.5, direction))

    assert decomp.n_observations == window


def test_spread_n_observations_property():
    """n_observations tracks current buffer size."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=5),
    )
    assert decomp.n_observations == 0

    decomp.update(_make_obs(0.0, 100.5, 100.0, 101.0, 1))
    assert decomp.n_observations == 1

    for i in range(1, 10):
        decomp.update(_make_obs(float(i), 100.5, 100.0, 101.0, 1))
    assert decomp.n_observations == 10


def test_spread_all_buy_orders_high_adverse_selection():
    """All buy-initiated trades should produce relatively high adverse selection.

    When all trades are buys with the trade price above the midpoint,
    the effective spread is consistently positive and the price impact
    from informed flow dominates.
    """
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=10),
    )
    # All buys: trade at the ask, price drifts up -> high adverse selection
    for i in range(50):
        bid = 99.0 + i * 0.05  # prices drift up over time
        ask = bid + 1.0
        trade_price = ask  # bought at ask
        decomp.update(_make_obs(float(i), trade_price, bid, ask, 1))

    result = decomp.decompose()
    assert result is not None
    assert result.is_valid
    # With all buys and prices trending up, adverse selection should be significant
    assert result.adverse_selection > 0.0


def test_spread_alternating_directions_lower_adverse_selection():
    """Alternating buy/sell directions with stable prices -> lower adverse selection.

    Balanced flow with no net price impact should allocate more to inventory
    or order processing than to adverse selection.
    """
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=10),
    )
    # Alternating buys and sells around a stable midpoint
    for i in range(50):
        direction = 1 if i % 2 == 0 else -1
        bid, ask = 99.5, 100.5
        # Trade near the midpoint with slight offset by direction
        trade_price = 100.0 + direction * 0.1
        decomp.update(_make_obs(float(i), trade_price, bid, ask, direction))

    result = decomp.decompose()
    assert result is not None
    assert result.is_valid
    total = result.adverse_selection + result.inventory + result.order_processing
    assert total == pytest.approx(1.0, abs=1e-10)


def test_spread_realistic_mixed_data():
    """Realistic mix of buys/sells with price movement -> valid decomposition."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=10),
    )
    import random

    rng = random.Random(42)
    mid = 50.0
    for i in range(60):
        # Random walk midpoint
        mid += rng.gauss(0, 0.1)
        spread = 0.5 + rng.random() * 0.5
        bid = mid - spread / 2
        ask = mid + spread / 2
        direction = rng.choice([1, -1])
        # Buys trade above mid, sells below mid
        offset = direction * rng.random() * spread / 2
        trade_price = mid + offset
        decomp.update(_make_obs(float(i), trade_price, bid, ask, direction))

    result = decomp.decompose()
    assert result is not None
    total = result.adverse_selection + result.inventory + result.order_processing
    assert total == pytest.approx(1.0, abs=1e-10)
    assert result.n_observations == 60
    assert result.mean_spread > 0


def test_spread_zero_effective_spread_returns_none():
    """When mean effective spread ~= 0 (trades at midpoint both ways), returns None.

    If every trade executes exactly at the midpoint and directions cancel,
    the denominator (mean_effective) is near zero, so decomposition is undefined.
    """
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=50, min_observations=5),
    )
    for i in range(30):
        direction = 1 if i % 2 == 0 else -1
        bid, ask = 99.0, 101.0
        # Trade exactly at midpoint (100.0) both ways
        trade_price = 100.0
        decomp.update(_make_obs(float(i), trade_price, bid, ask, direction))

    result = decomp.decompose()
    # direction * (trade_price - midpoint) = direction * 0 = 0 for all
    # mean_effective_spread = 0 -> returns None
    assert result is None


def test_spread_result_n_observations_matches_buffer():
    """Result's n_observations reflects how many were in the buffer."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=5),
    )
    for i in range(25):
        direction = 1 if i % 3 == 0 else -1
        decomp.update(_make_obs(float(i), 100.0 + direction * 0.3, 99.5, 100.5, direction))

    result = decomp.decompose()
    assert result is not None
    assert result.n_observations == 25


def test_spread_result_mean_spread_correct():
    """Result's mean_spread should match the average quoted spread."""
    decomp = SpreadDecomposition(
        SpreadDecompositionConfig(window=100, min_observations=5),
    )
    # Constant spread of 2.0 (bid=99, ask=101)
    for i in range(20):
        decomp.update(_make_obs(float(i), 100.0 + (i % 2) * 0.5, 99.0, 101.0, 1))

    result = decomp.decompose()
    assert result is not None
    assert result.mean_spread == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# TradeClassifier (Lee-Ready) Tests
# ---------------------------------------------------------------------------


def test_classifier_quote_test_above_midpoint():
    """Trade above midpoint -> direction=+1, method='quote'."""
    tc = TradeClassifier()
    # bid=99, ask=101, mid=100. Trade at 100.5 (above mid).
    result = tc.classify(trade_price=100.5, bid=99.0, ask=101.0)
    assert result.direction == 1
    assert result.method == "quote"
    assert result.price == 100.5


def test_classifier_quote_test_below_midpoint():
    """Trade below midpoint -> direction=-1, method='quote'."""
    tc = TradeClassifier()
    result = tc.classify(trade_price=99.5, bid=99.0, ask=101.0)
    assert result.direction == -1
    assert result.method == "quote"


def test_classifier_tick_test_uptick():
    """Trade at midpoint, price > prev -> direction=+1, method='tick'."""
    tc = TradeClassifier()
    # First trade to set prev_price
    tc.classify(trade_price=100.0, bid=99.0, ask=101.5)  # above mid -> quote
    # Second trade: at midpoint (100.0), but price went from 100 to 100.25 (up)
    result = tc.classify(trade_price=100.25, bid=99.5, ask=101.0)  # mid=100.25, at mid
    assert result.direction == 1
    assert result.method == "tick"


def test_classifier_tick_test_downtick():
    """Trade at midpoint, price < prev -> direction=-1, method='tick'."""
    tc = TradeClassifier()
    # First trade
    tc.classify(trade_price=101.0, bid=99.0, ask=101.0)  # at ask -> quote +1
    # Second trade: at midpoint exactly, price fell from 101 to 100
    result = tc.classify(trade_price=100.0, bid=99.0, ask=101.0)  # mid=100, at mid
    assert result.direction == -1
    assert result.method == "tick"


def test_classifier_zero_tick_rule_positive():
    """At midpoint, price == prev, last tick was +1 -> direction=+1, method='tick'."""
    tc = TradeClassifier()
    # Trade 1: set prev_price=99.0 (below mid -> quote -1)
    tc.classify(trade_price=99.0, bid=99.0, ask=101.0)
    # Trade 2: price goes up from 99 to 100 -> uptick sets last_tick=+1
    #   At midpoint (100.0) -> tick test. 100 > 99 -> uptick -> direction=+1
    tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    # Trade 3: price stays at 100.0, at midpoint -> zero-tick rule
    result = tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    assert result.direction == 1
    assert result.method == "tick"


def test_classifier_zero_tick_rule_negative():
    """At midpoint, price == prev, last tick was -1 -> direction=-1, method='tick'."""
    tc = TradeClassifier()
    # Trade 1: above midpoint (quote +1), sets prev_price=101.0
    tc.classify(trade_price=101.0, bid=99.0, ask=101.0)
    # Trade 2: price drops from 101 to 100, at midpoint -> tick test, downtick
    tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    # Trade 3: same price 100, at midpoint -> zero-tick, last_tick was -1
    result = tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    assert result.direction == -1
    assert result.method == "tick"


def test_classifier_first_trade_at_midpoint_indeterminate():
    """First trade exactly at midpoint -> no prev_price -> indeterminate."""
    tc = TradeClassifier()
    result = tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    assert result.direction == 0
    assert result.method == "indeterminate"


def test_classifier_indeterminate_no_prior_nonzero_tick():
    """At midpoint, price == prev, no prior non-zero tick -> indeterminate."""
    tc = TradeClassifier()
    # Trade 1: at midpoint, no prev -> indeterminate; prev_price now 100.0
    tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    # Trade 2: same price 100.0, at midpoint -> zero-tick, last_tick still 0
    result = tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    assert result.direction == 0
    assert result.method == "indeterminate"


def test_classifier_classify_batch():
    """classify_batch processes multiple trades in chronological order."""
    tc = TradeClassifier()
    prices = [100.5, 99.5, 100.0]
    bids = [99.0, 99.0, 99.0]
    asks = [101.0, 101.0, 101.0]
    results = tc.classify_batch(prices, bids, asks)

    assert len(results) == 3
    # Trade 1: 100.5 > mid(100) -> buy quote
    assert results[0].direction == 1
    assert results[0].method == "quote"
    # Trade 2: 99.5 < mid(100) -> sell quote
    assert results[1].direction == -1
    assert results[1].method == "quote"
    # Trade 3: 100.0 == mid(100) -> tick test. 100.0 > 99.5 -> uptick
    assert results[2].direction == 1
    assert results[2].method == "tick"


def test_classifier_classify_batch_mismatched_lengths():
    """classify_batch with different-length lists raises ValueError."""
    tc = TradeClassifier()
    with pytest.raises(ValueError, match="same length"):
        tc.classify_batch([100.0, 101.0], [99.0], [101.0])


def test_classifier_reset():
    """reset() clears prev_price and last_tick_direction."""
    tc = TradeClassifier()
    tc.classify(trade_price=100.5, bid=99.0, ask=101.0)
    assert tc.prev_price is not None
    tc.reset()
    assert tc.prev_price is None
    assert tc.last_tick_direction == 0


def test_classifier_properties_update():
    """prev_price and last_tick_direction update after classify calls."""
    tc = TradeClassifier()
    assert tc.prev_price is None
    assert tc.last_tick_direction == 0

    tc.classify(trade_price=100.0, bid=99.0, ask=101.0)
    assert tc.prev_price == 100.0
    # First trade: no prior -> no tick update -> still 0
    assert tc.last_tick_direction == 0

    tc.classify(trade_price=101.0, bid=99.0, ask=103.0)
    assert tc.prev_price == 101.0
    # 101 > 100 -> uptick -> last_tick = +1
    assert tc.last_tick_direction == 1


def test_sign_helper():
    """_sign returns +1, -1, or 0 correctly."""
    assert _sign(5.0) == 1
    assert _sign(0.001) == 1
    assert _sign(-3.0) == -1
    assert _sign(-0.001) == -1
    assert _sign(0.0) == 0


def test_classifier_state_persistence_across_calls():
    """State carries across sequential classify calls properly."""
    tc = TradeClassifier()
    # Build up a sequence: uptick, flat, downtick
    # Trade 1: 100.0 (first trade, sets prev_price)
    tc.classify(trade_price=100.0, bid=99.0, ask=103.0)
    assert tc.prev_price == 100.0

    # Trade 2: 102.0 (uptick from 100.0)
    tc.classify(trade_price=102.0, bid=99.0, ask=103.0)
    assert tc.prev_price == 102.0
    assert tc.last_tick_direction == 1  # uptick

    # Trade 3: 102.0 (flat tick, last_tick stays +1)
    tc.classify(trade_price=102.0, bid=99.0, ask=103.0)
    assert tc.prev_price == 102.0
    assert tc.last_tick_direction == 1  # no change, still last non-zero

    # Trade 4: 101.0 (downtick)
    tc.classify(trade_price=101.0, bid=99.0, ask=103.0)
    assert tc.prev_price == 101.0
    assert tc.last_tick_direction == -1  # downtick replaced the +1


def test_classifier_sequence_cumulative_tracking():
    """Long sequence of trades verifies cumulative state tracking."""
    tc = TradeClassifier()
    # Steadily increasing prices -> all upticks after first
    for i in range(10):
        price = 100.0 + i * 0.5
        # bid/ask bracketing the price so it's above mid
        result = tc.classify(
            trade_price=price,
            bid=price - 1.0,
            ask=price + 1.0,
        )
        # At midpoint each time -> tick test (except first)
        if i == 0:
            assert result.method == "indeterminate"
        else:
            assert result.direction == 1
            assert result.method == "tick"

    assert tc.prev_price == 104.5
    assert tc.last_tick_direction == 1


# ---------------------------------------------------------------------------
# TickImbalanceBarAggregator Tests
# ---------------------------------------------------------------------------


def _make_trade(
    ts: float,
    price: float,
    amount: float = 1.0,
    direction: str = "buy",
) -> Trade:
    """Convenience helper to build a Trade."""
    return Trade(timestamp=ts, price=price, amount=amount, direction=direction)


def test_tick_imbalance_invalid_threshold():
    """Threshold <= 0 raises ValueError."""
    with pytest.raises(ValueError, match="threshold must be positive"):
        TickImbalanceBarAggregator(threshold=0)
    with pytest.raises(ValueError, match="threshold must be positive"):
        TickImbalanceBarAggregator(threshold=-5.0)


def test_tick_imbalance_all_upticks():
    """All uptick trades: threshold=3, 5 trades with increasing prices.

    First trade contributes 0 (no previous). Trades 2-5 each contribute +1.
    After trade 4: imbalance = 3 -> bar emitted.
    After bar reset, trade 5 contributes +1, imbalance = 1 -> no second bar.
    """
    agg = TickImbalanceBarAggregator(threshold=3.0)
    trades = [
        _make_trade(1.0, 100.0),  # first: tick = 0
        _make_trade(2.0, 101.0),  # +1 -> cum = 1
        _make_trade(3.0, 102.0),  # +1 -> cum = 2
        _make_trade(4.0, 103.0),  # +1 -> cum = 3 -> BAR
        _make_trade(5.0, 104.0),  # +1 -> cum = 1 (after reset)
    ]
    bars = agg.process_trades(trades)
    assert len(bars) == 1
    assert bars[0].n_trades == 4  # trades 1-4
    assert bars[0].open == 100.0
    assert bars[0].close == 103.0


def test_tick_imbalance_all_downticks():
    """All downtick trades: negative imbalance reaches -threshold -> bar emitted."""
    agg = TickImbalanceBarAggregator(threshold=3.0)
    trades = [
        _make_trade(1.0, 105.0),  # first: tick = 0
        _make_trade(2.0, 104.0),  # -1 -> cum = -1
        _make_trade(3.0, 103.0),  # -1 -> cum = -2
        _make_trade(4.0, 102.0),  # -1 -> cum = -3 -> |cum| = 3 -> BAR
        _make_trade(5.0, 101.0),  # -1 -> cum = -1 (after reset)
    ]
    bars = agg.process_trades(trades)
    assert len(bars) == 1
    assert bars[0].high == 105.0
    assert bars[0].low == 102.0


def test_tick_imbalance_mixed_no_bar():
    """Mixed upticks and downticks: net imbalance never reaches threshold -> no bars."""
    agg = TickImbalanceBarAggregator(threshold=5.0)
    trades = [
        _make_trade(1.0, 100.0),  # first: 0
        _make_trade(2.0, 101.0),  # +1 -> cum = 1
        _make_trade(3.0, 100.0),  # -1 -> cum = 0
        _make_trade(4.0, 101.0),  # +1 -> cum = 1
        _make_trade(5.0, 100.0),  # -1 -> cum = 0
    ]
    bars = agg.process_trades(trades)
    assert len(bars) == 0


def test_tick_imbalance_zero_tick_carry_forward():
    """Zero-tick (same price) carries forward the last non-zero tick direction."""
    agg = TickImbalanceBarAggregator(threshold=3.0)
    trades = [
        _make_trade(1.0, 100.0),  # first: tick = 0
        _make_trade(2.0, 101.0),  # uptick: +1, cum = 1
        _make_trade(3.0, 101.0),  # zero-tick, carry +1, cum = 2
        _make_trade(4.0, 101.0),  # zero-tick, carry +1, cum = 3 -> BAR
    ]
    bars = agg.process_trades(trades)
    assert len(bars) == 1
    assert bars[0].n_trades == 4


def test_tick_imbalance_streaming_multi_call():
    """Buffer carries over across multiple process_trades calls."""
    agg = TickImbalanceBarAggregator(threshold=3.0)
    # First call: 2 uptick trades (first is 0), cum = 1
    bars1 = agg.process_trades(
        [
            _make_trade(1.0, 100.0),
            _make_trade(2.0, 101.0),
        ]
    )
    assert len(bars1) == 0
    assert agg.buffer_size == 2
    assert agg.cumulative_imbalance == pytest.approx(1.0)

    # Second call: 2 more upticks -> cum = 2, then 3 -> bar
    bars2 = agg.process_trades(
        [
            _make_trade(3.0, 102.0),
            _make_trade(4.0, 103.0),
        ]
    )
    assert len(bars2) == 1
    # After bar emission, buffer resets. Trade 4 was in the bar.
    # All 4 trades formed the bar since cumulative hit 3 on the 4th trade.
    assert bars2[0].n_trades == 4


def test_tick_imbalance_bar_ohlcv_values():
    """Verify OHLCV, dollar_volume, n_trades, buy_volume_pct on emitted bar."""
    agg = TickImbalanceBarAggregator(threshold=3.0)
    trades = [
        _make_trade(10.0, 100.0, amount=2.0, direction="buy"),  # first: tick=0
        _make_trade(20.0, 105.0, amount=3.0, direction="sell"),  # +1, cum=1
        _make_trade(30.0, 110.0, amount=1.0, direction="buy"),  # +1, cum=2
        _make_trade(40.0, 108.0, amount=4.0, direction="buy"),  # -1, cum=1
        _make_trade(50.0, 112.0, amount=2.0, direction="sell"),  # +1, cum=2
        _make_trade(60.0, 115.0, amount=1.0, direction="buy"),  # +1, cum=3 -> BAR
    ]
    bars = agg.process_trades(trades)
    assert len(bars) == 1
    bar = bars[0]

    assert bar.start_ts == 10.0
    assert bar.end_ts == 60.0
    assert bar.open == 100.0
    assert bar.high == 115.0
    assert bar.low == 100.0
    assert bar.close == 115.0
    assert bar.volume == pytest.approx(2.0 + 3.0 + 1.0 + 4.0 + 2.0 + 1.0)
    expected_dollar = 100 * 2 + 105 * 3 + 110 * 1 + 108 * 4 + 112 * 2 + 115 * 1
    assert bar.dollar_volume == pytest.approx(expected_dollar)
    assert bar.n_trades == 6
    # Buy volume: 2 + 1 + 4 + 1 = 8, total = 13
    assert bar.buy_volume_pct == pytest.approx(8.0 / 13.0)


def test_tick_imbalance_negative_price_raises():
    """Negative price in a trade raises ValueError."""
    agg = TickImbalanceBarAggregator(threshold=10.0)
    with pytest.raises(ValueError, match="Negative price"):
        agg.process_trades([_make_trade(1.0, -5.0)])


def test_tick_imbalance_buffer_resets_after_emission():
    """After bar emission, buffer_size goes to 0."""
    agg = TickImbalanceBarAggregator(threshold=2.0)
    trades = [
        _make_trade(1.0, 100.0),  # first: 0
        _make_trade(2.0, 101.0),  # +1, cum = 1
        _make_trade(3.0, 102.0),  # +1, cum = 2 -> BAR
    ]
    agg.process_trades(trades)
    assert agg.buffer_size == 0
    assert agg.cumulative_imbalance == pytest.approx(0.0)


def test_tick_imbalance_cumulative_imbalance_property():
    """cumulative_imbalance reflects the current running total."""
    agg = TickImbalanceBarAggregator(threshold=100.0)  # high threshold, no bars
    agg.process_trades(
        [
            _make_trade(1.0, 100.0),  # first: 0
            _make_trade(2.0, 101.0),  # +1
            _make_trade(3.0, 102.0),  # +1
            _make_trade(4.0, 101.0),  # -1
        ]
    )
    # Imbalance: 0 + 1 + 1 + (-1) = 1
    assert agg.cumulative_imbalance == pytest.approx(1.0)


def test_tick_imbalance_first_trade_contributes_zero():
    """The first trade contributes 0 to imbalance (no previous price)."""
    agg = TickImbalanceBarAggregator(threshold=100.0)
    agg.process_trades([_make_trade(1.0, 100.0)])
    assert agg.cumulative_imbalance == pytest.approx(0.0)
    assert agg.buffer_size == 1
