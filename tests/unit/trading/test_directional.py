"""Tests for directional trading strategy.

Tests contract ID parsing (legacy), edge calculation, signal generation,
the full strategy pipeline with mock model components, and
registry-based prediction routing.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Position, Side

pytestmark = pytest.mark.anyio

from sibyl.trading._legacy_parsing import (  # noqa: E402
    GamePrediction,
    parse_contract_id,
)
from sibyl.trading.directional import (  # noqa: E402
    CachedPrediction,
    DirectionalConfig,
    DirectionalStrategy,
)

# ============================================================
# Contract ID parsing (legacy)
# ============================================================


class TestParseContractId:
    """Parse Kalshi NFL contract IDs into structured data."""

    def test_win_contract(self):
        parsed = parse_contract_id("KXNFL-26-WIN-KC")
        assert parsed is not None
        assert parsed.contract_type == "win"
        assert parsed.season == 2026
        assert parsed.home_team == "KC"

    def test_spread_contract(self):
        parsed = parse_contract_id("KXNFL-26-SPREAD-KC-BUF-3.5")
        assert parsed is not None
        assert parsed.contract_type == "spread"
        assert parsed.season == 2026
        assert parsed.home_team == "KC"
        assert parsed.away_team == "BUF"
        assert parsed.line == 3.5

    def test_spread_negative_line(self):
        parsed = parse_contract_id("KXNFL-26-SPREAD-KC-BUF--3.5")
        assert parsed is not None
        assert parsed.line == -3.5

    def test_total_contract(self):
        parsed = parse_contract_id("KXNFL-26-TOTAL-KC-BUF-47.5")
        assert parsed is not None
        assert parsed.contract_type == "total"
        assert parsed.line == 47.5

    def test_unknown_contract_returns_none(self):
        assert parse_contract_id("CRYPTO-BTC-50K") is None
        assert parse_contract_id("") is None
        assert parse_contract_id("KXNFL-26-UNKNOWN-KC") is None

    def test_case_insensitive(self):
        parsed = parse_contract_id("kxnfl-26-win-kc")
        assert parsed is not None
        assert parsed.home_team == "KC"

    def test_game_key(self):
        parsed = parse_contract_id("KXNFL-26-SPREAD-KC-BUF-3.5")
        assert parsed.game_key == "2026-KC-BUF"

    def test_two_letter_team(self):
        parsed = parse_contract_id("KXNFL-26-WIN-SF")
        assert parsed is not None
        assert parsed.home_team == "SF"

    def test_three_letter_team(self):
        parsed = parse_contract_id("KXNFL-26-WIN-LAR")
        assert parsed is not None
        assert parsed.home_team == "LAR"


# ============================================================
# GamePrediction (legacy)
# ============================================================


class TestGamePrediction:
    """GamePrediction dataclass."""

    def test_away_win_probability(self):
        pred = GamePrediction(
            home_team="KC",
            away_team="BUF",
            season=2026,
            week=5,
            home_spread=-3.0,
            total_points=48.5,
            home_win_probability=0.65,
            spread_std=10.0,
            total_std=8.0,
            features={},
        )
        assert pred.away_win_probability == pytest.approx(0.35)


# ============================================================
# Strategy with legacy mock model
# ============================================================


def _mock_model(
    home_spread: float = -3.0,
    total_points: float = 48.5,
    home_win_prob: float = 0.65,
    spread_std: float = 10.0,
    total_std: float = 8.0,
) -> MagicMock:
    """Create a mock model with the legacy predict() interface."""
    model = MagicMock()
    model.predict.return_value = {
        "home_spread": home_spread,
        "total_points": total_points,
        "home_win_probability": home_win_prob,
        "spread_std": spread_std,
        "total_std": total_std,
    }
    model.feature_extractor = MagicMock()
    model.feature_extractor.extract_game_features.return_value = {"feat_1": 1.0}
    model.feature_names = [f"feat_{i}" for i in range(382)]
    return model


def _market_data(
    last_price: int = 55,
    yes_ask: int = 56,
    volume: int = 100,
) -> MarketData:
    return MarketData(
        contract_id="KXNFL-26-SPREAD-KC-BUF-3.5",
        last_price_cents=last_price,
        yes_bid_cents=last_price - 1,
        yes_ask_cents=yes_ask,
        volume_24h=volume,
        open_interest=0,
    )


def _orderbook(bid: int = 54, ask: int = 56) -> OrderBook:
    return OrderBook(
        contract_id="KXNFL-26-SPREAD-KC-BUF-3.5",
        yes_bids=[OrderBookLevel(price_cents=bid, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=ask, quantity=50)],
    )


class TestDirectionalStrategy:
    """End-to-end strategy tests with mock model (legacy interface)."""

    @pytest.fixture
    def strategy(self):
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
        )
        model = _mock_model(home_spread=10.0, home_win_prob=0.70)
        strat = DirectionalStrategy(config=config, model=model)
        strat.set_week(2026, 5)
        return strat

    async def test_generates_buy_signal_on_edge(self, strategy):
        """Positive edge generates a YES buy signal."""
        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        signals = await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES
        assert sig.edge_cents > 0
        assert sig.quantity > 0
        assert sig.strategy == "directional"

    async def test_no_signal_below_edge_threshold(self):
        """No signal when edge is below threshold."""
        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
            bankroll_cents=100_000,
        )
        model = _mock_model(home_win_prob=0.56)
        strat = DirectionalStrategy(config=config, model=model)
        strat.set_week(2026, 5)

        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        signals = await strat.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )
        assert len(signals) == 0

    async def test_no_buy_signal_on_overpriced(self):
        """Generates NO signal when model prob < market price."""
        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
            bankroll_cents=100_000,
        )
        model = _mock_model(home_spread=-15.0, home_win_prob=0.30)
        strat = DirectionalStrategy(config=config, model=model)
        strat.set_week(2026, 5)

        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        signals = await strat.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )
        assert len(signals) == 1
        assert signals[0].side == Side.NO
        # ADR-021 #24: model_prob is the TRADED (NO) side bet-confidence (the flipped
        # 1 - forecast, correct for sizing), but forecast_prob is the calibrated P(YES)
        # the measurement ledger records — for a NO bet it is exactly 1 - model_prob and
        # below 0.5 (the contract was overpriced vs the model's YES-forecast).
        assert signals[0].metadata["forecast_prob"] == pytest.approx(
            1.0 - signals[0].model_prob, abs=1e-6
        )
        assert signals[0].metadata["forecast_prob"] < 0.5

    async def test_unknown_contract_ignored(self, strategy):
        """Unknown contract ID produces no signal."""
        md = MarketData(
            contract_id="CRYPTO-BTC",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        signals = await strategy.on_market_data("CRYPTO-BTC", md)
        assert len(signals) == 0

    async def test_win_contract_without_opponent_skipped(self, strategy):
        """Win contract can't be predicted without opponent in ID."""
        md = MarketData(
            contract_id="KXNFL-26-WIN-KC",
            last_price_cents=60,
            yes_bid_cents=59,
            yes_ask_cents=61,
            volume_24h=100,
            open_interest=0,
        )
        signals = await strategy.on_market_data("KXNFL-26-WIN-KC", md)
        assert len(signals) == 0

    async def test_week_not_set_skips(self):
        """No signals before set_week is called."""
        config = DirectionalConfig(use_meta_labeling=False, bankroll_cents=100_000)
        model = _mock_model(home_win_prob=0.70)
        strat = DirectionalStrategy(config=config, model=model)
        # Don't call set_week

        md = _market_data(last_price=55)
        signals = await strat.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
        )
        assert len(signals) == 0

    async def test_cooldown_prevents_spam(self, strategy):
        """Cooldown prevents signals on same contract within window."""
        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        signals1 = await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )
        assert len(signals1) == 1

        signals2 = await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )
        assert len(signals2) == 0

    async def test_prediction_cached(self, strategy):
        """Prediction is cached and reused for same contract."""
        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )
        assert strategy._model.predict.call_count == 1

        # Same contract — should use cache (but cooldown blocks signal)
        # Use a different contract same game
        md2 = MarketData(
            contract_id="KXNFL-26-TOTAL-KC-BUF-47.5",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        await strategy.on_market_data("KXNFL-26-TOTAL-KC-BUF-47.5", md2)
        # Legacy path caches per contract_id, so a different contract
        # would call predict again
        assert strategy._model.predict.call_count == 2

    def test_set_week_clears_cache(self, strategy):
        """Changing week clears the prediction cache."""
        strategy._prediction_cache["test"] = CachedPrediction(
            cache_key="test",
            probability=0.65,
            confidence=0.5,
            full_output={},
        )
        assert len(strategy._prediction_cache) == 1
        strategy.set_week(2026, 6)
        assert len(strategy._prediction_cache) == 0


# ============================================================
# Strategy with DomainRegistry
# ============================================================


class TestDirectionalWithRegistry:
    """Tests using the DomainRegistry path instead of legacy model."""

    @pytest.fixture
    def registry(self):
        """Create a mock DomainRegistry."""
        from sibyl.domains.base import ContractMetadata

        reg = MagicMock()
        reg.parse_contract.return_value = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-26-KC",
            extra={"team": "KC", "season": 2026},
        )
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.20,
            "confidence": 0.7,
        }
        reg.get_model_for_contract.return_value = model
        return reg

    @pytest.fixture
    def strategy(self, registry):
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
        )
        return DirectionalStrategy(config=config, registry=registry)

    async def test_registry_generates_signal(self, strategy, registry):
        """Registry-routed prediction generates a signal."""
        # Model says 30% prob, market at 10% -> edge = 20 cents -> YES signal
        # (needs >13¢ edge due to YES low-price bias penalty at 10¢)
        registry.get_model_for_contract.return_value.predict_full.return_value = {
            "probability": 0.30,
            "confidence": 0.7,
        }
        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=10,
            yes_bid_cents=9,
            yes_ask_cents=11,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXSB-26-KC",
            yes_bids=[OrderBookLevel(price_cents=9, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=11, quantity=50)],
        )

        signals = await strategy.on_market_data("KXSB-26-KC", md, ob)
        assert len(signals) == 1
        assert signals[0].side == Side.YES
        assert signals[0].edge_cents >= 5
        registry.parse_contract.assert_called_with("KXSB-26-KC")
        registry.get_model_for_contract.assert_called_with("KXSB-26-KC")

    async def test_registry_unknown_contract(self, strategy, registry):
        """Registry returns None for unknown contract -> no signal."""
        registry.parse_contract.return_value = None
        md = MarketData(
            contract_id="UNKNOWN-1",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        signals = await strategy.on_market_data("UNKNOWN-1", md)
        assert len(signals) == 0

    async def test_registry_no_model(self, strategy, registry):
        """No model for contract -> no signal."""
        registry.get_model_for_contract.return_value = None
        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=10,
            yes_bid_cents=9,
            yes_ask_cents=11,
            volume_24h=100,
            open_interest=0,
        )
        signals = await strategy.on_market_data("KXSB-26-KC", md)
        assert len(signals) == 0

    async def test_registry_no_edge(self, strategy, registry):
        """Model prob matches market -> no edge -> no signal."""
        registry.get_model_for_contract.return_value.predict_full.return_value = {
            "probability": 0.50,
            "confidence": 0.7,
        }
        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXSB-26-KC",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strategy.on_market_data("KXSB-26-KC", md, ob)
        assert len(signals) == 0

    async def test_registry_buy_no_signal(self, strategy, registry):
        """Model says low prob, market high -> buy NO."""
        registry.get_model_for_contract.return_value.predict_full.return_value = {
            "probability": 0.10,
            "confidence": 0.7,
        }
        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXSB-26-KC",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strategy.on_market_data("KXSB-26-KC", md, ob)
        assert len(signals) == 1
        assert signals[0].side == Side.NO

    async def test_context_passed_to_model(self, strategy, registry):
        """Context kwargs are forwarded to model.predict_full()."""
        strategy.set_context(season=2026, week=10)
        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=10,
            yes_bid_cents=9,
            yes_ask_cents=11,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXSB-26-KC",
            yes_bids=[OrderBookLevel(price_cents=9, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=11, quantity=50)],
        )
        await strategy.on_market_data("KXSB-26-KC", md, ob)
        model = registry.get_model_for_contract.return_value
        model.predict_full.assert_called_once()
        call_kwargs = model.predict_full.call_args
        assert call_kwargs[1]["season"] == 2026
        assert call_kwargs[1]["week"] == 10

    async def test_domain_context_merged_into_prediction(self, strategy, registry):
        """Plugin.get_prediction_context() is called and merged into predict."""
        import pandas as pd

        # Make the plugin return domain-specific context
        plugin = MagicMock()
        prices_df = pd.DataFrame({"close": [95000.0]})
        plugin.get_prediction_context.return_value = {"prices": prices_df, "extra": "val"}
        registry.get_plugin.return_value = plugin

        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=10,
            yes_bid_cents=9,
            yes_ask_cents=11,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXSB-26-KC",
            yes_bids=[OrderBookLevel(price_cents=9, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=11, quantity=50)],
        )
        await strategy.on_market_data("KXSB-26-KC", md, ob)

        model = registry.get_model_for_contract.return_value
        call_kwargs = model.predict_full.call_args[1]
        assert call_kwargs["extra"] == "val"
        # prices should be passed through
        assert call_kwargs["prices"] is prices_df

    async def test_domain_context_overrides_strategy_context(self, strategy, registry):
        """Domain context takes precedence over strategy context."""
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"season": 2099}
        registry.get_plugin.return_value = plugin

        strategy.set_context(season=2026, week=10)

        md = MarketData(
            contract_id="KXSB-26-KC",
            last_price_cents=10,
            yes_bid_cents=9,
            yes_ask_cents=11,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXSB-26-KC",
            yes_bids=[OrderBookLevel(price_cents=9, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=11, quantity=50)],
        )
        await strategy.on_market_data("KXSB-26-KC", md, ob)

        model = registry.get_model_for_contract.return_value
        call_kwargs = model.predict_full.call_args[1]
        # Domain context overrides
        assert call_kwargs["season"] == 2099
        # Strategy context still present for non-overridden keys
        assert call_kwargs["week"] == 10


