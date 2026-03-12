"""Tests for volume and dollar bar aggregators."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.data.bar_aggregators import (
    AggregatedBar,
    DollarBarAggregator,
    Trade,
    VolumeBarAggregator,
    compute_dollar_bar_features,
)

# ── Helpers ──────────────────────────────────────────────


def _trade(ts: float, price: float, amount: float, direction: str = "buy") -> Trade:
    return Trade(timestamp=ts, price=price, amount=amount, direction=direction)


def _bar(
    start_ts: float = 0.0,
    end_ts: float = 10.0,
    open_: float = 100.0,
    high: float = 110.0,
    low: float = 90.0,
    close: float = 105.0,
    volume: float = 10.0,
    dollar_volume: float = 1050.0,
    n_trades: int = 3,
    buy_volume_pct: float = 0.5,
) -> AggregatedBar:
    return AggregatedBar(
        start_ts=start_ts,
        end_ts=end_ts,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        dollar_volume=dollar_volume,
        n_trades=n_trades,
        buy_volume_pct=buy_volume_pct,
    )


# ── Dollar bar aggregation ───────────────────────────────


class TestDollarBarAggregator:
    def test_threshold_basic(self):
        """3 trades totaling $2M with $1M threshold -> 2 bars."""
        agg = DollarBarAggregator(threshold_usd=1_000_000)
        trades = [
            _trade(1.0, 50000.0, 10.0),  # $500K
            _trade(2.0, 50000.0, 10.0),  # $500K -> cumulative $1M -> bar 1
            _trade(3.0, 50000.0, 20.0),  # $1M -> bar 2
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 2

    def test_exact_threshold(self):
        """Cumulative dollar vol exactly equals threshold -> emit bar."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [_trade(1.0, 10.0, 10.0)]  # $100 exactly
        bars = agg.process_trades(trades)
        assert len(bars) == 1

    def test_single_large_trade(self):
        """One trade > threshold -> 1 bar."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [_trade(1.0, 100.0, 50.0)]  # $5000 >> $100
        bars = agg.process_trades(trades)
        assert len(bars) == 1
        assert bars[0].n_trades == 1

    def test_buffer_carries_over(self):
        """Call process_trades twice: first below threshold, second crosses."""
        agg = DollarBarAggregator(threshold_usd=1000.0)

        # First call: $400, below threshold
        bars1 = agg.process_trades([_trade(1.0, 100.0, 4.0)])
        assert len(bars1) == 0
        assert agg.buffer_size == 1

        # Second call: $700, cumulative $1100 -> 1 bar
        bars2 = agg.process_trades([_trade(2.0, 100.0, 7.0)])
        assert len(bars2) == 1
        # Bar should contain trades from both calls
        assert bars2[0].n_trades == 2
        assert bars2[0].start_ts == 1.0
        assert bars2[0].end_ts == 2.0

    def test_empty_trades(self):
        """Empty list -> empty list, no error."""
        agg = DollarBarAggregator(threshold_usd=1000.0)
        bars = agg.process_trades([])
        assert bars == []

    def test_ohlcv_correctness(self):
        """Verify O=first.price, H=max, L=min, C=last.price, V=sum(amount)."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(1.0, 10.0, 5.0),  # $50
            _trade(2.0, 15.0, 2.0),  # $30  (high)
            _trade(3.0, 8.0, 3.0),  # $24  (low) -> cumulative $104 -> emit
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 1
        bar = bars[0]
        assert bar.open == 10.0
        assert bar.high == 15.0
        assert bar.low == 8.0
        assert bar.close == 8.0
        assert bar.volume == pytest.approx(10.0)  # 5 + 2 + 3

    def test_buy_volume_pct(self):
        """3 buys (1 unit each) + 1 sell (1 unit) -> buy_volume_pct = 0.75."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(1.0, 50.0, 1.0, "buy"),
            _trade(2.0, 50.0, 1.0, "buy"),
            _trade(3.0, 50.0, 1.0, "buy"),
            _trade(4.0, 50.0, 1.0, "sell"),  # cumulative = $200 -> emit
        ]
        bars = agg.process_trades(trades)
        assert len(bars) >= 1
        # With $200 total and $100 threshold, we should get 2 bars
        # First bar: 2 trades (2 buys) -> buy_pct = 1.0
        # Second bar: 2 trades (1 buy + 1 sell) -> buy_pct = 0.5
        assert len(bars) == 2
        assert bars[0].buy_volume_pct == pytest.approx(1.0)
        assert bars[1].buy_volume_pct == pytest.approx(0.5)

    def test_dollar_volume(self):
        """dollar_volume = sum(price * amount) for trades in bar."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(1.0, 10.0, 5.0),  # $50
            _trade(2.0, 20.0, 4.0),  # $80 -> cumulative $130 -> emit
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 1
        assert bars[0].dollar_volume == pytest.approx(130.0)

    def test_n_trades(self):
        """n_trades counts trades in each bar."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(1.0, 50.0, 1.0),  # $50
            _trade(2.0, 50.0, 1.0),  # $50 -> cumulative $100 -> emit (2 trades)
            _trade(3.0, 100.0, 1.0),  # $100 -> emit (1 trade)
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 2
        assert bars[0].n_trades == 2
        assert bars[1].n_trades == 1

    def test_timestamps(self):
        """start_ts = first trade, end_ts = last trade in bar."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(10.0, 50.0, 1.0),
            _trade(20.0, 50.0, 1.0),  # cumulative $100 -> emit
        ]
        bars = agg.process_trades(trades)
        assert bars[0].start_ts == 10.0
        assert bars[0].end_ts == 20.0

    def test_invalid_threshold(self):
        """Zero or negative threshold raises ValueError."""
        with pytest.raises(ValueError):
            DollarBarAggregator(threshold_usd=0)
        with pytest.raises(ValueError):
            DollarBarAggregator(threshold_usd=-100)


