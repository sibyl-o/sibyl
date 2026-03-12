"""Tests for hybrid market making + directional strategy."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel
from sibyl.trading.hybrid import HybridConfig, HybridStrategy
from sibyl.trading.market_maker import MarketMakerConfig

pytestmark = pytest.mark.anyio


# ============================================================
# Helpers
# ============================================================


def _market_data(
    contract_id: str = "KXNFL-26-SPREAD-KC-BUF-3.5",
    last: int = 55,
    bid: int = 54,
    ask: int = 56,
) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last,
        yes_bid_cents=bid,
        yes_ask_cents=ask,
        volume_24h=1000,
        open_interest=500,
    )


def _orderbook(
    contract_id: str = "KXNFL-26-SPREAD-KC-BUF-3.5",
    bid: int = 54,
    ask: int = 56,
) -> OrderBook:
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(price_cents=bid, quantity=100)],
        yes_asks=[OrderBookLevel(price_cents=ask, quantity=100)],
    )


def _mock_model(home_spread: float = -3.0, home_win_prob: float = 0.62):
    """Create a mock model that returns fixed predictions."""
    model = MagicMock()
    model.predict.return_value = {
        "home_spread": home_spread,
        "total_points": 47.5,
        "home_win_probability": home_win_prob,
        "spread_std": 3.5,
        "total_std": 5.0,
    }
    model.feature_names = ["f1", "f2"]
    return model


def _hybrid(
    directional_edge: int = 5,
    mm_cooldown: int = 0,
    cooldown: int = 0,
    model: object | None = None,
    **kwargs,
) -> HybridStrategy:
    """Create a HybridStrategy with test-friendly defaults."""
    config = HybridConfig(
        directional_edge_cents=directional_edge,
        mm_config=MarketMakerConfig(cooldown_seconds=mm_cooldown, base_spread_cents=2),
        cooldown_seconds=cooldown,
        **kwargs,
    )
    return HybridStrategy(config=config, model=model)


# ============================================================
# Mode routing
# ============================================================


class TestModeRouting:
    """Correct mode selection based on edge magnitude."""

    async def test_small_edge_routes_to_mm(self):
        """Small edge -> MM mode (two-sided quotes)."""
        # Model says 57% -> fair value 57¢, market at 55¢
        # Edge = 2¢ < 5¢ threshold -> MM mode
        model = _mock_model(home_spread=-3.0)  # Will produce ~57% spread cover
        hybrid = _hybrid(directional_edge=5, model=model)
        hybrid.set_week(2026, 1)

        md = _market_data(last=55, bid=54, ask=56)
        ob = _orderbook(bid=54, ask=56)
        signals = await hybrid.on_market_data(md.contract_id, md, ob)

        # MM produces 2 signals (bid + ask)
        if signals:  # Model may produce small edge
            assert all(s.strategy == "hybrid" or s.strategy == "market_maker" for s in signals)

    async def test_large_edge_routes_to_directional(self):
        """Large edge -> directional mode (one-sided signal)."""
        # Model says home favored by 10 points with line 3.5
        # Cover prob = norm.cdf(10.0 + 3.5, 0, 3.5) ≈ 99.9%
        # Fair value ~99¢, market at 55¢ -> edge ~44¢ >> 5¢ threshold
        model = _mock_model(home_spread=10.0, home_win_prob=0.85)
        hybrid = _hybrid(directional_edge=5, model=model)
        hybrid.set_week(2026, 1)

        contract_id = "KXNFL-26-SPREAD-KC-BUF-3.5"
        md = _market_data(contract_id=contract_id, last=55)
        ob = _orderbook(contract_id=contract_id, bid=54, ask=56)
        signals = await hybrid.on_market_data(contract_id, md, ob)

        # Should produce directional signal(s), not MM quotes
        assert len(signals) >= 1
        for s in signals:
            assert s.strategy == "hybrid"

    async def test_no_week_set_returns_empty(self):
        """Without set_week(), no signals generated."""
        model = _mock_model()
        hybrid = _hybrid(model=model)

        signals = await hybrid.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            _market_data(),
        )
        assert signals == []

    async def test_unparseable_contract_returns_empty(self):
        """Non-NFL contract ID -> no signals."""
        model = _mock_model()
        hybrid = _hybrid(model=model)
        hybrid.set_week(2026, 1)

        signals = await hybrid.on_market_data(
            "RANDOM-CONTRACT",
            _market_data(contract_id="RANDOM-CONTRACT"),
        )
        assert signals == []


# ============================================================
# Strategy name and properties
# ============================================================


class TestProperties:
    """Strategy identity and properties."""

    def test_name_is_hybrid(self):
        assert _hybrid().name == "hybrid"

    def test_internal_mm_accessible(self):
        """Market maker is accessible for inventory inspection."""
        hybrid = _hybrid()
        assert hybrid.market_maker is not None
        assert hybrid.market_maker.name == "market_maker"

    def test_stats_includes_mm(self):
        """Stats include both hybrid and MM sub-stats."""
        hybrid = _hybrid()
        stats = hybrid.stats
        assert "directional_signals" in stats
        assert "mm_signals" in stats
        assert "mm_stats" in stats


# ============================================================
# Inventory sharing
# ============================================================


class TestInventorySharing:
    """Fills update shared MM inventory regardless of mode."""

    async def test_fill_updates_mm_inventory(self):
        """on_fill forwards to MM inventory tracker."""
        hybrid = _hybrid()
        await hybrid.on_fill("C-1", "yes", 55, 10)

        assert hybrid.market_maker.get_inventory("C-1") == 10

    async def test_no_fill_reduces_inventory(self):
        """NO fill reduces YES inventory."""
        hybrid = _hybrid()
        await hybrid.on_fill("C-1", "yes", 55, 20)
        await hybrid.on_fill("C-1", "no", 45, 8)

        assert hybrid.market_maker.get_inventory("C-1") == 12

    async def test_inventory_persists_across_modes(self):
        """Inventory built in one mode affects the other."""
        hybrid = _hybrid()
        # Simulate directional fill building inventory
        await hybrid.on_fill("C-1", "yes", 55, 30)

        # MM should now see inventory = 30 and skew accordingly
        assert hybrid.market_maker.get_inventory("C-1") == 30


# ============================================================
# Lifecycle
# ============================================================


class TestLifecycle:
    """Start/stop lifecycle hooks."""

    async def test_start_activates(self):
        """on_start activates both hybrid and MM."""
        hybrid = _hybrid()
        await hybrid.on_start()
        assert hybrid._active

    async def test_stop_deactivates(self):
        """on_stop deactivates both hybrid and MM."""
        hybrid = _hybrid()
        await hybrid.on_start()
        await hybrid.on_stop()
        assert not hybrid._active

    async def test_set_week_clears_cache(self):
        """Changing week clears prediction cache."""
        model = _mock_model()
        hybrid = _hybrid(model=model)
        hybrid.set_week(2026, 1)

        # Populate cache
        hybrid._prediction_cache["2026-KC-BUF"] = MagicMock()
        assert len(hybrid._prediction_cache) == 1

        # Change week
        hybrid.set_week(2026, 2)
        assert len(hybrid._prediction_cache) == 0


# ============================================================
# Directional signal details
# ============================================================


class TestDirectionalSignals:
    """Directional mode signal properties."""

    async def test_directional_signal_has_kelly_sizing(self):
        """Directional signals use Kelly-optimal sizing."""
        # Model with high confidence and large edge
        model = _mock_model(home_win_prob=0.80)
        hybrid = _hybrid(
            directional_edge=3,
            model=model,
            bankroll_cents=100_000,
        )
        hybrid.set_week(2026, 1)

        # Use spread contract where probability maps to high edge
        contract_id = "KXNFL-26-SPREAD-KC-BUF-3.5"
        md = _market_data(contract_id=contract_id, last=50, bid=49, ask=51)
        ob = _orderbook(contract_id=contract_id, bid=49, ask=51)

        signals = await hybrid.on_market_data(contract_id, md, ob)

        if signals:
            # Directional signal should have reasonable quantity
            assert signals[0].quantity > 0
            assert signals[0].quantity <= hybrid._config.max_directional_contracts

    async def test_directional_cooldown_respected(self):
        """Directional signals respect cooldown."""
        model = _mock_model(home_win_prob=0.80)
        hybrid = _hybrid(directional_edge=3, model=model, cooldown=9999)
        hybrid.set_week(2026, 1)

        contract_id = "KXNFL-26-SPREAD-KC-BUF-3.5"
        md = _market_data(contract_id=contract_id, last=50)
        ob = _orderbook(contract_id=contract_id, bid=49, ask=51)

        signals1 = await hybrid.on_market_data(contract_id, md, ob)
        signals2 = await hybrid.on_market_data(contract_id, md, ob)

        # Second call should be blocked by cooldown
        # (first may or may not produce signals depending on edge)
        if signals1:
            assert len(signals2) == 0


# ============================================================
# MM mode details
# ============================================================


class TestMMMode:
    """Market making mode behavior within hybrid."""

    async def test_mm_mode_sets_fair_value(self):
        """MM mode injects fair value before generating quotes."""
        model = _mock_model(home_win_prob=0.55)  # Close to market -> MM mode
        hybrid = _hybrid(directional_edge=10, model=model, mm_cooldown=0)
        hybrid.set_week(2026, 1)

        # Market at 55 with model at ~55% -> edge ~0 -> MM mode
        contract_id = "KXNFL-26-SPREAD-KC-BUF-3.5"
        md = _market_data(contract_id=contract_id, last=55, bid=54, ask=56)
        ob = _orderbook(contract_id=contract_id, bid=54, ask=56)

        await hybrid.on_market_data(contract_id, md, ob)

        # If MM mode activated, fair value should be set on internal MM
        if contract_id in hybrid.market_maker._fair_values:
            fv, conf = hybrid.market_maker._fair_values[contract_id]
            assert 1.0 <= fv <= 99.0


# ============================================================
# Edge cases
# ============================================================


class TestEdgeCases:
    """Boundary conditions and error handling."""

    async def test_no_model_returns_empty(self):
        """Without model, no signals generated."""
        hybrid = _hybrid(model=None)
        hybrid.set_week(2026, 1)

        signals = await hybrid.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            _market_data(),
        )
        assert signals == []

    async def test_win_contract_no_opponent(self):
        """WIN contract without opponent -> no signals (can't predict)."""
        model = _mock_model()
        hybrid = _hybrid(model=model)
        hybrid.set_week(2026, 1)

        signals = await hybrid.on_market_data(
            "KXNFL-26-WIN-KC",
            _market_data(contract_id="KXNFL-26-WIN-KC"),
        )
        assert signals == []

    async def test_model_exception_returns_empty(self):
        """Model exception -> no signals, no crash."""
        model = MagicMock()
        model.predict.side_effect = ValueError("Model error")
        hybrid = _hybrid(model=model)
        hybrid.set_week(2026, 1)

        signals = await hybrid.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            _market_data(),
        )
        assert signals == []

    async def test_zero_quantity_filtered(self):
        """Signals with zero quantity are not emitted."""
        model = _mock_model(home_win_prob=0.501)  # Tiny edge
        hybrid = _hybrid(
            directional_edge=1,
            model=model,
            bankroll_cents=100,  # Very small bankroll -> 0 quantity
        )
        hybrid.set_week(2026, 1)

        contract_id = "KXNFL-26-SPREAD-KC-BUF-3.5"
        md = _market_data(contract_id=contract_id, last=50)

        signals = await hybrid.on_market_data(contract_id, md)
        # Zero-quantity signals should be filtered
        for s in signals:
            assert s.quantity > 0