# ============================================================
# Quantity sizing
# ============================================================


class TestQuantitySizing:
    """Kelly-based position sizing."""

    def test_kelly_sizing_basic(self):
        config = DirectionalConfig(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
        )
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(model_prob=0.70, price_cents=55, meta_prob=1.0)
        assert qty > 0
        assert qty <= config.max_contracts_per_signal

    def test_no_edge_no_quantity(self):
        config = DirectionalConfig(bankroll_cents=100_000, use_meta_labeling=False)
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(model_prob=0.55, price_cents=55, meta_prob=1.0)
        assert qty == 0

    def test_negative_edge_no_quantity(self):
        config = DirectionalConfig(bankroll_cents=100_000, use_meta_labeling=False)
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(model_prob=0.40, price_cents=55, meta_prob=1.0)
        assert qty == 0

    def test_meta_labeling_scales_quantity(self):
        config = DirectionalConfig(
            bankroll_cents=10_000,
            kelly_fraction_cap=0.25,
            max_contracts_per_signal=1000,
            use_meta_labeling=True,
        )
        strat = DirectionalStrategy(config=config)
        qty_full = strat._compute_quantity(model_prob=0.70, price_cents=55, meta_prob=0.8)
        qty_half = strat._compute_quantity(model_prob=0.70, price_cents=55, meta_prob=0.5)
        assert qty_full > qty_half

    def test_quantity_capped(self):
        config = DirectionalConfig(
            bankroll_cents=10_000_000,
            max_contracts_per_signal=50,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
        )
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(model_prob=0.90, price_cents=10, meta_prob=1.0)
        assert qty <= 50

    def test_extreme_prices(self):
        config = DirectionalConfig(bankroll_cents=100_000, use_meta_labeling=False)
        strat = DirectionalStrategy(config=config)
        qty_cheap = strat._compute_quantity(model_prob=0.15, price_cents=5, meta_prob=1.0)
        assert qty_cheap >= 0
        qty_expensive = strat._compute_quantity(model_prob=0.98, price_cents=95, meta_prob=1.0)
        assert qty_expensive >= 0


# ============================================================
# Correlation-aware Kelly sizing
# ============================================================


class TestCorrelationKelly:
    """Kelly sizing with group and portfolio budget constraints."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
            group_kelly_cap=0.15,
            portfolio_kelly_cap=0.25,
            cross_group_correlation=0.7,
            max_contracts_per_signal=500,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        return DirectionalStrategy(config=config)

    def test_group_budget_limits_second_contract(self):
        """Second contract in same group gets reduced allocation."""
        strat = self._make_strategy()

        # First BTC contract: big edge, gets full allocation
        qty1 = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        assert qty1 > 0

        # Second BTC contract: same edge, but group budget partly used
        qty2 = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )

        # Second should be smaller (group budget depleted)
        assert qty2 < qty1

    def test_group_budget_exhaustion(self):
        """Third contract in exhausted group gets zero."""
        strat = self._make_strategy(group_kelly_cap=0.10)

        # Allocate until group exhausted
        qty1 = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        qty2 = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        qty3 = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )

        assert qty1 > 0
        # Eventually must exhaust
        total = qty1 + qty2 + qty3
        cost = total * 0.50  # 50¢ each
        bankroll = 1000.0  # $1,000
        assert cost / bankroll <= 0.10 + 0.01  # Within group cap (+ rounding)

    def test_different_groups_independent(self):
        """BTC and ETH groups have separate budgets."""
        strat = self._make_strategy()

        # Exhaust BTC group
        strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )

        # ETH should still have its own budget
        qty_eth = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="ETH",
        )
        assert qty_eth > 0

    def test_portfolio_cap_limits_cross_group(self):
        """Portfolio cap constrains total allocation across groups."""
        strat = self._make_strategy(
            group_kelly_cap=0.20,  # Generous group cap
            portfolio_kelly_cap=0.15,  # Tight portfolio cap
        )

        # Fill BTC to near portfolio cap
        qty_btc = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        assert qty_btc > 0

        # ETH should be constrained by portfolio cap (not just group cap)
        qty_eth = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="ETH",
        )
        # Total portfolio exposure should respect portfolio_kelly_cap
        bankroll = 1000.0
        total_cost = (qty_btc + qty_eth) * 0.50
        assert total_cost / bankroll <= 0.25  # Generous bound

    def test_cross_correlation_reduces_capacity(self):
        """Higher cross-correlation reduces portfolio capacity."""
        # Low correlation: more capacity
        strat_low = self._make_strategy(cross_group_correlation=0.2)
        strat_low._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        qty_low = strat_low._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="ETH",
        )

        # High correlation: less capacity
        strat_high = self._make_strategy(cross_group_correlation=0.95)
        strat_high._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        qty_high = strat_high._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="ETH",
        )

        # Higher correlation should give less to the second group
        assert qty_high <= qty_low

    async def test_cycle_reset_restores_budget(self):
        """on_cycle_start() resets group allocations."""
        strat = self._make_strategy(group_kelly_cap=0.10)

        # Allocate until exhausted
        strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )

        # Group should be exhausted
        qty_before = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )

        # Reset cycle
        await strat.on_cycle_start()

        # Budget restored
        qty_after = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        assert qty_after > qty_before

    def test_no_group_falls_through(self):
        """Without a group, Kelly sizing works as before (no correlation)."""
        strat = self._make_strategy()

        qty_no_group = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group=None,
        )
        qty_with_group = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        # Without group: no correlation constraint (same raw Kelly)
        assert qty_no_group > 0
        # With group: may or may not differ (depends on caps)
        assert qty_with_group > 0

    def test_effective_portfolio_risk_single_group(self):
        """Single group: effective risk equals the allocation."""
        strat = self._make_strategy()
        strat._group_kelly_used = {"BTC": 0.10}
        assert strat._effective_portfolio_risk() == pytest.approx(0.10)

    def test_effective_portfolio_risk_two_groups(self):
        """Two groups: effective risk includes correlation penalty."""
        strat = self._make_strategy(cross_group_correlation=0.7)
        strat._group_kelly_used = {"BTC": 0.10, "ETH": 0.10}

        risk = strat._effective_portfolio_risk()
        # sqrt(0.01 + 0.01 + 2*0.7*0.01) = sqrt(0.034) ≈ 0.1844
        expected = (0.01 + 0.01 + 2 * 0.7 * 0.01) ** 0.5
        assert risk == pytest.approx(expected, abs=0.001)

    def test_effective_portfolio_risk_zero_correlation(self):
        """Zero correlation: effective risk is sqrt(sum of squares)."""
        strat = self._make_strategy(cross_group_correlation=0.0)
        strat._group_kelly_used = {"BTC": 0.10, "ETH": 0.10}

        risk = strat._effective_portfolio_risk()
        expected = (0.02) ** 0.5  # sqrt(0.01 + 0.01)
        assert risk == pytest.approx(expected, abs=0.001)

    def test_effective_portfolio_risk_perfect_correlation(self):
        """Perfect correlation: effective risk equals sum."""
        strat = self._make_strategy(cross_group_correlation=1.0)
        strat._group_kelly_used = {"BTC": 0.10, "ETH": 0.10}

        risk = strat._effective_portfolio_risk()
        # sqrt(0.01 + 0.01 + 2*1.0*0.01) = sqrt(0.04) = 0.20
        assert risk == pytest.approx(0.20, abs=0.001)


# ============================================================
# Strategy name
# ============================================================


class TestConfidenceFloor:
    """Phase 3: Zero-confidence predictions (expired contracts) generate no signals."""

    async def test_zero_confidence_skipped(self):
        """Prediction with confidence=0 produces no signal."""
        from sibyl.domains.base import ContractMetadata

        reg = MagicMock()
        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-expired",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.99,
            "confidence": 0.0,  # Expired contract
        }
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )

        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
        )
        strat = DirectionalStrategy(config=config, registry=reg)

        md = MarketData(
            contract_id="KXBTC-expired",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-expired",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        # 99% model vs 50% market = huge edge, but confidence=0 → skip
        signals = await strat.on_market_data("KXBTC-expired", md, ob)
        assert len(signals) == 0


class TestExitSignals:
    """Exit signal generation when edge reverses on existing position."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            enable_exits=True,
            exit_edge_cents=0,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        reg = MagicMock()
        from sibyl.domains.base import ContractMetadata

        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )
        return DirectionalStrategy(config=config, registry=reg), model

    async def test_exit_yes_when_edge_reverses(self):
        """Holding YES, edge goes negative → emit exit (sell YES = buy NO)."""
        strat, model = self._make_strategy()
        # Model says 45% but market is at 50% → edge = -5, we hold YES
        model.predict_full.return_value = {"probability": 0.45, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO  # Selling YES = buying NO
        assert sig.quantity == 10  # Close full position
        # Full exits must carry the exit tag or PositionLimits treats the
        # complement-side buy as a fresh ENTRY (2026-07-16 MLB NYMPHI trap:
        # the exit of an over-cap position was itself reduced then blocked).
        assert sig.metadata.get("exit") is True

    async def test_exit_no_when_edge_reverses(self):
        """Holding NO, edge goes positive → emit exit (sell NO = buy YES)."""
        strat, model = self._make_strategy()
        # Model says 55% but market is at 50% → edge = +5, we hold NO
        model.predict_full.return_value = {"probability": 0.55, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.NO,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES  # Selling NO = buying YES
        assert sig.quantity == 10
        assert sig.metadata.get("exit") is True

    async def test_no_exit_when_edge_still_good(self):
        """Holding YES with positive edge → no exit, generates entry instead."""
        strat, model = self._make_strategy()
        # Model says 70% but market is at 50% → big positive edge
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # Should generate an entry signal (not exit)
        if signals:
            assert signals[0].side == Side.YES  # Adding to YES position

    async def test_no_exit_without_positions(self):
        """No positions → no exit signal, entry still works."""
        strat, model = self._make_strategy()
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[],
        )
        assert len(signals) == 1
        assert signals[0].side == Side.YES  # Normal entry

    async def test_exits_disabled(self):
        """enable_exits=False skips exit logic entirely."""
        strat, model = self._make_strategy(enable_exits=False)
        # Edge = 48 - 50 = -2 (below min_edge=5, so no entry; and exits disabled)
        model.predict_full.return_value = {"probability": 0.48, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # No exit (disabled) and edge=-2 is below entry threshold too
        assert len(signals) == 0

    async def test_exit_bypasses_cooldown(self):
        """Exit signals bypass cooldown — should fire even after recent signal."""
        strat, model = self._make_strategy(cooldown_seconds=3600)
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        pos_yes = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        # First call: entry signal
        signals1 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[],
        )
        assert len(signals1) == 1

        # Now edge reverses, still within cooldown
        model.predict_full.return_value = {"probability": 0.40, "confidence": 0.7}
        strat._prediction_cache.clear()  # Force re-predict
        signals2 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos_yes],
        )
        # Exit should fire despite cooldown
        assert len(signals2) == 1
        assert signals2[0].side == Side.NO  # Exit YES


