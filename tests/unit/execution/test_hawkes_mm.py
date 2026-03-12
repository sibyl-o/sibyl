"""Tests for the Hawkes process-driven market maker."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.execution.hawkes_mm import HawkesMarketMaker, HawkesMMConfig, HawkesQuote


class TestHawkesMMConfig:
    def test_config_defaults(self):
        cfg = HawkesMMConfig()
        assert cfg.base_spread_bps == 50.0
        assert cfg.intensity_scale == 0.5
        assert cfg.gamma == 0.1
        assert cfg.max_position == 10
        assert cfg.min_spread_bps == 10.0
        assert cfg.max_spread_bps == 200.0
        assert cfg.vol_window == 20


class TestHawkesMarketMaker:
    def test_quote_without_trades(self):
        """With no trade history the quote should be symmetric around mid."""
        mm = HawkesMarketMaker()
        q = mm.quote(mid_price=50.0, inventory=0, ts=1.0)

        assert isinstance(q, HawkesQuote)
        # Symmetric: bid and ask equidistant from mid
        mid = (q.bid + q.ask) / 2.0
        assert abs(mid - 50.0) < 1e-8
        # Spread should be within configured bounds
        assert q.spread_bps >= mm.config.min_spread_bps
        assert q.spread_bps <= mm.config.max_spread_bps
        # No inventory skew
        assert abs(q.inventory_skew) < 1e-10

    def test_quote_with_inventory_skew(self):
        """Positive inventory should push bid closer to mid (want to sell)."""
        cfg = HawkesMMConfig(gamma=0.5)
        mm = HawkesMarketMaker(config=cfg)

        # Feed prices with some variance so realised vol > 0 and
        # the gamma * inventory * vol^2 term is non-zero.
        prices = [50.0, 50.3, 49.8, 50.1, 49.9, 50.2, 49.7, 50.4]
        for i, p in enumerate(prices):
            mm.on_trade(price=p, ts=float(i))

        q_flat = mm.quote(mid_price=50.0, inventory=0, ts=10.0)
        q_long = mm.quote(mid_price=50.0, inventory=3, ts=10.0)

        # With positive inventory, reservation_adj > 0, so both bid and ask
        # shift DOWN relative to the flat-inventory quote.
        assert q_long.bid < q_flat.bid
        assert q_long.ask < q_flat.ask
        assert q_long.inventory_skew > 0.0

    def test_intensity_widens_spread(self):
        """A burst of trades should widen the quoted spread."""
        mm = HawkesMarketMaker()

        # Quote before any trades
        q_quiet = mm.quote(mid_price=50.0, inventory=0, ts=0.0)

        # Rapid-fire trades to spike intensity
        for i in range(50):
            mm.on_trade(price=50.0, ts=0.01 * i)

        q_busy = mm.quote(mid_price=50.0, inventory=0, ts=0.5)

        assert q_busy.spread_bps > q_quiet.spread_bps
        assert q_busy.hawkes_intensity > q_quiet.hawkes_intensity

    def test_spread_clamping(self):
        """Spread must stay within [min_spread_bps, max_spread_bps]."""
        cfg = HawkesMMConfig(
            base_spread_bps=5.0,   # very small base
            min_spread_bps=20.0,
            max_spread_bps=100.0,
            intensity_scale=10.0,  # aggressive scaling
        )
        mm = HawkesMarketMaker(config=cfg)

        # Without trades: base_spread * (1 + scale * ratio) may be < min
        q_low = mm.quote(mid_price=50.0, inventory=0, ts=0.0)
        assert q_low.spread_bps >= cfg.min_spread_bps

        # Spike intensity to push spread past max
        for i in range(200):
            mm.on_trade(price=50.0, ts=0.001 * i)

        q_high = mm.quote(mid_price=50.0, inventory=0, ts=0.2)
        assert q_high.spread_bps <= cfg.max_spread_bps

    def test_on_trade_updates_intensity(self):
        """Feeding trades should increase the reported intensity."""
        mm = HawkesMarketMaker()

        baseline = mm.quote(mid_price=50.0, inventory=0, ts=0.0).hawkes_intensity

        mm.on_trade(price=50.0, ts=0.0)
        mm.on_trade(price=50.1, ts=0.01)
        mm.on_trade(price=50.2, ts=0.02)

        post = mm.quote(mid_price=50.0, inventory=0, ts=0.03).hawkes_intensity

        assert post > baseline

    def test_realised_vol_affects_skew(self):
        """Volatile prices should produce larger inventory skew."""
        cfg = HawkesMMConfig(gamma=1.0, vol_window=10)
        mm = HawkesMarketMaker(config=cfg)

        # Feed oscillating prices to create vol
        rng = np.random.RandomState(42)
        prices = 50.0 + rng.randn(15) * 2.0
        for i, p in enumerate(prices):
            mm.on_trade(price=float(p), ts=float(i))

        q = mm.quote(mid_price=50.0, inventory=5, ts=20.0)
        assert q.inventory_skew > 0.0