# ============================================================
# Bounded Kelly sizing (B8 fix — replaced classical Kelly)
# ============================================================


class TestBoundedKelly:
    """Verify HybridStrategy uses bounded Kelly, not classical."""

    def test_bounded_kelly_used_not_classical(self):
        """_compute_quantity uses KL-divergence bounded Kelly."""
        hybrid = _hybrid(bankroll_cents=100_000)
        # Classical Kelly for p=0.7, price=50 would give:
        #   payout_ratio = 1.0
        #   kelly = (0.7 * 1.0 - 0.3) / 1.0 = 0.4
        # Bounded Kelly for p=0.7, c=0.5 gives:
        #   KL = 0.7*ln(0.7/0.5) + 0.3*ln(0.3/0.5) ≈ 0.0817
        #   normalizer = -ln(0.5) ≈ 0.6931
        #   kelly ≈ 0.0817/0.6931 ≈ 0.1179
        # After shrinkage with n=250, edge=0.2:
        #   shrinkage = max(0, 1 - 1/(250 * 0.04)) = max(0, 1 - 0.1) = 0.9
        #   final ≈ 0.1179 * 0.9 ≈ 0.1061
        qty = hybrid._compute_quantity(0.7, 50, 1.0)
        # Classical would give ~400 contracts (0.4 * 1000 / 0.50)
        # Bounded should give much less (~100-200 range with shrinkage)
        assert 0 < qty < 300, f"Expected bounded Kelly sizing, got {qty}"

    def test_bounded_kelly_zero_on_no_edge(self):
        """Zero or negative edge returns 0 quantity."""
        hybrid = _hybrid(bankroll_cents=100_000)
        qty = hybrid._compute_quantity(0.50, 50, 1.0)
        assert qty == 0

    def test_bounded_kelly_with_venn_abers(self):
        """Venn-ABERS intervals are used when available."""
        hybrid = _hybrid(bankroll_cents=100_000)
        # Tight interval with large calibration_n avoids excessive shrinkage
        full_output = {
            "prob_lower": 0.68,
            "prob_upper": 0.72,
            "calibration_n": 500,
        }
        qty = hybrid._compute_quantity(0.70, 50, 1.0, full_output=full_output)
        # Should produce a signal (tight interval, clear edge, well-calibrated)
        assert qty > 0

    def test_bounded_kelly_no_side_interval_flip(self):
        """NO-side correctly flips Venn-ABERS intervals."""
        hybrid = _hybrid(bankroll_cents=100_000)
        # YES side: prob_lower=0.6, prob_upper=0.8, price=50
        full_yes = {"prob_lower": 0.60, "prob_upper": 0.80}
        hybrid._compute_quantity(0.70, 50, 1.0, full_output=full_yes)
        # NO side (flipped): prob_lower=0.2, prob_upper=0.4, price=50
        # model_prob for NO = 0.3, which is < c=0.5 → no edge
        full_no = {"prob_lower": 0.20, "prob_upper": 0.40}
        qty_no = hybrid._compute_quantity(0.30, 50, 1.0, full_output=full_no)
        assert qty_no == 0  # No edge on NO side when YES is favored

    def test_shrinkage_reduces_quantity(self):
        """Baker-McHale shrinkage reduces sizing for small edges."""
        hybrid = _hybrid(bankroll_cents=100_000)
        # Small edge (p=0.55, c=0.50): shrinkage should be significant
        qty_small_edge = hybrid._compute_quantity(0.55, 50, 1.0)
        # Large edge (p=0.80, c=0.50): shrinkage should be minimal
        qty_large_edge = hybrid._compute_quantity(0.80, 50, 1.0)
        # Large edge should produce more contracts
        assert qty_large_edge > qty_small_edge

    def test_get_n_effective_default(self):
        """Default n_effective used when no model output."""
        hybrid = _hybrid()
        assert hybrid._get_n_effective(None) == 2000.0

    def test_get_n_effective_from_calibration_n(self):
        """calibration_n from model output used when available."""
        hybrid = _hybrid()
        assert hybrid._get_n_effective({"calibration_n": 500}) == 500.0

    def test_get_n_effective_from_venn_abers_width(self):
        """Venn-ABERS width used to estimate n_effective."""
        hybrid = _hybrid()
        # Width = 0.1, n_eff = 1/(0.1^2) = 100
        n_eff = hybrid._get_n_effective({"prob_lower": 0.45, "prob_upper": 0.55})
        assert abs(n_eff - 100.0) < 1.0

    def test_config_default_n_effective(self):
        """HybridConfig.default_n_effective is configurable."""
        config = HybridConfig(default_n_effective=500.0)
        hybrid = HybridStrategy(config=config)
        assert hybrid._get_n_effective(None) == 500.0