class TestEntryDeduplication:
    """Skip entry signals when already holding same contract+side."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            enable_exits=True,
            exit_edge_cents=0,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        reg = MagicMock()
        from sibyl.domains.base import ContractMetadata

        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )
        return DirectionalStrategy(config=config, registry=reg), model

    async def test_skips_entry_when_already_holding_same_side(self):
        """No new BUY signal if already holding YES on same contract."""
        strat, model = self._make_strategy()
        # Model says 60% → edge +10 over market at 50
        model.predict_full.return_value = {"probability": 0.60, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 0

    async def test_allows_entry_when_no_existing_position(self):
        """Entry signal generated normally when no positions exist."""
        strat, model = self._make_strategy()
        model.predict_full.return_value = {"probability": 0.60, "confidence": 0.7}
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[],
        )
        assert len(signals) == 1
        assert signals[0].side == Side.YES

    async def test_allows_entry_on_opposite_side(self):
        """Holding YES doesn't block a NO entry if edge flips."""
        strat, model = self._make_strategy()
        # Model says 40% → edge -10 (buy NO), but holding YES
        model.predict_full.return_value = {"probability": 0.40, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # Should get an exit signal (edge reversed), not blocked by dedup
        assert len(signals) == 1


class TestVolTargeting:
    """Volatility-targeting position sizing overlay."""

    def _make_strategy(self, vol_target: float = 0.5) -> DirectionalStrategy:
        config = DirectionalConfig(
            min_edge_cents=5,
            kelly_fraction_cap=0.15,
            bankroll_cents=10000,
            vol_target=vol_target,
        )
        return DirectionalStrategy(config=config)

    async def test_vol_targeting_reduces_position_high_vol(self):
        """When realized vol >> target, position is reduced."""
        strat = self._make_strategy(vol_target=0.5)
        await strat.on_cycle_start()
        qty = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
            realized_vol=1.0,
        )
        qty_no_vol = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
        )
        # vol_target/realized_vol = 0.5/1.0 = 0.5x → roughly half
        assert qty < qty_no_vol
        assert qty > 0

    async def test_vol_targeting_increases_position_low_vol(self):
        """When realized vol << target, position scales up (capped at 2x)."""
        strat = self._make_strategy(vol_target=0.5)
        await strat.on_cycle_start()
        qty = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
            realized_vol=0.25,
        )
        qty_no_vol = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
        )
        # vol_target/realized_vol = 0.5/0.25 = 2.0x → double
        assert qty >= qty_no_vol

    async def test_vol_targeting_disabled_by_default(self):
        """vol_target=0.0 means no scaling."""
        strat = self._make_strategy(vol_target=0.0)
        await strat.on_cycle_start()
        qty_with = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
            realized_vol=1.0,
        )
        qty_without = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
        )
        # No scaling when vol_target = 0
        assert qty_with == qty_without

    async def test_vol_targeting_cap_at_2x(self):
        """Extreme low vol doesn't create unbounded leverage."""
        strat = self._make_strategy(vol_target=1.0)
        await strat.on_cycle_start()
        qty = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
            realized_vol=0.1,
        )
        qty_base = strat._compute_quantity(
            model_prob=0.65,
            price_cents=50,
            meta_prob=0.7,
        )
        # vol_target/realized_vol = 1.0/0.1 = 10x, but capped at 2x
        assert qty <= qty_base * 2 + 1  # +1 for rounding


class TestStrategyName:
    def test_name(self):
        strat = DirectionalStrategy()
        assert strat.name == "directional"


# ============================================================
# Microprice integration
# ============================================================


class TestMicroprice:
    """Microprice integration in _get_market_price."""

    def test_get_market_price_uses_microprice(self):
        """With bid/ask sizes, should use volume-weighted microprice."""
        strat = DirectionalStrategy()
        market = MarketData(
            contract_id="test",
            yes_bid_cents=45,
            yes_ask_cents=55,
            last_price_cents=50,
            volume_24h=100,
            open_interest=50,
        )
        # Bid-heavy book: microprice should be above midpoint (50)
        orderbook = OrderBook(
            contract_id="test",
            yes_bids=[OrderBookLevel(price_cents=45, quantity=300)],
            yes_asks=[OrderBookLevel(price_cents=55, quantity=100)],
        )
        price = strat._get_market_price(market, orderbook)
        assert price is not None
        assert price > 50  # Shifted up from mid due to bid pressure

    def test_get_market_price_fallback_without_sizes(self):
        """Without quantities, should fall back to midpoint."""
        strat = DirectionalStrategy()
        market = MarketData(
            contract_id="test",
            yes_bid_cents=45,
            yes_ask_cents=55,
            last_price_cents=50,
            volume_24h=100,
            open_interest=50,
        )
        # Zero-quantity levels → can't use microprice
        orderbook = OrderBook(
            contract_id="test",
            yes_bids=[OrderBookLevel(price_cents=45, quantity=0)],
            yes_asks=[OrderBookLevel(price_cents=55, quantity=0)],
        )
        price = strat._get_market_price(market, orderbook)
        assert price == 50  # Falls back to mid_price_cents


# ============================================================
# Bounded Kelly (KL-divergence)
# ============================================================


class TestBoundedKelly:
    """KL-divergence Kelly for bounded prediction market contracts."""

    def test_no_edge_returns_zero(self):
        """When p == c, KL divergence is 0 → kelly = 0."""
        result = DirectionalStrategy._bounded_kelly(0.60, 0.60)
        assert abs(result) < 1e-9

    def test_positive_edge(self):
        """p > c → positive Kelly fraction."""
        result = DirectionalStrategy._bounded_kelly(0.70, 0.50)
        assert result > 0

    def test_near_certainty(self):
        """p ≈ 1.0, c low → fraction approaches 1.0."""
        result = DirectionalStrategy._bounded_kelly(0.99, 0.10)
        assert result > 0.5

    def test_extreme_price_smaller_than_classical(self):
        """At extreme prices, bounded Kelly < classical Kelly."""
        p, c = 0.15, 0.05
        # Classical: f = (p*b - q) / b where b = (1-c)/c
        b = (1 - c) / c
        classical = (p * b - (1 - p)) / b

        bounded = DirectionalStrategy._bounded_kelly(p, c)
        # Bounded should be more conservative at extremes
        assert bounded < classical or abs(bounded - classical) < 0.05

    def test_symmetric_yes_no(self):
        """YES side and flipped NO side give same Kelly at midpoint.

        When market=50¢: model=70% → buy YES at bounded_kelly(0.70, 0.50).
        When model=30% → buy NO. The caller flips: model_prob=0.70, price=50¢.
        So both sides call bounded_kelly(0.70, 0.50) — same fraction.
        """
        yes_kelly = DirectionalStrategy._bounded_kelly(0.70, 0.50)
        # NO side: caller flips model_prob=1-0.30=0.70, price=100-50=50
        no_kelly = DirectionalStrategy._bounded_kelly(0.70, 0.50)
        assert abs(yes_kelly - no_kelly) < 1e-9

    def test_numerical_stability_extreme_inputs(self):
        """Near 0/1 inputs shouldn't crash or return NaN."""
        import math

        for p in [0.001, 0.999, 0.5]:
            for c in [0.001, 0.999, 0.5]:
                result = DirectionalStrategy._bounded_kelly(p, c)
                assert not math.isnan(result)
                assert not math.isinf(result)
                assert result >= 0.0

    def test_existing_no_edge_no_quantity(self):
        """Model prob == price → zero quantity (no edge)."""
        config = DirectionalConfig(bankroll_cents=100_000, use_meta_labeling=False)
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(model_prob=0.55, price_cents=55, meta_prob=1.0)
        assert qty == 0

    def test_cap_still_applies(self):
        """Bounded Kelly capped at kelly_fraction_cap."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.05,
            use_meta_labeling=False,
        )
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(model_prob=0.90, price_cents=50, meta_prob=1.0)
        # With cap at 5%, max dollars = 0.05 * 1000 = $50 → 100 contracts at 50¢
        assert qty <= 100


# ============================================================
# Baker-McHale shrinkage
# ============================================================


class TestBakerMcHaleShrinkage:
    """Baker-McHale estimation uncertainty shrinkage."""

    def test_zero_edge_returns_zero(self):
        result = DirectionalStrategy._apply_shrinkage(kelly_frac=0.10, edge=0.0, n_effective=1000.0)
        assert result == 0.0

    def test_large_n_large_edge_minimal_shrinkage(self):
        """n=1000, edge=0.15 → shrinkage factor ≈ 1 - 1/(1000*0.0225) ≈ 0.956."""
        result = DirectionalStrategy._apply_shrinkage(
            kelly_frac=0.10,
            edge=0.15,
            n_effective=1000.0,
        )
        # Shrinkage factor: 1 - 1/(1000*0.0225) = 0.9556
        assert result > 0.09  # Very little shrinkage

    def test_small_n_small_edge_heavy_shrinkage(self):
        """n=50, edge=0.03 → shrinkage factor = 1 - 1/(50*0.0009) = 1 - 22.2 → 0."""
        result = DirectionalStrategy._apply_shrinkage(kelly_frac=0.10, edge=0.03, n_effective=50.0)
        assert result == 0.0  # Fully shrunk to zero

    def test_n_from_venn_abers_interval(self):
        """full_output with prob_lower/prob_upper → correct n_eff."""
        config = DirectionalConfig(bankroll_cents=100_000, use_meta_labeling=False)
        strat = DirectionalStrategy(config=config)
        # Width = 0.10 → n_eff = 1/0.01 = 100
        n = strat._get_n_effective({"prob_lower": 0.55, "prob_upper": 0.65})
        assert abs(n - 100.0) < 0.1

    def test_n_from_explicit_calibration_n(self):
        """full_output with calibration_n → uses that directly."""
        config = DirectionalConfig(bankroll_cents=100_000, use_meta_labeling=False)
        strat = DirectionalStrategy(config=config)
        n = strat._get_n_effective({"calibration_n": 500})
        assert n == 500.0

    def test_default_n_when_no_output(self):
        """full_output=None → uses config default."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            default_n_effective=200.0,
        )
        strat = DirectionalStrategy(config=config)
        n = strat._get_n_effective(None)
        assert n == 200.0

    def test_shrinkage_reduces_quantity(self):
        """Same edge, smaller n_effective → smaller quantity."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
        )
        strat_large_n = DirectionalStrategy(config=config)
        strat_small_n = DirectionalStrategy(config=config)

        # Large n → minimal shrinkage
        qty_large = strat_large_n._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            full_output={"calibration_n": 2000},
        )
        # Small n → heavy shrinkage
        qty_small = strat_small_n._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            full_output={"calibration_n": 10},
        )
        assert qty_large > qty_small


# ============================================================
# Bayesian Kelly (interval integration)
# ============================================================


class TestBayesianKelly:
    """Bayesian Kelly integration over Venn-ABERS interval."""

    def test_point_interval_equals_bounded(self):
        """p_lower == p_upper → same as bounded_kelly."""
        strat = DirectionalStrategy()
        point = DirectionalStrategy._bounded_kelly(0.65, 0.50)
        interval = strat._bayesian_kelly(0.65, 0.65, 0.50)
        assert abs(point - interval) < 1e-6

    def test_wide_interval_increases_fraction(self):
        """Wider interval → larger fraction (KL is convex, Jensen's inequality).

        E[KL(p||c)] >= KL(E[p]||c), so integrating over more uncertainty
        gives a *higher* average Kelly fraction. This is correct — more
        spread means more probability mass at extreme edges.
        """
        strat = DirectionalStrategy()
        narrow = strat._bayesian_kelly(0.64, 0.66, 0.50)
        wide = strat._bayesian_kelly(0.55, 0.75, 0.50)
        # Wide interval has more variance → higher average KL
        assert wide >= narrow

    def test_narrow_interval_close_to_point(self):
        """[0.59, 0.61] at market=0.50 → ≈ bounded_kelly(0.60, 0.50)."""
        strat = DirectionalStrategy()
        point = DirectionalStrategy._bounded_kelly(0.60, 0.50)
        interval = strat._bayesian_kelly(0.59, 0.61, 0.50)
        assert abs(point - interval) < 0.01

    def test_interval_crossing_market(self):
        """[0.45, 0.55] at market=0.50 → reduced fraction (some sub-intervals have no edge)."""
        strat = DirectionalStrategy()
        full_edge = DirectionalStrategy._bounded_kelly(0.55, 0.50)
        crossing = strat._bayesian_kelly(0.45, 0.55, 0.50)
        # Crossing interval has less edge on average
        assert crossing < full_edge

    def test_no_side_interval_flipped(self):
        """Verify NO side flips [lo, hi] → [1-hi, 1-lo]."""
        # If model says prob_lower=0.60, prob_upper=0.70 for YES,
        # then for NO: prob_lower=1-0.70=0.30, prob_upper=1-0.60=0.40
        raw_lo, raw_hi = 0.60, 0.70
        no_lo = 1.0 - raw_hi
        no_hi = 1.0 - raw_lo
        assert abs(no_lo - 0.30) < 1e-9
        assert abs(no_hi - 0.40) < 1e-9

    def test_quantity_with_wide_interval_shrunk_by_n_eff(self):
        """Wide interval via full_output → lower n_eff → heavier shrinkage.

        When full_output carries prob_lower/prob_upper, n_eff is derived
        from interval width, which produces heavier Baker-McHale shrinkage
        than the default n_effective.
        """
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
            default_n_effective=500.0,
        )
        strat_point = DirectionalStrategy(config=config)
        strat_interval = DirectionalStrategy(config=config)

        # Point estimate: uses default_n_effective=500 for shrinkage
        qty_point = strat_point._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
        )
        # Wide interval: n_eff derived from width=0.30 → n_eff≈11 → heavy shrinkage
        qty_interval = strat_interval._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            full_output={"prob_lower": 0.55, "prob_upper": 0.85},
            prob_lower=0.55,
            prob_upper=0.85,
        )
        # Despite KL convexity boosting the raw Kelly, the much smaller
        # n_eff from the wide interval causes heavier shrinkage
        assert qty_interval < qty_point

    def test_numerical_accuracy(self):
        """Known trapezoidal result for uniform interval."""
        import math

        strat = DirectionalStrategy()
        # [0.70, 0.80] at market 0.50 — all sub-intervals have positive edge
        result = strat._bayesian_kelly(0.70, 0.80, 0.50)
        assert result > 0
        assert not math.isnan(result)

    def test_fallback_without_intervals(self):
        """prob_lower=None → falls back to bounded Kelly point estimate."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
        )
        strat = DirectionalStrategy(config=config)
        qty = strat._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=None,
            prob_upper=None,
        )
        assert qty > 0


