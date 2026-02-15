"""Tests for directional trading strategy.

Tests contract ID parsing (legacy), edge calculation, signal generation,
the full strategy pipeline with mock model components, and
registry-based prediction routing.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Side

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
            "KXNFL-26-SPREAD-KC-BUF-3.5", md, ob,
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
            "KXNFL-26-SPREAD-KC-BUF-3.5", md, ob,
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
            "KXNFL-26-SPREAD-KC-BUF-3.5", md, ob,
        )
        assert len(signals) == 1
        assert signals[0].side == Side.NO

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
            "KXNFL-26-SPREAD-KC-BUF-3.5", md,
        )
        assert len(signals) == 0

    async def test_cooldown_prevents_spam(self, strategy):
        """Cooldown prevents signals on same contract within window."""
        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        signals1 = await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", md, ob,
        )
        assert len(signals1) == 1

        signals2 = await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", md, ob,
        )
        assert len(signals2) == 0

    async def test_prediction_cached(self, strategy):
        """Prediction is cached and reused for same contract."""
        md = _market_data(last_price=55)
        ob = _orderbook(bid=54, ask=56)
        await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5", md, ob,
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
        # Model says 20% prob, market at 10% -> edge = 10 cents -> YES signal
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
# Strategy name
# ============================================================


class TestStrategyName:
    def test_name(self):
        strat = DirectionalStrategy()
        assert strat.name == "directional"