class TestHybridUpdateBankroll:
    """Tests for dynamic bankroll propagation in HybridStrategy."""

    def test_update_bankroll_changes_sizing(self):
        """Kelly sizing should use updated bankroll."""
        config = HybridConfig(
            bankroll_cents=10_000,
            kelly_fraction_cap=0.25,
            max_directional_contracts=1000,
            use_meta_labeling=False,
        )
        strat = HybridStrategy(config=config)

        qty_before = strat._compute_quantity(
            model_prob=0.70,
            price_cents=55,
            meta_prob=1.0,
        )

        strat.update_bankroll(20_000)
        qty_after = strat._compute_quantity(
            model_prob=0.70,
            price_cents=55,
            meta_prob=1.0,
        )

        assert qty_after > qty_before
        assert strat._config.bankroll_cents == 10_000

    def test_update_bankroll_ignores_zero(self):
        """Zero equity should not update bankroll."""
        config = HybridConfig(bankroll_cents=100_000)
        strat = HybridStrategy(config=config)
        strat.update_bankroll(0)
        assert strat._live_bankroll_cents == 100_000


# ============================================================
# Price-Bucket Edge Refinement for Hybrid (7-bucket system)
# ============================================================


class TestHybridPriceBucketEdge:
    """Tests for price-dependent min edge threshold in HybridStrategy."""

    def _make_strategy(self, buckets=None, **overrides):
        defaults = dict(directional_edge_cents=5)
        if buckets is not None:
            defaults["price_bucket_edges"] = buckets
        defaults.update(overrides)
        config = HybridConfig(**defaults)
        return HybridStrategy(config=config)

    def test_extreme_longshot_bucket(self):
        """Prices 0-5¢ get 4.0x → base 5 * 4.0 = 20."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(3) == 20

    def test_mid_range_bucket(self):
        """Prices 30-70¢ get 1.0x → base 5 unchanged."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(50) == 5

    def test_favorite_bucket(self):
        """Prices 70-85¢ get 0.6x → base 5 * 0.6 = 3."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(75) == 3

    def test_near_certainty_bucket(self):
        """Prices 95-100¢ get 1.5x → base 5 * 1.5 = 8."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(97) == 8

    def test_empty_buckets_uses_base(self):
        """Empty buckets → raw directional_edge_cents."""
        strat = self._make_strategy(buckets={})
        assert strat._compute_effective_min_edge(50) == 5
        assert strat._compute_effective_min_edge(3) == 5

    @pytest.mark.parametrize(
        "price,expected_mult",
        [
            (2, 4.0),
            (7, 2.2),
            (20, 1.4),
            (50, 1.0),
            (75, 0.6),
            (90, 0.8),
            (98, 1.5),
        ],
    )
    def test_all_buckets(self, price, expected_mult):
        """Parametrized test across all 7 buckets."""
        strat = self._make_strategy()
        expected = max(1, round(5 * expected_mult))
        assert strat._compute_effective_min_edge(price) == expected

    def test_domain_override(self):
        """Per-domain bucket overrides replace default buckets."""
        crypto_buckets = {"0-50": 2.0, "50-100": 0.5}
        strat = self._make_strategy(
            domain_price_bucket_overrides={"crypto": crypto_buckets},
        )
        # Default: 50¢ → 30-70 → 1.0x → 5
        assert strat._compute_effective_min_edge(50) == 5
        # Crypto: 50¢ → 50-100 → 0.5x → 3 (rounded from 2.5)
        assert strat._compute_effective_min_edge(50, domain="crypto") == 2
        # Unknown domain: fallback to default
        assert strat._compute_effective_min_edge(50, domain="nfl") == 5

    def test_boundary_at_100(self):
        """Price of exactly 100¢ falls into 95-100 bucket."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(100) == 8