class TestConformalIntervalIntegration:
    """Tests for conformal interval integration into Kelly sizing."""

    def test_conformal_tightens_venn_abers(self):
        """Conformal bounds should intersect with Venn-ABERS for tighter interval."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
        )
        strat_va = DirectionalStrategy(config=config)
        strat_both = DirectionalStrategy(config=config)

        # Venn-ABERS [0.62, 0.78] only
        qty_va = strat_va._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=0.62,
            prob_upper=0.78,
            full_output={"prob_lower": 0.62, "prob_upper": 0.78},
        )
        # Conformal intersects: [0.62, 0.78] ∩ [0.64, 0.76] = [0.64, 0.76]
        qty_both = strat_both._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=0.62,
            prob_upper=0.78,
            full_output={
                "prob_lower": 0.62,
                "prob_upper": 0.78,
                "conformal_lower": 0.64,
                "conformal_upper": 0.76,
            },
        )
        assert qty_va > 0
        assert qty_both > 0
        # Tighter interval → different quantity (narrower bounds)
        assert qty_both != qty_va

    def test_conformal_only_no_venn_abers(self):
        """When Venn-ABERS absent, conformal provides the Bayesian Kelly interval."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
        )
        strat_point = DirectionalStrategy(config=config)
        strat_conformal = DirectionalStrategy(config=config)

        # No intervals → bounded Kelly (point estimate)
        qty_point = strat_point._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=None,
            prob_upper=None,
            full_output={},
        )
        # Conformal only → Bayesian Kelly over [0.65, 0.75]
        qty_conformal = strat_conformal._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=None,
            prob_upper=None,
            full_output={
                "conformal_lower": 0.65,
                "conformal_upper": 0.75,
            },
        )
        assert qty_point > 0
        assert qty_conformal > 0
        # Should differ: Bayesian Kelly (interval) vs bounded Kelly (point)
        assert qty_conformal != qty_point

    def test_conformal_absent_no_change(self):
        """Without conformal intervals, behavior is unchanged."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
        )
        strat_a = DirectionalStrategy(config=config)
        strat_b = DirectionalStrategy(config=config)

        full_output = {"prob_lower": 0.65, "prob_upper": 0.75}
        qty_without = strat_a._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=0.65,
            prob_upper=0.75,
            full_output=full_output,
        )
        full_output_none = {
            "prob_lower": 0.65,
            "prob_upper": 0.75,
            "conformal_lower": None,
            "conformal_upper": None,
        }
        qty_with_none = strat_b._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=0.65,
            prob_upper=0.75,
            full_output=full_output_none,
        )
        assert qty_without == qty_with_none

    def test_non_overlapping_intervals_uses_conformal(self):
        """When Venn-ABERS and conformal don't overlap, fall back to conformal."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            use_meta_labeling=False,
            max_contracts_per_signal=1000,
        )
        strat_conformal = DirectionalStrategy(config=config)
        strat_va_only = DirectionalStrategy(config=config)

        # Conformal [0.65, 0.75] (no overlap with VA [0.50, 0.58])
        qty_conformal = strat_conformal._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=0.50,
            prob_upper=0.58,
            full_output={
                "prob_lower": 0.50,
                "prob_upper": 0.58,
                "conformal_lower": 0.65,
                "conformal_upper": 0.75,
            },
        )
        # VA only [0.50, 0.58] — less edge than conformal [0.65, 0.75]
        qty_va = strat_va_only._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=1.0,
            prob_lower=0.50,
            prob_upper=0.58,
            full_output={"prob_lower": 0.50, "prob_upper": 0.58},
        )
        assert qty_conformal > 0
        # Conformal interval [0.65, 0.75] has more edge than VA [0.50, 0.58]
        assert qty_conformal != qty_va


class TestExpiryGammaScaling:
    """Tests for expiry gamma position scaling in DirectionalStrategy."""

    def test_disabled_by_default(self):
        """Expiry scaling should be off by default."""
        cfg = DirectionalConfig()
        assert cfg.use_expiry_gamma_scaler is False

    def test_config_fields_present(self):
        """Expiry scaler config fields should exist."""
        cfg = DirectionalConfig(
            use_expiry_gamma_scaler=True,
            expiry_min_tte_hours=2.0,
            expiry_ramp_start_hours=48.0,
            expiry_min_scale=0.1,
        )
        assert cfg.use_expiry_gamma_scaler is True
        assert cfg.expiry_min_tte_hours == 2.0
        assert cfg.expiry_ramp_start_hours == 48.0
        assert cfg.expiry_min_scale == 0.1

    async def test_near_expiry_reduces_quantity(self):
        """Near-expiry contracts should have reduced quantity."""
        cfg = DirectionalConfig(
            use_expiry_gamma_scaler=True,
            expiry_min_tte_hours=1.0,
            expiry_ramp_start_hours=24.0,
            use_meta_labeling=False,
            min_edge_cents=3,
        )
        strat = DirectionalStrategy(config=cfg)

        # Mock model that returns tte_days in full_output
        mock_model = MagicMock()
        pred = MagicMock()
        pred.model_prob = 0.65
        pred.confidence = 0.8
        pred.full_output = {
            "model_prob": 0.65,
            "vol": 0.5,
            "tte_days": 0.25,  # 6 hours — well within ramp zone
        }
        mock_model.predict.return_value = pred
        strat._model = mock_model

        md = MarketData(
            contract_id="KXBTC-TEST",
            last_price_cents=50,
            yes_ask_cents=52,
            yes_bid_cents=48,
            volume_24h=100,
            open_interest=500,
        )
        ob = OrderBook(
            contract_id="KXBTC-TEST",
            yes_asks=[OrderBookLevel(price_cents=52, quantity=100)],
            yes_bids=[OrderBookLevel(price_cents=48, quantity=100)],
        )

        signals = await strat.on_market_data("KXBTC-TEST", md, ob)
        # Should still get a signal but with reduced quantity
        if signals:
            # Compare with what we'd get without expiry scaling
            cfg_no_scale = DirectionalConfig(
                use_expiry_gamma_scaler=False,
                use_meta_labeling=False,
                min_edge_cents=3,
            )
            strat_no_scale = DirectionalStrategy(config=cfg_no_scale)
            strat_no_scale._model = mock_model
            signals_no_scale = await strat_no_scale.on_market_data("KXBTC-TEST", md, ob)
            if signals_no_scale:
                assert signals[0].quantity <= signals_no_scale[0].quantity

    async def test_expired_contract_blocked(self):
        """Contract past min TTE should be blocked (quantity = 0)."""
        cfg = DirectionalConfig(
            use_expiry_gamma_scaler=True,
            expiry_min_tte_hours=1.0,
            use_meta_labeling=False,
            min_edge_cents=3,
        )
        strat = DirectionalStrategy(config=cfg)

        mock_model = MagicMock()
        pred = MagicMock()
        pred.model_prob = 0.65
        pred.confidence = 0.8
        pred.full_output = {
            "model_prob": 0.65,
            "vol": 0.5,
            "tte_days": 0.01,  # 0.24 hours — below min_tte_hours
        }
        mock_model.predict.return_value = pred
        strat._model = mock_model

        md = MarketData(
            contract_id="KXBTC-TEST",
            last_price_cents=50,
            yes_ask_cents=52,
            yes_bid_cents=48,
            volume_24h=100,
            open_interest=500,
        )
        ob = OrderBook(
            contract_id="KXBTC-TEST",
            yes_asks=[OrderBookLevel(price_cents=52, quantity=100)],
            yes_bids=[OrderBookLevel(price_cents=48, quantity=100)],
        )

        signals = await strat.on_market_data("KXBTC-TEST", md, ob)
        assert signals == []


# ============================================================
# Event calendar scaling (F4)
# ============================================================


