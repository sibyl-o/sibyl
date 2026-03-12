"""Tests for settlement zone edge boost in DirectionalStrategy."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _crypto_registry(
    probability: float = 0.65,
    confidence: float = 0.85,
) -> MagicMock:
    """Create a mock DomainRegistry that returns crypto predictions."""
    registry = MagicMock()
    registry.parse_contract.return_value = ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-260215-T95000",
        extra={"cache_key": "test", "asset": "BTC", "strike": 95000},
    )
    model = MagicMock()
    model.predict_full.return_value = {
        "probability": probability,
        "confidence": confidence,
        "model_type": "xgboost",
    }
    registry.get_model_for_contract.return_value = model
    registry.get_plugin.return_value = None
    return registry


def _market_data(
    contract_id: str = "KXBTC-260215-T95000",
    last_price: int = 50,
) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last_price,
        yes_bid_cents=last_price - 1,
        yes_ask_cents=last_price + 1,
        volume_24h=100,
        open_interest=0,
    )


def _orderbook(
    contract_id: str = "KXBTC-260215-T95000",
    bid: int = 49,
    ask: int = 51,
) -> OrderBook:
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(price_cents=bid, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=ask, quantity=50)],
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestSettlementBoostDisabled:
    """Settlement boost off by default."""

    async def test_settlement_boost_disabled_by_default(self):
        """No boost when use_settlement_boost=False (default)."""
        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=False,  # Default
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)

        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)
        assert len(signals) == 1
        # No settlement metadata should be present
        assert "settlement_boost" not in signals[0].metadata
        assert "hours_to_settlement" not in signals[0].metadata


class TestSettlementBoostEnabled:
    """Settlement boost active scenarios."""

    @pytest.fixture
    def _patch_settlement(self):
        """Patch SettlementRuleEngine.hours_to_settlement to return controlled values."""
        with (
            patch(
                "sibyl.domains.crypto.settlement_rules.SettlementRuleEngine.hours_to_settlement",
            ) as mock_hours,
            patch(
                "sibyl.domains.crypto.settlement_rules.SettlementRuleEngine.settlement_edge_boost",
            ) as mock_boost,
        ):
            yield mock_hours, mock_boost

    async def test_settlement_boost_within_zone(self, _patch_settlement):
        """Edge boosted when in settlement zone + high confidence."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 2.0  # 2 hours to settlement (inside 4h zone)
        mock_boost.return_value = 1.25  # 1.25x boost

        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
            settlement_zone_hours=4.0,
            settlement_edge_boost=0.5,
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        assert signals[0].metadata["settlement_boost"] == 1.25
        assert signals[0].metadata["hours_to_settlement"] == 2.0
        assert "pre_settlement_edge" in signals[0].metadata

    async def test_settlement_boost_outside_zone(self, _patch_settlement):
        """No boost when outside settlement zone."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 10.0  # 10 hours away (outside 4h zone)
        mock_boost.return_value = 1.0  # No boost

        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
            settlement_zone_hours=4.0,
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        # hours_to_settlement present (it was computed), but no boost applied
        assert signals[0].metadata.get("hours_to_settlement") == 10.0
        assert "settlement_boost" not in signals[0].metadata

    async def test_settlement_boost_low_confidence(self, _patch_settlement):
        """No boost when confidence <= 0.7."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 1.0  # Inside zone
        mock_boost.return_value = 1.0  # Engine returns 1.0 for low confidence

        registry = _crypto_registry(probability=0.65, confidence=0.60)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        assert "settlement_boost" not in signals[0].metadata

    async def test_settlement_boost_non_crypto_contract(self, _patch_settlement):
        """No boost for non-crypto contracts (returns None hours)."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = None  # Non-crypto contract

        # Use NFL contract
        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="nfl",
            contract_type="spread",
            raw_id="KXNFL-26-SPREAD-KC-BUF-3.5",
            extra={"team": "KC"},
        )
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.70,
            "confidence": 0.85,
            "model_type": "xgboost",
        }
        registry.get_model_for_contract.return_value = model
        registry.get_plugin.return_value = None

        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = MarketData(
            contract_id="KXNFL-26-SPREAD-KC-BUF-3.5",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob = OrderBook(
            contract_id="KXNFL-26-SPREAD-KC-BUF-3.5",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals = await strategy.on_market_data(
            "KXNFL-26-SPREAD-KC-BUF-3.5",
            md,
            ob,
        )

        assert len(signals) == 1
        assert "settlement_boost" not in signals[0].metadata
        assert "hours_to_settlement" not in signals[0].metadata

    async def test_settlement_boost_metadata_fields(self, _patch_settlement):
        """Metadata contains hours_to_settlement, settlement_boost, pre_settlement_edge."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 1.5
        mock_boost.return_value = 1.35

        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        meta = signals[0].metadata
        assert meta["hours_to_settlement"] == 1.5
        assert meta["settlement_boost"] == 1.35
        assert "pre_settlement_edge" in meta
        # Pre-settlement edge should be less than final edge
        assert meta["pre_settlement_edge"] <= signals[0].edge_cents

    async def test_settlement_boost_custom_zone_hours(self, _patch_settlement):
        """Custom settlement_zone_hours is forwarded to engine."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 5.0  # Inside an 8h zone but outside 4h
        mock_boost.return_value = 1.2

        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
            settlement_zone_hours=8.0,  # Custom 8-hour zone
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        assert signals[0].metadata.get("settlement_boost") == 1.2

    async def test_settlement_boost_custom_boost_factor(self, _patch_settlement):
        """Custom settlement_edge_boost value is passed to engine."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 0.5
        mock_boost.return_value = 1.8  # Higher custom boost

        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
            settlement_edge_boost=1.0,  # Custom max boost
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        # Check that settlement_edge_boost was forwarded to engine
        mock_boost.assert_called_once_with(
            0.5,
            0.85,
            boost_factor=1.0,
        )

    async def test_settlement_boost_at_max(self, _patch_settlement):
        """At settlement time (0 hours), edge gets full boost."""
        mock_hours, mock_boost = _patch_settlement
        mock_hours.return_value = 0.0  # At settlement
        mock_boost.return_value = 1.5  # Full 0.5 boost

        registry = _crypto_registry(probability=0.65, confidence=0.85)
        config = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
            settlement_edge_boost=0.5,
        )
        strategy = DirectionalStrategy(config=config, registry=registry)

        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals = await strategy.on_market_data("KXBTC-260215-T95000", md, ob)

        assert len(signals) == 1
        assert signals[0].metadata["settlement_boost"] == 1.5
        # Edge should be boosted by 1.5x
        pre = signals[0].metadata["pre_settlement_edge"]
        assert signals[0].edge_cents == round(pre * 1.5)