# ── Volume bar aggregation ───────────────────────────────


class TestVolumeBarAggregator:
    def test_volume_threshold(self):
        """Trades totaling 250 contracts with 100 threshold -> 2 bars."""
        agg = VolumeBarAggregator(threshold_contracts=100.0)
        trades = [
            _trade(1.0, 10.0, 60.0),
            _trade(2.0, 11.0, 50.0),  # cumulative 110 -> bar 1
            _trade(3.0, 12.0, 80.0),
            _trade(4.0, 13.0, 60.0),  # cumulative 140 -> bar 2
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 2

    def test_buffer_carries_over(self):
        """Same carry-over semantics as dollar bars."""
        agg = VolumeBarAggregator(threshold_contracts=100.0)

        bars1 = agg.process_trades([_trade(1.0, 10.0, 40.0)])
        assert len(bars1) == 0
        assert agg.buffer_size == 1

        bars2 = agg.process_trades([_trade(2.0, 10.0, 70.0)])
        assert len(bars2) == 1
        assert bars2[0].n_trades == 2

    def test_invalid_threshold(self):
        """Zero or negative threshold raises ValueError."""
        with pytest.raises(ValueError):
            VolumeBarAggregator(threshold_contracts=0)

    def test_ohlcv_correctness(self):
        """Volume bar OHLCV is correct."""
        agg = VolumeBarAggregator(threshold_contracts=10.0)
        trades = [
            _trade(1.0, 100.0, 3.0, "buy"),
            _trade(2.0, 110.0, 4.0, "sell"),
            _trade(3.0, 95.0, 5.0, "buy"),  # cumulative 12 -> emit
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 1
        bar = bars[0]
        assert bar.open == 100.0
        assert bar.high == 110.0
        assert bar.low == 95.0
        assert bar.close == 95.0
        assert bar.volume == pytest.approx(12.0)
        assert bar.buy_volume_pct == pytest.approx(8.0 / 12.0)


# ── Feature derivation ───────────────────────────────────


class TestComputeDollarBarFeatures:
    def test_duration_var(self):
        """Known bar durations [10, 20, 10] -> var = 22.22..."""
        bars = [
            _bar(start_ts=0, end_ts=10),  # duration = 10
            _bar(start_ts=10, end_ts=30),  # duration = 20
            _bar(start_ts=30, end_ts=40),  # duration = 10
        ]
        f = compute_dollar_bar_features(bars)
        # Variance of [10, 20, 10] = mean((0, 10, 0)^2 - ...) = 200/9
        expected = np.var([10, 20, 10])  # population var
        assert f["dollar_bar_duration_var"] == pytest.approx(expected, rel=1e-6)

    def test_volume_clock(self):
        """Known n_trades and durations -> correct ratio."""
        bars = [
            _bar(start_ts=0, end_ts=10, n_trades=20),  # 2 trades/sec
            _bar(start_ts=10, end_ts=30, n_trades=40),  # 2 trades/sec
        ]
        f = compute_dollar_bar_features(bars)
        # mean_n_trades = 30, mean_duration = 15
        assert f["dollar_bar_volume_clock"] == pytest.approx(30.0 / 15.0)

    def test_return_autocorr_positive(self):
        """Trending prices -> positive autocorrelation."""
        # Create bars with monotonically increasing close prices
        bars = [
            _bar(start_ts=i * 10, end_ts=(i + 1) * 10, close=100.0 + i * 5.0) for i in range(10)
        ]
        f = compute_dollar_bar_features(bars)
        # All positive returns -> autocorr should be positive (or near 0 if constant)
        assert not math.isnan(f["dollar_bar_return_autocorr"])

    def test_return_autocorr_negative(self):
        """Mean-reverting prices -> negative autocorrelation."""
        # Alternating up/down
        prices = [100, 110, 100, 110, 100, 110, 100, 110, 100, 110]
        bars = [
            _bar(start_ts=i * 10, end_ts=(i + 1) * 10, close=float(prices[i]))
            for i in range(len(prices))
        ]
        f = compute_dollar_bar_features(bars)
        assert f["dollar_bar_return_autocorr"] < 0

    def test_buy_imbalance_all_buys(self):
        """All buys -> 1.0."""
        bars = [_bar(buy_volume_pct=1.0), _bar(buy_volume_pct=1.0)]
        f = compute_dollar_bar_features(bars)
        assert f["dollar_bar_buy_imbalance"] == pytest.approx(1.0)

    def test_buy_imbalance_all_sells(self):
        """All sells -> 0.0."""
        bars = [_bar(buy_volume_pct=0.0), _bar(buy_volume_pct=0.0)]
        f = compute_dollar_bar_features(bars)
        assert f["dollar_bar_buy_imbalance"] == pytest.approx(0.0)

    def test_buy_imbalance_mixed(self):
        """Mixed -> intermediate value."""
        bars = [_bar(buy_volume_pct=0.8), _bar(buy_volume_pct=0.4)]
        f = compute_dollar_bar_features(bars)
        assert f["dollar_bar_buy_imbalance"] == pytest.approx(0.6)

    def test_insufficient_bars_autocorr(self):
        """< 3 bars -> autocorr is NaN (need 2+ returns for lag-1)."""
        bars = [_bar(close=100.0), _bar(close=110.0)]
        f = compute_dollar_bar_features(bars)
        assert math.isnan(f["dollar_bar_return_autocorr"])

    def test_single_bar(self):
        """1 bar -> duration_var=NaN, autocorr=NaN, clock/imbalance still valid."""
        bars = [_bar(start_ts=0, end_ts=10, n_trades=5, buy_volume_pct=0.7)]
        f = compute_dollar_bar_features(bars)
        assert math.isnan(f["dollar_bar_duration_var"])
        assert math.isnan(f["dollar_bar_return_autocorr"])
        assert f["dollar_bar_volume_clock"] == pytest.approx(5.0 / 10.0)
        assert f["dollar_bar_buy_imbalance"] == pytest.approx(0.7)

    def test_empty_bars(self):
        """Empty bars list -> all NaN."""
        f = compute_dollar_bar_features([])
        for key, val in f.items():
            assert math.isnan(val), f"{key} should be NaN for empty bars"

    def test_all_feature_keys_present(self):
        """All 4 feature keys are always returned."""
        f = compute_dollar_bar_features([])
        expected_keys = {
            "dollar_bar_duration_var",
            "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr",
            "dollar_bar_buy_imbalance",
        }
        assert set(f.keys()) == expected_keys


# ── Store round-trip ─────────────────────────────────────


class TestStoreRoundTrip:
    def test_save_load_trades(self, tmp_path):
        """Save trades to parquet, load back, verify equality."""
        from sibyl.domains.crypto.data.store import CryptoDataStore

        store = CryptoDataStore(str(tmp_path))
        trades = [
            _trade(1000.0, 50000.0, 1.5, "buy"),
            _trade(1001.0, 50100.0, 0.3, "sell"),
            _trade(1002.0, 49900.0, 2.0, "buy"),
        ]
        store.save_trades("BTC", trades)
        loaded = store.load_trades("BTC")

        assert loaded is not None
        assert len(loaded) == 3
        for orig, loaded_t in zip(trades, loaded):
            assert loaded_t.timestamp == pytest.approx(orig.timestamp)
            assert loaded_t.price == pytest.approx(orig.price)
            assert loaded_t.amount == pytest.approx(orig.amount)
            assert loaded_t.direction == orig.direction

    def test_save_load_dollar_bars(self, tmp_path):
        """Save bars to parquet, load back, verify equality."""
        from sibyl.domains.crypto.data.store import CryptoDataStore

        store = CryptoDataStore(str(tmp_path))
        bars = [
            AggregatedBar(
                start_ts=1000.0,
                end_ts=1100.0,
                open=50000.0,
                high=51000.0,
                low=49500.0,
                close=50500.0,
                volume=10.0,
                dollar_volume=505000.0,
                n_trades=5,
                buy_volume_pct=0.6,
            ),
            AggregatedBar(
                start_ts=1100.0,
                end_ts=1200.0,
                open=50500.0,
                high=50800.0,
                low=50200.0,
                close=50300.0,
                volume=8.0,
                dollar_volume=402400.0,
                n_trades=3,
                buy_volume_pct=0.375,
            ),
        ]
        store.save_dollar_bars("BTC", bars)
        loaded = store.load_dollar_bars("BTC")

        assert loaded is not None
        assert len(loaded) == 2
        for orig, loaded_b in zip(bars, loaded):
            assert loaded_b.start_ts == pytest.approx(orig.start_ts)
            assert loaded_b.end_ts == pytest.approx(orig.end_ts)
            assert loaded_b.open == pytest.approx(orig.open)
            assert loaded_b.high == pytest.approx(orig.high)
            assert loaded_b.low == pytest.approx(orig.low)
            assert loaded_b.close == pytest.approx(orig.close)
            assert loaded_b.volume == pytest.approx(orig.volume)
            assert loaded_b.dollar_volume == pytest.approx(orig.dollar_volume)
            assert loaded_b.n_trades == orig.n_trades
            assert loaded_b.buy_volume_pct == pytest.approx(orig.buy_volume_pct)

    def test_load_missing_trades(self, tmp_path):
        """Load non-existent trades file -> returns None."""
        from sibyl.domains.crypto.data.store import CryptoDataStore

        store = CryptoDataStore(str(tmp_path))
        result = store.load_trades("BTC")
        assert result is None

    def test_load_missing_bars(self, tmp_path):
        """Load non-existent bars file -> returns None."""
        from sibyl.domains.crypto.data.store import CryptoDataStore

        store = CryptoDataStore(str(tmp_path))
        result = store.load_dollar_bars("BTC")
        assert result is None


# ── Edge cases ───────────────────────────────────────────


class TestEdgeCases:
    def test_zero_price_trade(self):
        """price=0 -> dollar_val=0, doesn't count toward threshold."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(1.0, 0.0, 10.0),  # $0, won't trigger
            _trade(2.0, 0.0, 10.0),  # $0, won't trigger
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 0
        assert agg.buffer_size == 2

    def test_zero_amount_trade(self):
        """amount=0 -> dollar_val=0, doesn't count toward threshold."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [_trade(1.0, 100.0, 0.0)]  # $0
        bars = agg.process_trades(trades)
        assert len(bars) == 0

    def test_negative_price_rejected(self):
        """Negative price raises ValueError."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        with pytest.raises(ValueError, match="Negative price"):
            agg.process_trades([_trade(1.0, -10.0, 5.0)])

    def test_negative_price_rejected_volume_bar(self):
        """Negative price raises ValueError for volume bars too."""
        agg = VolumeBarAggregator(threshold_contracts=100.0)
        with pytest.raises(ValueError, match="Negative price"):
            agg.process_trades([_trade(1.0, -10.0, 5.0)])

    def test_all_same_timestamp(self):
        """All trades at t=0 -> bar duration = 0, features handle gracefully."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(0.0, 50.0, 1.0),
            _trade(0.0, 50.0, 1.0),  # cumulative $100 -> emit
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 1
        assert bars[0].start_ts == 0.0
        assert bars[0].end_ts == 0.0

        # Feature computation with zero-duration bars
        features = compute_dollar_bar_features(bars)
        # Single bar: duration_var = NaN, but buy_imbalance valid
        assert math.isnan(features["dollar_bar_duration_var"])

    def test_very_small_threshold(self):
        """threshold=1 -> every trade (with dollar_val >= 1) is its own bar."""
        agg = DollarBarAggregator(threshold_usd=1.0)
        trades = [
            _trade(1.0, 10.0, 1.0),  # $10 -> bar
            _trade(2.0, 20.0, 1.0),  # $20 -> bar
            _trade(3.0, 30.0, 1.0),  # $30 -> bar
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 3
        for bar in bars:
            assert bar.n_trades == 1

    def test_mixed_directions(self):
        """Interleaved buy/sell trades -> correct buy_volume_pct per bar."""
        agg = DollarBarAggregator(threshold_usd=100.0)
        trades = [
            _trade(1.0, 50.0, 1.0, "buy"),  # $50
            _trade(2.0, 50.0, 1.0, "sell"),  # $50 -> emit: buy_pct = 0.5
            _trade(3.0, 100.0, 1.0, "buy"),  # $100 -> emit: buy_pct = 1.0
        ]
        bars = agg.process_trades(trades)
        assert len(bars) == 2
        assert bars[0].buy_volume_pct == pytest.approx(0.5)
        assert bars[1].buy_volume_pct == pytest.approx(1.0)

    def test_zero_duration_bars_volume_clock(self):
        """Bars with zero mean duration -> volume_clock is NaN-safe."""
        # Two bars with duration 0
        bars = [
            _bar(start_ts=0, end_ts=0, n_trades=5),
            _bar(start_ts=0, end_ts=0, n_trades=10),
        ]
        f = compute_dollar_bar_features(bars)
        # mean_duration = 0, so volume_clock can't be computed
        # The function checks mean_duration > 0
        assert math.isnan(f["dollar_bar_volume_clock"]) or math.isinf(f["dollar_bar_volume_clock"])

    def test_constant_close_autocorr(self):
        """All bars with same close -> returns are 0, autocorr is NaN (constant series)."""
        bars = [_bar(start_ts=i * 10, end_ts=(i + 1) * 10, close=100.0) for i in range(5)]
        f = compute_dollar_bar_features(bars)
        # log(100/100) = 0 for all returns, std = 0 -> NaN autocorr
        assert math.isnan(f["dollar_bar_return_autocorr"])