class TestEventScaling:
    """Event-driven calendar integration: cooldown and approach boost."""

    def _make_strategy(
        self,
        event_calendar=None,
        **overrides,
    ):
        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            enable_exits=True,
            exit_edge_cents=0,
            use_event_scaling=True,
            event_cooldown_hours=2.0,
            event_approach_boost=0.2,
            event_approach_hours=4.0,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        reg = MagicMock()
        from sibyl.domains.base import ContractMetadata

        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )
        strat = DirectionalStrategy(
            config=config,
            registry=reg,
            event_calendar=event_calendar,
        )
        return strat, model

    def _md_and_ob(self):
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        return md, ob

    async def test_event_cooldown_blocks_signal(self):
        """Recent event within cooldown_hours blocks entry signal."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        # Event occurred 1 hour ago (within default 2h cooldown)
        now = datetime.now(UTC)
        past_event = Event(
            event_type=EventType.FOMC,
            scheduled_at=now - timedelta(hours=1),
        )
        cal = EventCalendar(events=[past_event])

        strat, model = self._make_strategy(event_calendar=cal)
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 0

    async def test_event_cooldown_expired_allows_signal(self):
        """Event beyond cooldown_hours allows normal signal."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        # Event occurred 3 hours ago (outside 2h cooldown)
        now = datetime.now(UTC)
        past_event = Event(
            event_type=EventType.FOMC,
            scheduled_at=now - timedelta(hours=3),
        )
        cal = EventCalendar(events=[past_event])

        strat, model = self._make_strategy(event_calendar=cal)
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        assert signals[0].side == Side.YES

    async def test_event_approach_boosts_edge(self):
        """Upcoming event within approach_hours boosts effective edge."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        # Event in 2 hours (within 4h approach window)
        now = datetime.now(UTC)
        future_event = Event(
            event_type=EventType.CPI,
            scheduled_at=now + timedelta(hours=2),
        )
        cal = EventCalendar(events=[future_event])

        strat, model = self._make_strategy(event_calendar=cal)
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        sig = signals[0]
        # Edge should be boosted above the raw 20 cents
        assert sig.edge_cents >= 20
        assert sig.metadata.get("event_type") == "cpi"
        assert sig.metadata.get("event_boost") is not None
        assert sig.metadata["event_boost"] > 1.0

    async def test_event_approach_no_effect_when_disabled(self):
        """use_event_scaling=False means no event effects even with calendar."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        now = datetime.now(UTC)
        past_event = Event(
            event_type=EventType.FOMC,
            scheduled_at=now - timedelta(hours=1),
        )
        cal = EventCalendar(events=[past_event])

        strat, model = self._make_strategy(
            event_calendar=cal,
            use_event_scaling=False,
        )
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        # With event scaling disabled, the recent event should not block
        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1

    async def test_event_type_multiplier_applied(self):
        """Per-type multiplier from event_edge_multipliers is applied."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        now = datetime.now(UTC)
        future_event = Event(
            event_type=EventType.FOMC,
            scheduled_at=now + timedelta(hours=2),
        )
        cal = EventCalendar(events=[future_event])

        # FOMC gets 1.5x multiplier on top of approach boost
        strat, model = self._make_strategy(
            event_calendar=cal,
            event_edge_multipliers={"fomc": 1.5, "cpi": 1.3},
        )
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        sig = signals[0]
        # The boost should include the FOMC type multiplier
        assert sig.metadata.get("event_boost") is not None
        boost = sig.metadata["event_boost"]
        # Without type multiplier: 1.0 + 0.2 * (1 - 2/4) = 1.10
        # With FOMC 1.5x: 1.10 * 1.5 = 1.65
        assert boost > 1.1  # Must be above base approach boost

    async def test_event_metadata_in_signal(self):
        """Signal metadata contains event-related fields."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        now = datetime.now(UTC)
        future_event = Event(
            event_type=EventType.GDP,
            scheduled_at=now + timedelta(hours=1),
        )
        cal = EventCalendar(events=[future_event])

        strat, model = self._make_strategy(event_calendar=cal)
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        meta = signals[0].metadata
        assert meta["event_type"] == "gdp"
        assert "event_hours_until" in meta
        assert "event_boost" in meta
        assert "pre_event_edge" in meta

    async def test_no_event_calendar_no_effect(self):
        """event_calendar=None means no event effects even if enabled."""
        strat, model = self._make_strategy(
            event_calendar=None,
            use_event_scaling=True,
        )
        model.predict_full.return_value = {"probability": 0.70, "confidence": 0.7}
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        # No event metadata should be present
        assert "event_type" not in signals[0].metadata
        assert "event_cooldown" not in signals[0].metadata

    async def test_event_cooldown_does_not_block_exits(self):
        """Cooldown should NOT block exit signals — exits bypass event cooldown."""
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.shared.event_engine import Event, EventCalendar, EventType

        # Event occurred 1 hour ago (within 2h cooldown)
        now = datetime.now(UTC)
        past_event = Event(
            event_type=EventType.FOMC,
            scheduled_at=now - timedelta(hours=1),
        )
        cal = EventCalendar(events=[past_event])

        strat, model = self._make_strategy(event_calendar=cal)
        # Edge reversed: model says 40% vs 50% market → should exit YES position
        model.predict_full.return_value = {"probability": 0.40, "confidence": 0.7}

        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob()

        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # Exit should fire despite event cooldown (exits happen before cooldown check)
        assert len(signals) == 1
        assert signals[0].side == Side.NO  # Selling YES = buying NO
        assert signals[0].quantity == 10


# ============================================================
# Stop-loss exit
# ============================================================