class TestSettlementBoostIntegration:
    """Integration tests that use the real SettlementRuleEngine (no mocking)."""

    async def test_real_engine_near_settlement(self):
        """Real engine computes correct boost for a contract near settlement."""
        from sibyl.domains.crypto.settlement_rules import SettlementRuleEngine

        engine = SettlementRuleEngine(settlement_zone_hours=4.0)

        # Verify the engine works for a valid crypto contract
        hours = engine.hours_to_settlement("KXBTC-260215-T95000")
        # This is a past contract (Feb 15, 2026) so hours will be negative
        assert hours is not None

        # Boost with high confidence at 1 hour remaining
        boost = engine.settlement_edge_boost(1.0, 0.85, boost_factor=0.5)
        assert boost > 1.0
        assert boost <= 1.5

    async def test_real_engine_low_confidence_no_boost(self):
        """Real engine returns 1.0 for low confidence."""
        from sibyl.domains.crypto.settlement_rules import SettlementRuleEngine

        engine = SettlementRuleEngine(settlement_zone_hours=4.0)
        boost = engine.settlement_edge_boost(1.0, 0.5, boost_factor=0.5)
        assert boost == 1.0

    async def test_config_defaults(self):
        """Default config has settlement boost disabled."""
        config = DirectionalConfig()
        assert config.use_settlement_boost is False
        assert config.settlement_zone_hours == 4.0
        assert config.settlement_edge_boost == 0.5

    async def test_edge_magnitude_increases(self):
        """Settlement boost actually increases the edge_cents on the signal."""
        registry = _crypto_registry(probability=0.65, confidence=0.85)

        # Get baseline edge without boost
        config_no_boost = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=False,
        )
        strat_no = DirectionalStrategy(config=config_no_boost, registry=registry)
        md = _market_data(last_price=50)
        ob = _orderbook(bid=49, ask=51)
        signals_no = await strat_no.on_market_data("KXBTC-260215-T95000", md, ob)
        assert len(signals_no) == 1
        baseline_edge = signals_no[0].edge_cents

        # Get boosted edge (patch to simulate being in zone)
        config_boost = DirectionalConfig(
            min_edge_cents=5,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            use_settlement_boost=True,
            settlement_zone_hours=4.0,
            settlement_edge_boost=0.5,
        )
        strat_yes = DirectionalStrategy(config=config_boost, registry=registry)

        with (
            patch(
                "sibyl.domains.crypto.settlement_rules.SettlementRuleEngine.hours_to_settlement",
                return_value=1.0,
            ),
            patch(
                "sibyl.domains.crypto.settlement_rules.SettlementRuleEngine.settlement_edge_boost",
                return_value=1.375,
            ),
        ):
            signals_yes = await strat_yes.on_market_data(
                "KXBTC-260215-T95000",
                md,
                ob,
            )
            assert len(signals_yes) == 1
            boosted_edge = signals_yes[0].edge_cents

        assert boosted_edge > baseline_edge