class TestStopLoss:
    """Stop-loss exit when unrealized loss exceeds stop_loss_cents."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            enable_exits=True,
            exit_edge_cents=0,
            stop_loss_cents=8,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        reg = MagicMock()
        from sibyl.domains.base import ContractMetadata

        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )
        return DirectionalStrategy(config=config, registry=reg), model

    def _md_and_ob(self, market_price: int = 50):
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=market_price,
            yes_bid_cents=market_price - 1,
            yes_ask_cents=market_price + 1,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=market_price - 1, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=market_price + 1, quantity=50)],
        )
        return md, ob

    async def test_stop_loss_triggers_exit_yes_position(self):
        """YES position losing > stop_loss_cents triggers exit with metadata."""
        strat, model = self._make_strategy(stop_loss_cents=8)
        # Model still agrees with position direction (edge > 0), but price has dropped
        # Entry at 60, market now at 50 → loss = 10 > 8 → stop-loss triggers
        model.predict_full.return_value = {"probability": 0.55, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=60,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO  # Selling YES = buying NO
        assert sig.quantity == 10
        assert sig.metadata["stop_loss"] is True
        assert sig.metadata["loss_cents"] == 10

    async def test_stop_loss_triggers_exit_no_position(self):
        """NO position losing > stop_loss_cents triggers exit."""
        strat, model = self._make_strategy(stop_loss_cents=8)
        # NO position entry at 40 (100-60), market YES now at 70 → NO price = 30
        # Loss = 40 - 30 = 10 > 8 → stop-loss triggers
        # Model says 65% (edge positive, so normal edge-exit won't fire for NO holder)
        model.predict_full.return_value = {"probability": 0.35, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.NO,
            quantity=10,
            avg_entry_cents=40,
        )
        md, ob = self._md_and_ob(market_price=70)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES  # Selling NO = buying YES
        assert sig.quantity == 10
        assert sig.metadata["stop_loss"] is True
        assert sig.metadata["loss_cents"] == 10

    async def test_stop_loss_disabled_by_default(self):
        """stop_loss_cents=0 means no stop-loss check (huge loss doesn't trigger)."""
        strat, model = self._make_strategy(stop_loss_cents=0)
        # Entry at 80, market now at 50 → loss = 30, but stop-loss disabled
        # Edge = 55 - 50 = 5 ≥ exit_edge_cents=0, so no edge-based exit either
        model.predict_full.return_value = {"probability": 0.55, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=80,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # No stop-loss exit; may or may not generate entry depending on edge
        # The key assertion: no signal has stop_loss metadata
        for sig in signals:
            assert sig.metadata.get("stop_loss") is not True

    async def test_stop_loss_within_threshold_no_exit(self):
        """Loss within threshold does NOT trigger stop-loss."""
        strat, model = self._make_strategy(stop_loss_cents=8)
        # Entry at 55, market at 50 → loss = 5, which is < 8 threshold
        # Edge = 55 - 50 = 5 ≥ exit_edge_cents=0, so no edge-based exit either
        model.predict_full.return_value = {"probability": 0.55, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=55,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # No stop-loss exit
        for sig in signals:
            assert sig.metadata.get("stop_loss") is not True

    async def test_stop_loss_no_avg_entry_no_exit(self):
        """If avg_entry_cents is 0, stop-loss is skipped."""
        strat, model = self._make_strategy(stop_loss_cents=8)
        # avg_entry_cents=0 (unknown entry price) → stop-loss should skip
        model.predict_full.return_value = {"probability": 0.55, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=0,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # No stop-loss exit
        for sig in signals:
            assert sig.metadata.get("stop_loss") is not True


# ============================================================
# Partial exits (graduated position scaling)
# ============================================================


class TestPartialExits:
    """Partial exit when edge erodes below partial threshold but above full exit."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            enable_exits=True,
            exit_edge_cents=0,
            partial_exit_enabled=True,
            partial_exit_edge_cents=5,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        reg = MagicMock()
        from sibyl.domains.base import ContractMetadata

        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )
        return DirectionalStrategy(config=config, registry=reg), model

    def _md_and_ob(self, market_price: int = 50):
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=market_price,
            yes_bid_cents=market_price - 1,
            yes_ask_cents=market_price + 1,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=market_price - 1, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=market_price + 1, quantity=50)],
        )
        return md, ob

    async def test_partial_exit_fires_in_edge_zone(self):
        """YES position with edge between partial (5) and full (0) exits 50%."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            partial_exit_edge_cents=5,
        )
        # Model says 53% → edge = 53 - 50 = 3, which is > 0 (no full exit)
        # but <= 5 (partial exit fires)
        model.predict_full.return_value = {"probability": 0.53, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO  # Selling YES = buying NO
        assert sig.quantity == 5  # 50% of 10
        assert sig.metadata["partial_exit"] is True
        assert sig.metadata["partial_qty"] == 5
        assert sig.metadata["remaining_qty"] == 5

    async def test_partial_exit_no_position(self):
        """NO position in the partial zone exits 50%."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            partial_exit_edge_cents=5,
        )
        # We hold NO. Model says 47% → edge = 47 - 50 = -3
        # Inverted (relevant) edge for NO = -(-3) = 3, which is > 0 but <= 5
        model.predict_full.return_value = {"probability": 0.47, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.NO,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES  # Selling NO = buying YES
        assert sig.quantity == 5  # 50% of 10
        assert sig.metadata["partial_exit"] is True

    async def test_partial_exit_disabled_no_effect(self):
        """partial_exit_enabled=False means no partial exit."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            partial_exit_enabled=False,
            partial_exit_edge_cents=5,
        )
        # Edge of 3 is in the partial zone but feature is disabled
        model.predict_full.return_value = {"probability": 0.53, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # No partial exit signal — edge is still positive so no full exit either
        for sig in signals:
            assert sig.metadata.get("partial_exit") is not True

    async def test_partial_exit_only_fires_once(self):
        """Same contract can only trigger partial exit once."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            partial_exit_edge_cents=5,
        )
        model.predict_full.return_value = {"probability": 0.53, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50)

        # First call: partial exit fires
        signals1 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals1) == 1
        assert signals1[0].metadata.get("partial_exit") is True

        # Second call with same conditions: partial exit does NOT fire again
        # (Simulate that 5 were sold, now holding 5)
        pos2 = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=5,
            avg_entry_cents=50,
        )
        signals2 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos2],
        )
        # No partial exit; edge is still positive so no full exit either
        for sig in signals2:
            assert sig.metadata.get("partial_exit") is not True

    async def test_partial_exit_cleared_on_full_exit(self):
        """After a full exit, the contract is eligible for partial exit again."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            partial_exit_edge_cents=5,
        )
        # First: trigger partial exit (edge=3, in zone 0..5)
        model.predict_full.return_value = {"probability": 0.53, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals1 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals1) == 1
        assert signals1[0].metadata.get("partial_exit") is True
        assert "KXBTC-260220-T95000" in strat._partial_exits

        # Second: trigger full exit (edge drops to 0)
        model.predict_full.return_value = {"probability": 0.50, "confidence": 0.7}
        strat._prediction_cache.clear()  # Clear cache so new mock value is used
        pos2 = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=5,
            avg_entry_cents=50,
        )
        signals2 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos2],
        )
        assert len(signals2) == 1
        assert signals2[0].metadata.get("partial_exit") is not True
        # Partial tracking should be cleared
        assert "KXBTC-260220-T95000" not in strat._partial_exits

        # Third: re-enter and trigger partial exit again
        model.predict_full.return_value = {"probability": 0.53, "confidence": 0.7}
        strat._prediction_cache.clear()  # Clear cache so new mock value is used
        pos3 = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        signals3 = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos3],
        )
        assert len(signals3) == 1
        assert signals3[0].metadata.get("partial_exit") is True

    async def test_partial_exit_single_contract_no_split(self):
        """Position of quantity=1 does NOT partial exit (can't split 1 contract)."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            partial_exit_edge_cents=5,
        )
        model.predict_full.return_value = {"probability": 0.53, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=1,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # No partial exit for quantity=1
        for sig in signals:
            assert sig.metadata.get("partial_exit") is not True


# ============================================================
# Dynamic exit thresholds (time-decay exits)
# ============================================================


class TestDynamicExitThresholds:
    """Dynamic exit threshold ramps up near contract expiry."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            enable_exits=True,
            exit_edge_cents=0,
            dynamic_exit_enabled=True,
            dynamic_exit_ramp_hours=24.0,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        reg = MagicMock()
        from sibyl.domains.base import ContractMetadata

        reg.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        model = MagicMock()
        reg.get_model_for_contract.return_value = model
        reg.get_plugin.return_value = MagicMock(
            get_prediction_context=MagicMock(return_value={}),
        )
        return DirectionalStrategy(config=config, registry=reg), model

    def _md_and_ob(self, market_price: int = 50, expiration=None):
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=market_price,
            yes_bid_cents=market_price - 1,
            yes_ask_cents=market_price + 1,
            volume_24h=100,
            open_interest=0,
            expiration=expiration,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=market_price - 1, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=market_price + 1, quantity=50)],
        )
        return md, ob

    async def test_dynamic_exit_raises_threshold_near_expiry(self):
        """Within ramp window (12h left of 24h), exit threshold increases.

        exit_edge_cents=0, min_edge_cents=5, 12h left → ramp_pct=0.5
        threshold = 0 + round((5 - 0) * 0.5) = 2
        YES position with edge=2 (at threshold) → triggers full exit.
        """

        strat, model = self._make_strategy(
            exit_edge_cents=0,
            min_edge_cents=5,
            dynamic_exit_enabled=True,
            dynamic_exit_ramp_hours=24.0,
        )
        # Model 52%, market 50 → edge = 2. With dynamic threshold of ~2, exit fires.
        model.predict_full.return_value = {"probability": 0.52, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        expiry = datetime.now(UTC) + timedelta(hours=12)
        md, ob = self._md_and_ob(market_price=50, expiration=expiry)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO  # Selling YES
        assert sig.quantity == 10

    async def test_dynamic_exit_no_effect_far_from_expiry(self):
        """Beyond ramp window (48h to expiry, ramp=24h), normal exit_edge_cents applies.

        exit_edge_cents=0, 48h left → threshold stays at 0.
        YES position with edge=2 should NOT trigger exit.
        """

        strat, model = self._make_strategy(
            exit_edge_cents=0,
            min_edge_cents=5,
            dynamic_exit_enabled=True,
            dynamic_exit_ramp_hours=24.0,
        )
        model.predict_full.return_value = {"probability": 0.52, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        expiry = datetime.now(UTC) + timedelta(hours=48)
        md, ob = self._md_and_ob(market_price=50, expiration=expiry)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        # Edge=2 > exit_edge_cents=0, no exit. May produce entry (but unlikely
        # since edge=2 < min_edge=5). No exit signal either way.
        for sig in signals:
            # Ensure no exit signal was generated (exit would be Side.NO for YES position)
            if sig.side == Side.NO and sig.quantity == 10:
                pytest.fail("Should not exit far from expiry with edge=2")

    async def test_dynamic_exit_disabled_uses_static(self):
        """dynamic_exit_enabled=False uses static exit_edge_cents threshold."""

        strat, model = self._make_strategy(
            exit_edge_cents=0,
            min_edge_cents=5,
            dynamic_exit_enabled=False,
            dynamic_exit_ramp_hours=24.0,
        )
        # Edge=2, even though 12h from expiry, should NOT exit because
        # dynamic exit is disabled and static threshold is 0
        model.predict_full.return_value = {"probability": 0.52, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        expiry = datetime.now(UTC) + timedelta(hours=12)
        md, ob = self._md_and_ob(market_price=50, expiration=expiry)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        for sig in signals:
            if sig.side == Side.NO and sig.quantity == 10:
                pytest.fail("Should not exit with dynamic exit disabled and edge=2 > 0")

    async def test_dynamic_exit_no_expiration_uses_static(self):
        """MarketData with no expiration uses static exit_edge_cents."""
        strat, model = self._make_strategy(
            exit_edge_cents=0,
            min_edge_cents=5,
            dynamic_exit_enabled=True,
            dynamic_exit_ramp_hours=24.0,
        )
        # Edge=2, no expiration → static threshold (0), no exit
        model.predict_full.return_value = {"probability": 0.52, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        md, ob = self._md_and_ob(market_price=50, expiration=None)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        for sig in signals:
            if sig.side == Side.NO and sig.quantity == 10:
                pytest.fail("Should not exit with no expiration and edge=2 > 0")

    async def test_dynamic_exit_at_zero_hours_uses_max(self):
        """At T=0 (past expiry), threshold equals min_edge_cents (maximum urgency).

        exit_edge_cents=0, min_edge_cents=5, hours_left<=0 → threshold=5.
        YES position with edge=4 (< 5) → triggers exit.
        """

        strat, model = self._make_strategy(
            exit_edge_cents=0,
            min_edge_cents=5,
            dynamic_exit_enabled=True,
            dynamic_exit_ramp_hours=24.0,
        )
        # Model 54%, market 50 → edge = 4, which is < min_edge_cents=5
        model.predict_full.return_value = {"probability": 0.54, "confidence": 0.7}
        pos = Position(
            contract_id="KXBTC-260220-T95000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        # Expiry in the past
        expiry = datetime.now(UTC) - timedelta(minutes=5)
        md, ob = self._md_and_ob(market_price=50, expiration=expiry)
        signals = await strat.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
            positions=[pos],
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO  # Selling YES
        assert sig.quantity == 10


# ============================================================
# Sentiment contra-signal filter (G9)
# ============================================================


class TestSentimentFilter:
    """Tests for sentiment contra-signal filter in DirectionalStrategy."""

    def _make_strategy(self, **overrides):
        """Create a DirectionalStrategy with a mock registry, sentiment enabled."""
        from sibyl.domains.base import ContractMetadata

        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="binary",
            raw_id="KXBTC-260220-T95000",
            extra={"asset": "BTC"},
        )
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.70,
            "confidence": 0.8,
            "asset": "BTC",
        }
        registry.get_model_for_contract.return_value = model
        registry.get_plugin.return_value = None

        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            use_sentiment_filter=True,
            sentiment_contra_scale=0.5,
            maker_enabled=False,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        strategy = DirectionalStrategy(config=config, registry=registry)
        return strategy, registry

    def _md_and_ob(self, market_price: int = 50):
        """Create MarketData + OrderBook at a given price."""
        md = MarketData(
            contract_id="KXBTC-260220-T95000",
            last_price_cents=market_price,
            yes_bid_cents=market_price - 1,
            yes_ask_cents=market_price + 1,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXBTC-260220-T95000",
            yes_bids=[OrderBookLevel(price_cents=market_price - 1, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=market_price + 1, quantity=50)],
        )
        return md, ob

    async def test_sentiment_filter_disabled_no_effect(self):
        """When use_sentiment_filter=False, no sentiment scaling applied."""
        strategy, registry = self._make_strategy(use_sentiment_filter=False)
        md, ob = self._md_and_ob(market_price=50)

        # Model 70%, market 50% -> 20 cent edge -> YES signal
        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        # No sentiment_scale in metadata
        assert "sentiment_scale" not in signals[0].metadata

    async def test_sentiment_contra_scales_kelly(self):
        """Bearish sentiment + YES signal -> quantity scaled down by contra_scale."""
        strategy, registry = self._make_strategy(sentiment_contra_scale=0.5)

        # Inject a mock sentiment fetcher that returns bearish sentiment
        from sibyl.domains.crypto.data.sentiment_fetcher import SentimentSnapshot

        mock_fetcher = MagicMock()
        mock_fetcher.fetch.return_value = SentimentSnapshot(
            social_volume=0.5,
            reddit_subscribers=5000,
            reddit_active_users=10,  # Low activity -> bearish
            twitter_followers=50000,
            reddit_engagement_ratio=-0.5,  # Bearish
        )
        strategy._sentiment_fetcher = mock_fetcher

        md, ob = self._md_and_ob(market_price=50)

        # First call WITHOUT sentiment to get baseline quantity
        strategy_baseline, _ = self._make_strategy(use_sentiment_filter=False)
        baseline_signals = await strategy_baseline.on_market_data(
            "KXBTC-260220-T95000",
            md,
            ob,
        )
        assert len(baseline_signals) == 1
        baseline_qty = baseline_signals[0].quantity

        # Now call WITH sentiment contra-filter
        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES  # Model says YES (70% > 50%)

        # Quantity should be scaled down (approx baseline * 0.5, rounded)
        expected_qty = max(1, round(baseline_qty * 0.5))
        assert sig.quantity == expected_qty
        assert sig.metadata["sentiment_scale"] == 0.5

    async def test_sentiment_agrees_no_scaling(self):
        """Bullish sentiment + YES signal -> no quantity scaling (1.0x)."""
        strategy, registry = self._make_strategy(sentiment_contra_scale=0.5)

        from sibyl.domains.crypto.data.sentiment_fetcher import SentimentSnapshot

        mock_fetcher = MagicMock()
        mock_fetcher.fetch.return_value = SentimentSnapshot(
            social_volume=0.5,
            reddit_subscribers=1000,
            reddit_active_users=100,  # High activity
            twitter_followers=50000,
            reddit_engagement_ratio=0.7,  # Bullish
        )
        strategy._sentiment_fetcher = mock_fetcher

        md, ob = self._md_and_ob(market_price=50)
        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES
        assert sig.metadata["sentiment_scale"] == 1.0
        # No pre_sentiment_qty because no scaling happened
        assert "pre_sentiment_qty" not in sig.metadata

    async def test_sentiment_default_snapshot_no_penalty(self):
        """Default (all-zeros) sentiment snapshot -> no scaling."""
        strategy, registry = self._make_strategy(sentiment_contra_scale=0.5)

        from sibyl.domains.crypto.data.sentiment_fetcher import SentimentSnapshot

        mock_fetcher = MagicMock()
        mock_fetcher.fetch.return_value = SentimentSnapshot()  # All defaults
        strategy._sentiment_fetcher = mock_fetcher

        md, ob = self._md_and_ob(market_price=50)
        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        assert signals[0].metadata["sentiment_scale"] == 1.0

    async def test_sentiment_neutral_no_penalty(self):
        """Neutral sentiment (reddit_engagement_ratio=0.0) -> no scaling."""
        strategy, registry = self._make_strategy(sentiment_contra_scale=0.5)

        from sibyl.domains.crypto.data.sentiment_fetcher import SentimentSnapshot

        mock_fetcher = MagicMock()
        mock_fetcher.fetch.return_value = SentimentSnapshot(
            social_volume=0.5,
            reddit_subscribers=5000,
            reddit_active_users=100,
            twitter_followers=50000,
            reddit_engagement_ratio=0.0,  # Neutral
        )
        strategy._sentiment_fetcher = mock_fetcher

        md, ob = self._md_and_ob(market_price=50)
        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        assert signals[0].metadata["sentiment_scale"] == 1.0

    async def test_sentiment_cached_per_cycle(self):
        """Sentiment is fetched once per asset per cycle, not per contract."""
        strategy, registry = self._make_strategy(sentiment_contra_scale=0.5)

        from sibyl.domains.crypto.data.sentiment_fetcher import SentimentSnapshot

        mock_fetcher = MagicMock()
        mock_fetcher.fetch.return_value = SentimentSnapshot(
            social_volume=0.5,
            reddit_engagement_ratio=0.3,
            reddit_subscribers=1000,
            reddit_active_users=50,
        )
        strategy._sentiment_fetcher = mock_fetcher

        md, ob = self._md_and_ob(market_price=50)
        await strategy.on_market_data("KXBTC-260220-T95000", md, ob)

        # Clear cooldown for second call
        strategy._last_signal_time.clear()
        strategy._prediction_cache.clear()

        await strategy.on_market_data("KXBTC-260220-T95000", md, ob)

        # Should have fetched only once (cached for the cycle)
        assert mock_fetcher.fetch.call_count == 1

    async def test_sentiment_cache_cleared_on_cycle_start(self):
        """on_cycle_start clears the sentiment cache."""
        strategy, _ = self._make_strategy()
        strategy._sentiment_cache["BTC"] = "cached_value"
        await strategy.on_cycle_start()
        assert len(strategy._sentiment_cache) == 0

    async def test_no_side_contra_with_bullish_sentiment(self):
        """Bullish sentiment + NO signal -> scales down (contra)."""
        strategy, registry = self._make_strategy(sentiment_contra_scale=0.5)

        # Model says price should be 30% -> market at 50% -> 20 cent NO edge
        registry.get_model_for_contract.return_value.predict_full.return_value = {
            "probability": 0.30,
            "confidence": 0.8,
            "asset": "BTC",
        }

        from sibyl.domains.crypto.data.sentiment_fetcher import SentimentSnapshot

        mock_fetcher = MagicMock()
        mock_fetcher.fetch.return_value = SentimentSnapshot(
            social_volume=0.5,
            reddit_subscribers=1000,
            reddit_active_users=100,
            twitter_followers=50000,
            reddit_engagement_ratio=0.7,  # Bullish -> contradicts NO signal
        )
        strategy._sentiment_fetcher = mock_fetcher

        md, ob = self._md_and_ob(market_price=50)
        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 1
        assert signals[0].side == Side.NO
        assert signals[0].metadata["sentiment_scale"] == 0.5


# ============================================================
# Position-aware group Kelly seeding (risk audit fix)
# ============================================================


class TestGroupKellySeeding:
    """on_cycle_start seeds _group_kelly_used from existing positions."""

    def _make_strategy(self, **overrides):
        defaults = dict(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
            group_kelly_cap=0.15,
            portfolio_kelly_cap=0.25,
            cross_group_correlation=0.7,
            max_contracts_per_signal=500,
        )
        defaults.update(overrides)
        registry = MagicMock()
        registry.parse_contract.return_value = MagicMock(
            domain="crypto",
            extra={"asset": "BTC"},
        )
        config = DirectionalConfig(**defaults)
        return DirectionalStrategy(config=config, registry=registry), registry

    async def test_existing_btc_position_seeds_group(self):
        """Existing BTC position seeds _group_kelly_used['BTC']."""
        strategy, _ = self._make_strategy()
        positions = [
            Position(
                contract_id="KXBTC-ABOVE-90000",
                side=Side.YES,
                quantity=100,
                avg_entry_cents=50,
            ),
        ]
        await strategy.on_cycle_start(positions=positions)
        # 100 * 50 = 5000¢ / 100_000 bankroll = 0.05
        assert abs(strategy._group_kelly_used.get("BTC", 0) - 0.05) < 1e-6

    async def test_no_positions_empty_dict(self):
        """No positions = empty group_kelly_used (backward compat)."""
        strategy, _ = self._make_strategy()
        await strategy.on_cycle_start(positions=None)
        assert strategy._group_kelly_used == {}

    async def test_multiple_groups_seed_independently(self):
        """Positions in different groups seed independently."""
        strategy, registry = self._make_strategy()

        def mock_parse(contract_id):
            if "BTC" in contract_id:
                return MagicMock(domain="crypto", extra={"asset": "BTC"})
            if "ETH" in contract_id:
                return MagicMock(domain="crypto", extra={"asset": "ETH"})
            return None

        registry.parse_contract.side_effect = mock_parse

        positions = [
            Position("KXBTC-A", Side.YES, quantity=100, avg_entry_cents=50),
            Position("KXETH-A", Side.YES, quantity=50, avg_entry_cents=40),
        ]
        await strategy.on_cycle_start(positions=positions)
        assert abs(strategy._group_kelly_used["BTC"] - 0.05) < 1e-6  # 5000/100000
        assert abs(strategy._group_kelly_used["ETH"] - 0.02) < 1e-6  # 2000/100000

    async def test_seeded_positions_reduce_kelly_budget(self):
        """After seeding, new signals get reduced Kelly budget."""
        strategy, _ = self._make_strategy(group_kelly_cap=0.10)
        # Seed: 8000¢ / 100_000 = 0.08 used out of 0.10 cap
        positions = [
            Position("KXBTC-A", Side.YES, quantity=160, avg_entry_cents=50),
        ]
        await strategy.on_cycle_start(positions=positions)
        # Only 0.02 remaining in group budget
        qty = strategy._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        # Should be much smaller than without seeding (full 0.10 budget)
        strategy2, _ = self._make_strategy(group_kelly_cap=0.10)
        qty_full = strategy2._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            group="BTC",
        )
        assert qty < qty_full


class TestUpdateBankroll:
    """Tests for dynamic bankroll propagation from LiveTrader."""

    def test_update_bankroll_changes_sizing(self):
        """Kelly sizing should use updated bankroll, not initial config value."""
        config = DirectionalConfig(
            bankroll_cents=10_000,
            kelly_fraction_cap=0.25,
            max_contracts_per_signal=1000,
            use_meta_labeling=False,
        )
        strat = DirectionalStrategy(config=config)

        qty_before = strat._compute_quantity(
            model_prob=0.70,
            price_cents=55,
            meta_prob=1.0,
        )

        # Simulate account growing to $200
        strat.update_bankroll(20_000)
        qty_after = strat._compute_quantity(
            model_prob=0.70,
            price_cents=55,
            meta_prob=1.0,
        )

        # Doubled bankroll should roughly double quantity
        assert qty_after > qty_before
        # Original config unchanged
        assert strat._config.bankroll_cents == 10_000

    def test_update_bankroll_ignores_zero(self):
        """Zero equity should not update bankroll (guard against bad data)."""
        config = DirectionalConfig(bankroll_cents=100_000)
        strat = DirectionalStrategy(config=config)
        strat.update_bankroll(0)
        assert strat._live_bankroll_cents == 100_000

    def test_update_bankroll_ignores_negative(self):
        """Negative equity should not update bankroll."""
        config = DirectionalConfig(bankroll_cents=100_000)
        strat = DirectionalStrategy(config=config)
        strat.update_bankroll(-5000)
        assert strat._live_bankroll_cents == 100_000

    @pytest.mark.asyncio
    async def test_on_cycle_start_uses_live_bankroll(self):
        """Position seeding in on_cycle_start should use live bankroll."""
        config = DirectionalConfig(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            group_kelly_cap=0.15,
            use_meta_labeling=False,
        )
        strat = DirectionalStrategy(config=config)

        # Update bankroll to $2,000
        strat.update_bankroll(200_000)

        from sibyl.markets.base import Position, Side

        pos = Position(
            contract_id="BTC-TEST",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=50,
        )
        # Patch _get_correlation_group to return a group
        strat._get_correlation_group = lambda cid: "BTC"  # type: ignore[assignment]
        await strat.on_cycle_start(positions=[pos])

        # Seeded fraction = (10 * 50) / 200_000 = 0.0025
        assert abs(strat._group_kelly_used.get("BTC", 0) - 0.0025) < 0.001

    def test_base_strategy_update_bankroll_noop(self):
        """Base TradingStrategy.update_bankroll() should be a no-op."""
        from sibyl.trading.strategy import TradingStrategy

        class DummyStrategy(TradingStrategy):
            @property
            def name(self) -> str:
                return "dummy"

            async def on_market_data(
                self, contract_id, market_data, orderbook=None, positions=None
            ):
                return []

        strat = DummyStrategy()
        # Should not raise
        strat.update_bankroll(200_000)


# ============================================================
# Price-Bucket Edge Refinement (7-bucket system, 11K-match empirical)
# ============================================================


class TestPriceBucketEdge:
    """Tests for the 7-bucket price regime edge multipliers (Burgi + empirical)."""

    def _make_strategy(self, buckets=None, **overrides):
        """Create a DirectionalStrategy with configurable price buckets."""
        config = DirectionalConfig(
            min_edge_cents=5,
            price_bucket_edges=buckets
            if buckets is not None
            else {
                "0-5": 4.0,
                "5-15": 2.2,
                "15-30": 1.4,
                "30-70": 1.0,
                "70-85": 0.6,
                "85-95": 0.8,
                "95-100": 1.5,
            },
            **overrides,
        )
        return DirectionalStrategy(config=config)

    def test_extreme_longshot_bucket(self):
        """Prices 0-5¢ get 4.0x multiplier (~65% loss rate)."""
        strat = self._make_strategy()
        # 5 * 4.0 = 20
        assert strat._compute_effective_min_edge(3) == 20

    def test_longshot_bucket(self):
        """Prices 5-15¢ get 2.2x multiplier."""
        strat = self._make_strategy()
        # 5 * 2.2 = 11
        assert strat._compute_effective_min_edge(8) == 11

    def test_low_mid_bucket(self):
        """Prices 15-30¢ get 1.4x multiplier."""
        strat = self._make_strategy()
        # 5 * 1.4 = 7
        assert strat._compute_effective_min_edge(20) == 7

    def test_mid_range_bucket(self):
        """Prices 30-70¢ get 1.0x (no adjustment)."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(50) == 5

    def test_favorite_bucket(self):
        """Prices 70-85¢ get 0.6x multiplier."""
        strat = self._make_strategy()
        # 5 * 0.6 = 3
        assert strat._compute_effective_min_edge(80) == 3

    def test_strong_favorite_bucket(self):
        """Prices 85-95¢ get 0.8x multiplier."""
        strat = self._make_strategy()
        # 5 * 0.8 = 4
        assert strat._compute_effective_min_edge(90) == 4

    def test_near_certainty_bucket(self):
        """Prices 95-100¢ get 1.5x multiplier."""
        strat = self._make_strategy()
        # 5 * 1.5 = 8 (rounded from 7.5)
        assert strat._compute_effective_min_edge(97) == 8

    def test_boundary_at_100(self):
        """Price of exactly 100¢ falls into the 95-100 bucket."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(100) == 8

    def test_boundary_at_0(self):
        """Price of 0¢ falls into the 0-5 bucket."""
        strat = self._make_strategy()
        assert strat._compute_effective_min_edge(0) == 20

    @pytest.mark.parametrize(
        "price,expected_mult",
        [
            (2, 4.0),  # 0-5
            (5, 2.2),  # 5-15 (boundary)
            (14, 2.2),  # 5-15
            (15, 1.4),  # 15-30 (boundary)
            (29, 1.4),  # 15-30
            (30, 1.0),  # 30-70 (boundary)
            (69, 1.0),  # 30-70
            (70, 0.6),  # 70-85 (boundary)
            (84, 0.6),  # 70-85
            (85, 0.8),  # 85-95 (boundary)
            (94, 0.8),  # 85-95
            (95, 1.5),  # 95-100 (boundary)
            (99, 1.5),  # 95-100
        ],
    )
    def test_all_bucket_boundaries(self, price, expected_mult):
        """Parametrized test across all 7 bucket boundaries."""
        strat = self._make_strategy()
        expected = max(1, round(5 * expected_mult))
        assert strat._compute_effective_min_edge(price) == expected

    def test_legacy_fallback_when_buckets_empty(self):
        """Empty price_bucket_edges falls back to 2-threshold system."""
        strat = self._make_strategy(
            buckets={},
            longshot_threshold_cents=15,
            longshot_edge_multiplier=2.0,
            favorite_threshold_cents=85,
            favorite_edge_multiplier=0.6,
        )
        # Longshot fallback: 5 * 2.0 = 10
        assert strat._compute_effective_min_edge(10) == 10
        # Favorite fallback: 5 * 0.6 = 3
        assert strat._compute_effective_min_edge(90) == 3

    def test_domain_override_takes_priority(self):
        """Per-domain bucket overrides replace default buckets."""
        crypto_buckets = {
            "0-10": 3.5,
            "10-30": 1.5,
            "30-70": 1.0,
            "70-90": 0.7,
            "90-100": 1.3,
        }
        strat = self._make_strategy(
            domain_price_bucket_overrides={"crypto": crypto_buckets},
        )
        # Without domain: uses default 0-5 bucket → 4.0x → 20
        assert strat._compute_effective_min_edge(3) == 20
        # With crypto domain: uses override 0-10 bucket → 3.5x → 18 (rounded from 17.5)
        assert strat._compute_effective_min_edge(3, domain="crypto") == 18
        # With unknown domain: falls back to default
        assert strat._compute_effective_min_edge(3, domain="politics") == 20

    def test_domain_override_mid_range(self):
        """Domain overrides correctly apply in mid-range buckets."""
        nfl_buckets = {
            "0-20": 2.0,
            "20-80": 1.0,
            "80-100": 0.5,
        }
        strat = self._make_strategy(
            domain_price_bucket_overrides={"nfl": nfl_buckets},
        )
        # NFL domain: 50¢ → 20-80 bucket → 1.0x → 5
        assert strat._compute_effective_min_edge(50, domain="nfl") == 5
        # NFL domain: 85¢ → 80-100 bucket → 0.5x → 3 (rounded from 2.5)
        assert strat._compute_effective_min_edge(85, domain="nfl") == 2


# ==============================================================
# Weather NWP consensus Kelly scaling (Phase 2B)
# ==============================================================


class TestWeatherConsensusScaling:
    """Tests for weather NWP consensus Kelly scaling in _compute_quantity."""

    def _make_strategy(self, **overrides):
        from sibyl.domains.base import ContractMetadata

        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.70,
            "confidence": 0.8,
            "nwp_disagreement_f": overrides.pop("nwp_disagreement_f", None),
        }
        registry.get_model_for_contract.return_value = model
        registry.get_plugin.return_value = None

        defaults = dict(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            use_weather_consensus=True,
            weather_consensus_scale=1.5,
            weather_disagreement_scale=0.5,
            weather_consensus_threshold_f=2.0,
            weather_disagreement_threshold_f=5.0,
            maker_enabled=False,
        )
        defaults.update(overrides)
        config = DirectionalConfig(**defaults)
        strategy = DirectionalStrategy(config=config, registry=registry)
        return strategy, registry, model

    def _md_and_ob(self, market_price: int = 50):
        md = MarketData(
            contract_id="KXHIGH-26JAN15-CHI-T35",
            last_price_cents=market_price,
            yes_bid_cents=market_price - 1,
            yes_ask_cents=market_price + 1,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXHIGH-26JAN15-CHI-T35",
            yes_bids=[OrderBookLevel(price_cents=market_price - 1, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=market_price + 1, quantity=50)],
        )
        return md, ob

    async def test_consensus_boosts_quantity(self):
        """When NWP models agree (<2F), Kelly is boosted by 1.5x."""
        strategy, _, model = self._make_strategy(nwp_disagreement_f=1.0)
        md, ob = self._md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        boosted_qty = signals[0].quantity

        # Baseline without consensus
        strategy_base, _, model_base = self._make_strategy(
            use_weather_consensus=False,
            nwp_disagreement_f=1.0,
        )
        base_signals = await strategy_base.on_market_data(
            "KXHIGH-26JAN15-CHI-T35",
            md,
            ob,
        )
        assert len(base_signals) == 1
        base_qty = base_signals[0].quantity

        # Boosted quantity should be larger (1.5x Kelly -> larger position)
        assert boosted_qty >= base_qty

    async def test_disagreement_reduces_quantity(self):
        """When NWP models disagree (>5F), Kelly is reduced by 0.5x."""
        strategy, _, model = self._make_strategy(nwp_disagreement_f=6.0)
        md, ob = self._md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        reduced_qty = signals[0].quantity

        # Baseline without consensus
        strategy_base, _, _ = self._make_strategy(
            use_weather_consensus=False,
            nwp_disagreement_f=6.0,
        )
        base_signals = await strategy_base.on_market_data(
            "KXHIGH-26JAN15-CHI-T35",
            md,
            ob,
        )
        assert len(base_signals) == 1
        base_qty = base_signals[0].quantity

        # Reduced quantity should be smaller (0.5x Kelly -> smaller position)
        assert reduced_qty <= base_qty

    async def test_moderate_disagreement_no_scaling(self):
        """Disagreement between thresholds (2-5F) → no scaling."""
        strategy, _, _ = self._make_strategy(nwp_disagreement_f=3.5)
        md, ob = self._md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        mid_qty = signals[0].quantity

        strategy_base, _, _ = self._make_strategy(
            use_weather_consensus=False,
            nwp_disagreement_f=3.5,
        )
        base_signals = await strategy_base.on_market_data(
            "KXHIGH-26JAN15-CHI-T35",
            md,
            ob,
        )
        assert len(base_signals) == 1
        base_qty = base_signals[0].quantity

        # Same quantity since 3.5F is in the neutral zone
        assert mid_qty == base_qty

    async def test_no_disagreement_data_no_scaling(self):
        """When nwp_disagreement_f is None, no scaling applied."""
        strategy, _, _ = self._make_strategy(nwp_disagreement_f=None)
        md, ob = self._md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1

        strategy_base, _, _ = self._make_strategy(
            use_weather_consensus=False,
            nwp_disagreement_f=None,
        )
        base_signals = await strategy_base.on_market_data(
            "KXHIGH-26JAN15-CHI-T35",
            md,
            ob,
        )
        assert len(base_signals) == 1
        assert signals[0].quantity == base_signals[0].quantity

    async def test_disabled_flag_no_effect(self):
        """When use_weather_consensus=False, consensus data is ignored."""
        strategy, _, _ = self._make_strategy(
            use_weather_consensus=False,
            nwp_disagreement_f=1.0,
        )
        md, ob = self._md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        # No consensus scaling metadata should appear
        # (We just verify the strategy ran without error)


class TestDirectionalDriftDeLever:
    """roadmap B2: feature drift (drift_scale in full_output) de-levers Kelly via
    a reduction in the Baker-McHale effective sample size (n_eff /= scale^2).
    drift_scale=1.0 (or absent) must be an exact no-op. The cap is raised to
    0.99 here so the shrinkage shows in the final size rather than being masked
    by the quarter-Kelly cap."""

    @staticmethod
    def _qty(drift_scale: float | None) -> int:
        # Fresh strategy per call — _compute_quantity touches group/portfolio
        # Kelly budgets, so isolate each sizing decision.
        cfg = DirectionalConfig(
            min_edge_cents=1,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.99,
            max_contracts_per_signal=1_000_000,
        )
        strat = DirectionalStrategy(config=cfg, model=_mock_model())
        # Narrow interval → high n_eff so the no-drift bet is well-sized and the
        # drift shrinkage is observable rather than already floored to zero.
        full_output: dict = {"prob_lower": 0.68, "prob_upper": 0.72}
        if drift_scale is not None:
            full_output["drift_scale"] = drift_scale
        return strat._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=0.70,
            prob_lower=0.68,
            prob_upper=0.72,
            full_output=full_output,
        )

    def test_drift_scale_one_is_identity(self) -> None:
        assert self._qty(1.0) == self._qty(None)

    def test_drift_delevers_size(self) -> None:
        q1 = self._qty(1.0)
        q2 = self._qty(2.0)
        assert q1 > 0
        assert q2 < q1  # drift shrinks the position

    def test_drift_monotone(self) -> None:
        q1 = self._qty(1.0)
        q15 = self._qty(1.5)
        q2 = self._qty(2.0)
        assert q1 >= q15 >= q2

    def test_drift_scale_below_one_is_clamped(self) -> None:
        # A bogus < 1.0 must NOT lever up — clamped to 1.0.
        assert self._qty(0.5) == self._qty(1.0)

    def test_malformed_drift_scale_is_noop(self) -> None:
        cfg = DirectionalConfig(
            min_edge_cents=1,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.99,
            max_contracts_per_signal=1_000_000,
        )
        strat = DirectionalStrategy(config=cfg, model=_mock_model())
        q = strat._compute_quantity(
            model_prob=0.70,
            price_cents=50,
            meta_prob=0.70,
            prob_lower=0.68,
            prob_upper=0.72,
            full_output={"prob_lower": 0.68, "prob_upper": 0.72, "drift_scale": "oops"},
        )
        assert q == self._qty(None)


class TestTouchableQuotesRefuseAnInventedBook:
    """Touchable edge must never be computed against a price nobody quoted.

    `_get_touchable_quotes` accepts any two-sided book that passes
    `two_sided_quote_ok`. A paper book always looks two-sided: when no fresh
    quote is installed it substitutes a synthetic `mid +- half_spread`, and
    `to_orderbook` is explicitly "a synthetic order book snapshot" built from
    those same numbers. So (45, 55) derived from an untouched mid of 50 passes
    the sanity check exactly like a real venue touch would.

    That matters twice over. The edge would be computed against a price neither
    side can trade, and `directional` stamps `quote_bid_cents`/`quote_ask_cents`
    into the alpha ledger from precisely these values -- writing invented numbers
    into columns whose whole contract is "this decision priced against a real
    market". Today the blast radius is zero because `use_touchable_edge` defaults
    False fleet-wide; the guard has to land BEFORE that flag is turned on.
    """

    def _strat(self):
        return DirectionalStrategy(
            config=DirectionalConfig(use_touchable_edge=True), model=MagicMock()
        )

    def _md(self, *, fresh, bid=45, ask=55):
        return MarketData(
            contract_id="C-1",
            last_price_cents=50,
            yes_bid_cents=bid,
            yes_ask_cents=ask,
            volume_24h=10,
            open_interest=10,
            quote_fresh=fresh,
        )

    def test_a_book_declared_not_fresh_yields_no_touch(self):
        got = self._strat()._get_touchable_quotes(self._md(fresh=False), None)
        assert got == (None, None)

    def test_a_synthetic_orderbook_cannot_smuggle_the_stale_book_back_in(self):
        """The orderbook branch is checked FIRST, and the paper client's
        orderbook is generated from the same synthetic touch -- so a guard
        placed only on the market-data branch would be bypassed entirely."""
        ob = OrderBook(
            contract_id="C-1",
            yes_bids=[OrderBookLevel(price_cents=45, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=55, quantity=50)],
        )
        got = self._strat()._get_touchable_quotes(self._md(fresh=False), ob)
        assert got == (None, None)

    def test_a_fresh_book_still_yields_its_touch(self):
        got = self._strat()._get_touchable_quotes(self._md(fresh=True, bid=40, ask=44), None)
        assert got == (40, 44)

    def test_a_producer_that_asserts_NOTHING_is_not_treated_as_stale(self):
        """The mirror-image trap, and the one that would be silent.

        Nine of the ten `MarketData` construction sites are real-exchange
        adapters with no notion of quote freshness to report, so they leave the
        field unasserted. Requiring a positive `True` here would disable
        touchable edge for every live venue at once -- and it would fail the same
        way the defect it replaced did: quietly, with all tests green, because
        the paper book (which does assert) would keep working.

        Only a POSITIVE claim of staleness refuses. Silence proceeds.
        """
        got = self._strat()._get_touchable_quotes(self._md(fresh=None, bid=40, ask=44), None)
        assert got == (40, 44)


class TestAnInventedBookEmitsNoSignal:
    """Refusing the touch is not enough — the mid is invented too, and worse.

    Returning `(None, None)` routes the caller to
    `model_prob_cents - market_price_cents`, and on a stale paper book that mid
    IS the synthetic number the fabricated bid/ask were derived from. Because the
    touchable path has to clear the spread and the mid path does not, the
    fallback is strictly MORE optimistic:

        book (45, 55), mid 50, model 65
          touchable edge = 65 - 55 = 10     <- must cross the spread
          mid edge       = 65 - 50 = 15     <- clears more thresholds

    So a guard that only refuses the touch would INCREASE trading on invented
    prices, and swap a visibly-synthetic ledger row (45/55 recorded) for one with
    NULL quote columns that is indistinguishable from a genuine legacy row.
    Detectable corruption traded for invisible corruption.

    The refusal therefore belongs at signal emission, alongside the existing
    "no market price -> return []" precedent, not in the quote helper.
    """

    def _strategy(self, *, touchable: bool):
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            kelly_fraction_cap=0.25,
            use_touchable_edge=touchable,
        )
        strat = DirectionalStrategy(
            config=config, model=_mock_model(home_spread=10.0, home_win_prob=0.70)
        )
        strat.set_week(2026, 5)
        return strat

    def _md(self, *, fresh):
        return MarketData(
            contract_id="KXNFL-26-SPREAD-KC-BUF-3.5",
            last_price_cents=55,
            yes_bid_cents=54,
            yes_ask_cents=56,
            volume_24h=100,
            open_interest=0,
            quote_fresh=fresh,
        )

    async def test_a_declared_invented_book_produces_nothing(self):
        got = await self._strategy(touchable=True).on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", self._md(fresh=False), None
        )
        assert got == [], "a book the producer called invented must not be traded"

    async def test_a_fresh_book_still_produces_a_signal(self):
        """The control. Without it, a refusal that fired on everything would pass."""
        got = await self._strategy(touchable=True).on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", self._md(fresh=True), None
        )
        assert len(got) == 1

    async def test_an_unasserted_book_still_produces_a_signal(self):
        """Real-exchange adapters leave the field unset; they must keep trading."""
        got = await self._strategy(touchable=True).on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", self._md(fresh=None), None
        )
        assert len(got) == 1

    async def test_the_legacy_mid_path_is_left_exactly_as_it_was(self):
        """`use_touchable_edge` is False for every domain except crypto, and all
        27,582 existing directional rows took that path. This PR must not change
        what any of them do -- it is a prerequisite for turning the flag ON, not
        a change to the behaviour of books running with it off."""
        got = await self._strategy(touchable=False).on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", self._md(fresh=False), None
        )
        assert len(got) == 1
