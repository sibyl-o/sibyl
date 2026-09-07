"""Tests for SignalEnsembleStrategy -- multi-strategy confidence-weighted voting."""

from __future__ import annotations

import pytest

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.signal_ensemble import EnsembleConfig, SignalEnsembleStrategy

# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------


class FakeStrategy:
    """Mock strategy that returns predetermined signals."""

    def __init__(self, name: str, signals: list[Signal] | None = None) -> None:
        self._name = name
        self._signals = signals or []
        self.fill_calls: list[tuple[str, str, int, int]] = []
        self.started = False
        self.stopped = False
        self.cycle_started = False

    @property
    def name(self) -> str:
        return self._name

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions=None,
    ) -> list[Signal]:
        return [s for s in self._signals if s.contract_id == contract_id]

    async def on_fill(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
    ) -> None:
        self.fill_calls.append((contract_id, side, price_cents, quantity))

    async def on_start(self) -> None:
        self.started = True

    async def on_stop(self) -> None:
        self.stopped = True

    def update_bankroll(self, equity_cents: int) -> None:
        self.last_bankroll = equity_cents

    async def on_cycle_start(self, positions=None) -> None:
        self.cycle_started = True
        self.cycle_positions = positions


class ErrorStrategy(FakeStrategy):
    """Strategy that raises on on_market_data."""

    async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
        raise RuntimeError("boom")


def make_signal(
    contract_id: str = "TEST-1",
    side: Side = Side.YES,
    quantity: int = 10,
    price_cents: int = 50,
    edge_cents: int = 5,
    model_prob: float = 0.55,
    confidence: float = 0.7,
    strategy: str = "test",
    market_id: str = "",
    domain: str = "",
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=model_prob,
        confidence=confidence,
        strategy=strategy,
        market_id=market_id,
        domain=domain,
    )


def _md(contract_id: str = "TEST-1") -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=50,
        yes_bid_cents=49,
        yes_ask_cents=51,
        volume_24h=1000,
        open_interest=500,
    )


# -------------------------------------------------------------------
# TestInit
# -------------------------------------------------------------------


class TestInit:
    def test_init_requires_at_least_two_strategies(self) -> None:
        """ValueError on 0 or 1 strategy."""
        with pytest.raises(ValueError, match="at least 2"):
            SignalEnsembleStrategy(strategies=[])

        with pytest.raises(ValueError, match="at least 2"):
            SignalEnsembleStrategy(strategies=[FakeStrategy("only_one")])

    def test_init_with_two_strategies(self) -> None:
        """Two strategies should be accepted."""
        ens = SignalEnsembleStrategy(
            strategies=[FakeStrategy("a"), FakeStrategy("b")],
        )
        assert len(ens._strategies) == 2

    def test_name_property(self) -> None:
        """Name should always be 'signal_ensemble'."""
        ens = SignalEnsembleStrategy(
            strategies=[FakeStrategy("a"), FakeStrategy("b")],
        )
        assert ens.name == "signal_ensemble"


# -------------------------------------------------------------------
# TestSignalCombination
# -------------------------------------------------------------------


class TestSignalCombination:
    @pytest.mark.asyncio
    async def test_empty_signals_from_children(self) -> None:
        """No children emit signals -> empty list."""
        s1 = FakeStrategy("s1")
        s2 = FakeStrategy("s2")
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert result == []

    @pytest.mark.asyncio
    async def test_unanimous_agreement(self) -> None:
        """All 3 strategies agree -> combined signal emitted."""
        sig1 = make_signal(strategy="s1", confidence=0.8, edge_cents=5)
        sig2 = make_signal(strategy="s2", confidence=0.6, edge_cents=3)
        sig3 = make_signal(strategy="s3", confidence=0.7, edge_cents=4)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        s3 = FakeStrategy("s3", [sig3])
        ens = SignalEnsembleStrategy(strategies=[s1, s2, s3])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        assert result[0].strategy == "signal_ensemble"
        assert result[0].side == Side.YES
        assert result[0].contract_id == "TEST-1"
        # agreement_ratio should be 1.0
        assert result[0].metadata["vote_agreement"] == pytest.approx(1.0)

    @pytest.mark.asyncio
    async def test_majority_agreement_2_of_3(self) -> None:
        """2/3 agree -> signal emitted (agreement_ratio ~ 0.67)."""
        sig1 = make_signal(strategy="s1", confidence=0.8, edge_cents=5)
        sig2 = make_signal(strategy="s2", confidence=0.6, edge_cents=3)
        # s3 does not emit for this contract

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        s3 = FakeStrategy("s3", [])
        ens = SignalEnsembleStrategy(strategies=[s1, s2, s3])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        assert result[0].metadata["vote_agreement"] == pytest.approx(2.0 / 3.0)

    @pytest.mark.asyncio
    async def test_minority_disagreement(self) -> None:
        """1/3 agree -> no signal (below strict majority at default 0.5)."""
        sig1 = make_signal(strategy="s1", confidence=0.8, edge_cents=5)
        # Only 1 out of 3 strategies emit

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [])
        s3 = FakeStrategy("s3", [])
        ens = SignalEnsembleStrategy(strategies=[s1, s2, s3])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_confidence_weighted_combination(self) -> None:
        """Verify quantity/price/confidence weighting with unequal confidences."""
        sig1 = make_signal(
            strategy="s1",
            confidence=0.9,
            quantity=20,
            price_cents=60,
            model_prob=0.70,
            edge_cents=10,
        )
        sig2 = make_signal(
            strategy="s2",
            confidence=0.1,
            quantity=10,
            price_cents=40,
            model_prob=0.50,
            edge_cents=2,
        )

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1

        combined = result[0]
        # Weights: s1 = 0.9/1.0 = 0.9, s2 = 0.1/1.0 = 0.1
        expected_quantity = round(0.9 * 20 + 0.1 * 10)  # 19
        assert combined.quantity == expected_quantity
        expected_price = round(0.9 * 60 + 0.1 * 40)  # 58
        assert combined.price_cents == expected_price

    @pytest.mark.asyncio
    async def test_edge_is_minimum(self) -> None:
        """Combined edge should be min of individual edges."""
        sig1 = make_signal(strategy="s1", edge_cents=10)
        sig2 = make_signal(strategy="s2", edge_cents=3)
        sig3 = make_signal(strategy="s3", edge_cents=7)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        s3 = FakeStrategy("s3", [sig3])
        ens = SignalEnsembleStrategy(strategies=[s1, s2, s3])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        assert result[0].edge_cents == 3

    @pytest.mark.asyncio
    async def test_model_prob_weighted(self) -> None:
        """model_prob should be confidence-weighted average."""
        sig1 = make_signal(strategy="s1", confidence=0.6, model_prob=0.80)
        sig2 = make_signal(strategy="s2", confidence=0.4, model_prob=0.50)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        # Weights: 0.6/1.0=0.6, 0.4/1.0=0.4
        expected = 0.6 * 0.80 + 0.4 * 0.50  # 0.68
        assert result[0].model_prob == pytest.approx(expected)

    @pytest.mark.asyncio
    async def test_metadata_includes_contributors(self) -> None:
        """Check contributing_strategies, vote_agreement, combination_method."""
        sig1 = make_signal(strategy="alpha", edge_cents=5, confidence=0.7)
        sig2 = make_signal(strategy="beta", edge_cents=3, confidence=0.6)

        s1 = FakeStrategy("alpha", [sig1])
        s2 = FakeStrategy("beta", [sig2])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        meta = result[0].metadata
        assert meta["contributing_strategies"] == ["alpha", "beta"]
        assert meta["vote_agreement"] == pytest.approx(1.0)
        assert meta["combination_method"] == "confidence_weighted"
        assert meta["individual_edges"] == [5, 3]
        assert meta["individual_confidences"] == [0.7, 0.6]


# -------------------------------------------------------------------
# TestEdgeFilter
# -------------------------------------------------------------------


class TestEdgeFilter:
    @pytest.mark.asyncio
    async def test_require_unanimous_edge_blocks(self) -> None:
        """One strategy has edge<=0 -> no signal when require_unanimous_edge=True."""
        sig1 = make_signal(strategy="s1", edge_cents=5, confidence=0.7)
        sig2 = make_signal(strategy="s2", edge_cents=0, confidence=0.6)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(
            strategies=[s1, s2],
            config=EnsembleConfig(require_unanimous_edge=True),
        )

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_require_unanimous_edge_disabled_but_zero_edge_filtered(self) -> None:
        """Setting require_unanimous_edge=False passes the edge check but the
        post-combination zero-edge filter still blocks combined signals with edge=0."""
        sig1 = make_signal(strategy="s1", edge_cents=5, confidence=0.7)
        sig2 = make_signal(strategy="s2", edge_cents=0, confidence=0.6)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(
            strategies=[s1, s2],
            config=EnsembleConfig(require_unanimous_edge=False),
        )

        result = await ens.on_market_data("TEST-1", _md())
        # Combined edge = min(5, 0) = 0 → filtered by zero-edge guard
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_zero_edge_exit_signal_passes_filter(self) -> None:
        """Exit signals with edge=0 pass the zero-edge filter."""
        exit_sig = Signal(
            contract_id="TEST-1",
            side=Side.YES,
            quantity=10,
            price_cents=50,
            edge_cents=0,
            model_prob=0.5,
            confidence=0.6,
            strategy="s1",
            metadata={"exit": True},
        )
        normal_sig = make_signal(strategy="s2", edge_cents=0, confidence=0.6)

        s1 = FakeStrategy("s1", [exit_sig])
        s2 = FakeStrategy("s2", [normal_sig])
        ens = SignalEnsembleStrategy(
            strategies=[s1, s2],
            config=EnsembleConfig(require_unanimous_edge=False),
        )

        result = await ens.on_market_data("TEST-1", _md())
        # Exit signals bypass the zero-edge filter
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_positive_edge_passes_zero_edge_filter(self) -> None:
        """Signals with edge > 0 always pass the zero-edge filter."""
        sig1 = make_signal(strategy="s1", edge_cents=3, confidence=0.7)
        sig2 = make_signal(strategy="s2", edge_cents=5, confidence=0.6)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(
            strategies=[s1, s2],
            config=EnsembleConfig(require_unanimous_edge=False),
        )

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        assert result[0].edge_cents == 3  # min(3, 5)

    @pytest.mark.asyncio
    async def test_negative_edge_blocked(self) -> None:
        """Negative edge should be blocked by default."""
        sig1 = make_signal(strategy="s1", edge_cents=5, confidence=0.7)
        sig2 = make_signal(strategy="s2", edge_cents=-2, confidence=0.6)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 0


# -------------------------------------------------------------------
# TestMultipleContracts
# -------------------------------------------------------------------


class TestMultipleContracts:
    @pytest.mark.asyncio
    async def test_multiple_contracts(self) -> None:
        """Signals for different contracts should be combined independently."""
        sig1a = make_signal(contract_id="A", strategy="s1", edge_cents=5)
        sig1b = make_signal(contract_id="B", strategy="s1", edge_cents=4)
        sig2a = make_signal(contract_id="A", strategy="s2", edge_cents=3)
        # s2 does not emit for contract B

        s1 = FakeStrategy("s1", [sig1a, sig1b])
        s2 = FakeStrategy("s2", [sig2a])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        # Ask about contract A
        result_a = await ens.on_market_data("A", _md("A"))
        assert len(result_a) == 1
        assert result_a[0].contract_id == "A"

        # Ask about contract B -- only 1/2 agree, at default min_agreement=0.5
        # 1/2 = 0.5, which is NOT strictly greater than 0.5
        result_b = await ens.on_market_data("B", _md("B"))
        assert len(result_b) == 0

    @pytest.mark.asyncio
    async def test_different_sides_not_combined(self) -> None:
        """YES and NO signals for same contract stay separate."""
        sig_yes = make_signal(
            contract_id="TEST-1",
            side=Side.YES,
            strategy="s1",
            edge_cents=5,
            confidence=0.7,
        )
        sig_no = make_signal(
            contract_id="TEST-1",
            side=Side.NO,
            strategy="s2",
            edge_cents=3,
            confidence=0.6,
            price_cents=50,
        )

        s1 = FakeStrategy("s1", [sig_yes])
        s2 = FakeStrategy("s2", [sig_no])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        # Each side has only 1/2 = 0.5, not >0.5 -> no signal
        assert len(result) == 0


# -------------------------------------------------------------------
# TestLifecycleDelegation
# -------------------------------------------------------------------


class TestLifecycleDelegation:
    @pytest.mark.asyncio
    async def test_on_fill_delegates_to_all(self) -> None:
        """on_fill should be called on each child strategy."""
        s1 = FakeStrategy("s1")
        s2 = FakeStrategy("s2")
        s3 = FakeStrategy("s3")
        ens = SignalEnsembleStrategy(strategies=[s1, s2, s3])

        await ens.on_fill("TEST-1", "yes", 55, 10)

        assert s1.fill_calls == [("TEST-1", "yes", 55, 10)]
        assert s2.fill_calls == [("TEST-1", "yes", 55, 10)]
        assert s3.fill_calls == [("TEST-1", "yes", 55, 10)]

    @pytest.mark.asyncio
    async def test_on_start_stop_delegates(self) -> None:
        """Lifecycle events delegated to all children."""
        s1 = FakeStrategy("s1")
        s2 = FakeStrategy("s2")
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        await ens.on_start()
        assert s1.started is True
        assert s2.started is True

        await ens.on_stop()
        assert s1.stopped is True
        assert s2.stopped is True

    @pytest.mark.asyncio
    async def test_on_cycle_start_delegates(self) -> None:
        """Cycle start delegated to all children."""
        s1 = FakeStrategy("s1")
        s2 = FakeStrategy("s2")
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        await ens.on_cycle_start()
        assert s1.cycle_started is True
        assert s2.cycle_started is True

    @pytest.mark.asyncio
    async def test_on_cycle_start_forwards_positions(self) -> None:
        """Positions are forwarded to all child strategies."""
        s1 = FakeStrategy("s1")
        s2 = FakeStrategy("s2")
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        fake_positions = [
            Position("C-1", Side.YES, quantity=10, avg_entry_cents=50),
        ]
        await ens.on_cycle_start(positions=fake_positions)
        assert s1.cycle_positions == fake_positions
        assert s2.cycle_positions == fake_positions


# -------------------------------------------------------------------
# TestEqualWeighted
# -------------------------------------------------------------------


class TestEqualWeighted:
    @pytest.mark.asyncio
    async def test_equal_weighted_combination(self) -> None:
        """combination_method='equal_weighted' ignores confidence for weighting."""
        sig1 = make_signal(
            strategy="s1",
            confidence=0.9,
            quantity=20,
            price_cents=60,
            model_prob=0.80,
            edge_cents=10,
        )
        sig2 = make_signal(
            strategy="s2",
            confidence=0.1,
            quantity=10,
            price_cents=40,
            model_prob=0.40,
            edge_cents=2,
        )

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(
            strategies=[s1, s2],
            config=EnsembleConfig(combination_method="equal_weighted"),
        )

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]

        # Equal weights: 0.5, 0.5
        expected_quantity = round(0.5 * 20 + 0.5 * 10)  # 15
        assert combined.quantity == expected_quantity
        expected_price = round(0.5 * 60 + 0.5 * 40)  # 50
        assert combined.price_cents == expected_price
        expected_prob = 0.5 * 0.80 + 0.5 * 0.40  # 0.60
        assert combined.model_prob == pytest.approx(expected_prob)
        assert combined.metadata["combination_method"] == "equal_weighted"


# -------------------------------------------------------------------
# TestZeroConfidence
# -------------------------------------------------------------------


class TestZeroConfidence:
    @pytest.mark.asyncio
    async def test_zero_confidence_fallback(self) -> None:
        """Zero confidence across all strategies -> equal weighting fallback."""
        sig1 = make_signal(
            strategy="s1",
            confidence=0.0,
            quantity=20,
            price_cents=60,
            model_prob=0.80,
            edge_cents=5,
        )
        sig2 = make_signal(
            strategy="s2",
            confidence=0.0,
            quantity=10,
            price_cents=40,
            model_prob=0.40,
            edge_cents=3,
        )

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]

        # Fallback to equal weights: 0.5, 0.5
        expected_quantity = round(0.5 * 20 + 0.5 * 10)  # 15
        assert combined.quantity == expected_quantity

        # Confidence should be (0+0)/2 * 1.0 = 0.0
        assert combined.confidence == pytest.approx(0.0)


# -------------------------------------------------------------------
# TestConfigDefaults
# -------------------------------------------------------------------


class TestConfigDefaults:
    def test_config_defaults(self) -> None:
        """Default EnsembleConfig values."""
        cfg = EnsembleConfig()
        assert cfg.min_agreement == 0.5
        assert cfg.combination_method == "confidence_weighted"
        assert cfg.require_unanimous_edge is True


# -------------------------------------------------------------------
# TestErrorHandling
# -------------------------------------------------------------------


class TestErrorHandling:
    @pytest.mark.asyncio
    async def test_child_error_skipped(self) -> None:
        """A child strategy that raises should be skipped, not crash the ensemble."""
        sig = make_signal(strategy="good", edge_cents=5, confidence=0.7)
        good = FakeStrategy("good", [sig])
        bad = ErrorStrategy("bad")
        also_good = FakeStrategy(
            "also_good",
            [
                make_signal(strategy="also_good", edge_cents=3, confidence=0.6),
            ],
        )
        ens = SignalEnsembleStrategy(strategies=[good, bad, also_good])

        result = await ens.on_market_data("TEST-1", _md())
        # 2 out of 3 agree -> majority
        assert len(result) == 1
        assert result[0].strategy == "signal_ensemble"

    @pytest.mark.asyncio
    async def test_confidence_combination_with_agreement(self) -> None:
        """Confidence = mean(confidences) * agreement_ratio."""
        sig1 = make_signal(strategy="s1", confidence=0.8, edge_cents=5)
        sig2 = make_signal(strategy="s2", confidence=0.6, edge_cents=3)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        s3 = FakeStrategy("s3", [])
        ens = SignalEnsembleStrategy(strategies=[s1, s2, s3])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        # mean(0.8, 0.6) = 0.7, agreement = 2/3
        expected_confidence = 0.7 * (2.0 / 3.0)
        assert result[0].confidence == pytest.approx(expected_confidence, rel=1e-6)


# -------------------------------------------------------------------
# TestQuantityClamping
# -------------------------------------------------------------------


class TestQuantityClamping:
    @pytest.mark.asyncio
    async def test_quantity_at_least_one(self) -> None:
        """Combined quantity should never be less than 1."""
        sig1 = make_signal(strategy="s1", confidence=0.9, quantity=1, edge_cents=5)
        sig2 = make_signal(strategy="s2", confidence=0.1, quantity=1, edge_cents=3)

        s1 = FakeStrategy("s1", [sig1])
        s2 = FakeStrategy("s2", [sig2])
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        result = await ens.on_market_data("TEST-1", _md())
        assert len(result) == 1
        assert result[0].quantity >= 1


@pytest.mark.asyncio
class TestEnsembleBankrollForwarding:
    """Bankroll update forwarding to child strategies."""

    async def test_update_bankroll_forwards_to_children(self):
        """update_bankroll should propagate to all child strategies."""
        s1 = FakeStrategy("s1")
        s2 = FakeStrategy("s2")
        ens = SignalEnsembleStrategy(strategies=[s1, s2])

        ens.update_bankroll(200_000)

        assert s1.last_bankroll == 200_000
        assert s2.last_bankroll == 200_000


# -------------------------------------------------------------------
# TestForecastProbStamp (ADR-021 #24 — YES-prob coherence)
# -------------------------------------------------------------------


class TestForecastProbStamp:
    """The combined signal must carry metadata['forecast_prob'] = P(YES).

    The blended model_prob is SIDE-RELATIVE (children flip on NO); the
    measurement ledger records forecast_prob, so a side='no' ensemble signal
    without the stamp is exactly the crypto Brier-corruption bug.
    """

    @pytest.mark.asyncio
    async def test_no_side_forecast_prob_is_one_minus_model_prob(self) -> None:
        # Children WITHOUT their own forecast_prob stamp (side-converted).
        s1 = make_signal(side=Side.NO, model_prob=0.7, confidence=0.5)
        s2 = make_signal(side=Side.NO, model_prob=0.6, confidence=0.5)
        ensemble = SignalEnsembleStrategy([FakeStrategy("a", [s1]), FakeStrategy("b", [s2])])
        result = await ensemble.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]
        assert combined.side == Side.NO
        # THE invariant: forecast_prob is the true P(YES) = 1 - P(bet side).
        assert combined.metadata["forecast_prob"] == pytest.approx(1.0 - combined.model_prob)
        assert combined.metadata["forecast_prob"] == pytest.approx(0.35)  # 1 - 0.65

    @pytest.mark.asyncio
    async def test_yes_side_forecast_prob_equals_model_prob(self) -> None:
        s1 = make_signal(side=Side.YES, model_prob=0.7, confidence=0.5)
        s2 = make_signal(side=Side.YES, model_prob=0.6, confidence=0.5)
        ensemble = SignalEnsembleStrategy([FakeStrategy("a", [s1]), FakeStrategy("b", [s2])])
        result = await ensemble.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]
        assert combined.metadata["forecast_prob"] == pytest.approx(combined.model_prob)

    @pytest.mark.asyncio
    async def test_children_with_stamped_forecast_prob_are_blended(self) -> None:
        # Directional children stamp forecast_prob pre-flip; the ensemble must
        # blend the CHILDREN's stamps with the same weights as model_prob.
        s1 = make_signal(side=Side.NO, model_prob=0.7, confidence=0.5)
        s1.metadata["forecast_prob"] = 0.3  # = 1 - 0.7 (directional convention)
        s2 = make_signal(side=Side.NO, model_prob=0.6, confidence=0.5)
        s2.metadata["forecast_prob"] = 0.4
        ensemble = SignalEnsembleStrategy([FakeStrategy("a", [s1]), FakeStrategy("b", [s2])])
        result = await ensemble.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]
        assert combined.metadata["forecast_prob"] == pytest.approx(0.35)
        assert combined.metadata["forecast_prob"] == pytest.approx(1.0 - combined.model_prob)

    @pytest.mark.asyncio
    async def test_mixed_stamped_and_unstamped_children(self) -> None:
        # One stamped child + one legacy child: the legacy child is side-converted.
        s1 = make_signal(side=Side.NO, model_prob=0.8, confidence=0.5)
        s1.metadata["forecast_prob"] = 0.2
        s2 = make_signal(side=Side.NO, model_prob=0.6, confidence=0.5)  # no stamp
        ensemble = SignalEnsembleStrategy([FakeStrategy("a", [s1]), FakeStrategy("b", [s2])])
        result = await ensemble.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]
        # equal confidences → equal weights: (0.2 + 0.4)/2 = 0.3 = 1 - 0.7.
        assert combined.metadata["forecast_prob"] == pytest.approx(0.3)
        assert combined.metadata["forecast_prob"] == pytest.approx(1.0 - combined.model_prob)

    @pytest.mark.asyncio
    async def test_confidence_weighted_forecast_blend_matches_model_prob_flip(self) -> None:
        # Unequal confidences: weights differ, the invariant must still hold.
        s1 = make_signal(side=Side.NO, model_prob=0.9, confidence=0.9)
        s2 = make_signal(side=Side.NO, model_prob=0.5, confidence=0.1)
        ensemble = SignalEnsembleStrategy([FakeStrategy("a", [s1]), FakeStrategy("b", [s2])])
        result = await ensemble.on_market_data("TEST-1", _md())
        assert len(result) == 1
        combined = result[0]
        # model_prob = .9*.9 + .1*.5 = 0.86 → forecast = 0.14.
        assert combined.model_prob == pytest.approx(0.86)
        assert combined.metadata["forecast_prob"] == pytest.approx(0.14)


# -------------------------------------------------------------------
# TestChildMetadataSurvivesCombination
# -------------------------------------------------------------------


class TestChildMetadataSurvivesCombination:
    """`_combine_signals` must not silently drop what its children stamped.

    It builds a BRAND-NEW metadata dict and returns a new `Signal` with it, so
    every key a child stamped is discarded. One key, `forecast_prob`, was
    hand-copied back after the ADR-021 #24 incident (crypto Brier scores computed
    on side-relative probabilities because the child's value was lost). Patching
    one key left the hole open, and the next thing through it was weather's
    `quote_basis` -- the provenance verdict recording WHICH price a decision was
    made against. With it stripped, `live_trader`'s guard never fires and the
    trader's second-read fallback re-arms, so a decision priced against a
    synthetic `mid +- half_spread` can be recorded as a real venue touch.

    These drive the PRODUCTION path (`on_market_data`), not `_combine_signals`
    directly. A test that hand-builds the combined signal's inputs cannot observe
    a stage that rebuilds the carrier in between -- which is precisely how six
    review rounds missed this.
    """

    def _child(self, name, meta, *, side=Side.YES, conf=0.7):
        sig = make_signal(strategy=name, side=side, confidence=conf)
        sig.metadata = dict(meta)
        return FakeStrategy(name, [sig])

    def _ens(self, *children):
        # The ensemble requires >=2 children. A strategy that emits nothing for
        # this contract pads the roster without joining the group, which is also
        # how a real group of size 1 arises: orthogonal strategies rarely fire on
        # the same contract, and that is the weather book's normal case.
        roster = [*children, FakeStrategy("silent", [])]
        return SignalEnsembleStrategy(roster, config=EnsembleConfig(min_agreement=0.0))

    @pytest.mark.asyncio
    async def test_a_lone_childs_provenance_survives(self):
        """The weather case: orthogonal strategies means groups of size 1."""
        ens = self._ens(
            self._child("cycle_sniper", {"quote_basis": "real_fresh", "quote_bid_cents": 40})
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert len(out) == 1
        assert out[0].metadata["quote_basis"] == "real_fresh"
        assert out[0].metadata["quote_bid_cents"] == 40

    @pytest.mark.asyncio
    async def test_agreeing_children_carry_the_shared_verdict(self):
        ens = self._ens(
            self._child("cycle_sniper", {"quote_basis": "synthetic_stale"}),
            self._child("hrrr_override", {"quote_basis": "synthetic_stale"}),
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert len(out) == 1
        assert out[0].metadata["quote_basis"] == "synthetic_stale"

    @pytest.mark.asyncio
    async def test_children_that_DISAGREE_yield_no_value_and_are_named(self):
        """Never invent a verdict. Picking one child's value would be the same
        class of silent wrongness this whole exercise exists to remove."""
        ens = self._ens(
            self._child("cycle_sniper", {"quote_basis": "real_fresh"}),
            self._child("hrrr_override", {"quote_basis": "synthetic_stale"}),
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert len(out) == 1
        meta = out[0].metadata
        assert "quote_basis" not in meta, "a disputed key must not resolve to one side"
        assert "quote_basis" in meta.get("child_metadata_conflicts", [])

    @pytest.mark.asyncio
    async def test_a_key_only_ONE_child_stamped_is_not_a_group_property(self):
        """Present-in-some is not agreement: the silent children never asserted it."""
        ens = self._ens(
            self._child("cycle_sniper", {"tail_type": "upper"}),
            self._child("hrrr_override", {}),
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert len(out) == 1
        assert "tail_type" not in out[0].metadata

    @pytest.mark.asyncio
    async def test_ensemble_owned_keys_beat_a_child_that_stamped_the_same_name(self):
        """A child cannot forge the vote record by stamping those key names."""
        ens = self._ens(
            self._child("cycle_sniper", {"vote_agreement": 99.0, "combination_method": "LIES"})
        )
        out = await ens.on_market_data("TEST-1", _md())
        meta = out[0].metadata
        assert meta["vote_agreement"] != 99.0
        assert meta["combination_method"] == "confidence_weighted"
        assert meta["contributing_strategies"] == ["cycle_sniper"]

    @pytest.mark.asyncio
    async def test_forecast_prob_recomputation_still_wins(self):
        """ADR-021 #24's fix must survive: the ensemble's blend, not a carried copy."""
        ens = self._ens(
            self._child("a", {"forecast_prob": 0.10}, side=Side.NO, conf=0.5),
            self._child("b", {"forecast_prob": 0.10}, side=Side.NO, conf=0.5),
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert out[0].metadata["forecast_prob"] == pytest.approx(0.10)

    @pytest.mark.asyncio
    async def test_owned_key_set_does_not_drift_from_what_the_ensemble_writes(self):
        """`_ENSEMBLE_OWNED_KEYS` sits 20 lines above the dict it describes.

        Its real job is the CONDITIONAL keys: the five in the literal dict are
        overwritten by `update()` regardless, but `forecast_prob` is only set when
        the side is yes/no, so without the exclusion a unanimous child value would
        survive on any other side. A new conditional key added to the method and
        not to the frozenset would inherit that same hole silently.

        So pin the invariant structurally: with children that stamp NOTHING, every
        key the ensemble emits is one it declares it owns.
        """
        from sibyl.trading.signal_ensemble import _ENSEMBLE_OWNED_KEYS

        ens = self._ens(self._child("a", {}), self._child("b", {}))
        out = await ens.on_market_data("TEST-1", _md())
        assert len(out) == 1
        undeclared = set(out[0].metadata) - _ENSEMBLE_OWNED_KEYS
        assert not undeclared, (
            f"ensemble writes {sorted(undeclared)} but does not declare them owned — "
            "a child stamping that name could survive on a code path where the "
            "ensemble's own write is conditional"
        )


class TestIdentityIsNeverCarried:
    """A combined signal must never wear a child's identity.

    Carrying by rule future-proofs the SAFE direction (provenance survives) and,
    by exactly the same mechanism, the UNSAFE one. `alpha_event_ledger` ties a
    settlement back to the `(model_id, model_version)` that produced the
    prediction; the ensemble's blend is a prediction NO child made, with a
    `model_prob` none of them emitted and a `confidence` scaled by the agreement
    ratio. Forwarding a child's identity onto it is forgery, and the old
    drop-everything behaviour was a crude firewall against precisely that --
    lossy, but never MIS-attributed.

    No strategy stamps these onto `Signal.metadata` today (`prediction_id` and
    `feature_set_id` are minted by the ledger AFTER combination), so this is a
    latent trap rather than a live corruption. It is pinned anyway: the whole
    argument for a rule over a whitelist was that the next key must not need a
    human to remember it.
    """

    def _child(self, name, meta):
        sig = make_signal(strategy=name)
        sig.metadata = dict(meta)
        return FakeStrategy(name, [sig])

    def _ens(self, *children):
        roster = [*children, FakeStrategy("silent", [])]
        return SignalEnsembleStrategy(roster, config=EnsembleConfig(min_agreement=0.0))

    IDENTITY = {
        "prediction_id": "pred-abc-123",
        "model_id": "wx-v3",
        "model_version": "2024.08",
        "feature_set_id": "fs-9",
        "regime_id": "convective",
        "trace_id": "trace-1",
        "challenger_name": "chal-a",
        "model_dir": "/models/wx-v3",
    }

    @pytest.mark.asyncio
    async def test_a_lone_child_cannot_lend_the_ensemble_its_identity(self):
        """Vacuous unanimity: `all([])` is True, so a size-1 group carries
        everything. This is the weather book's NORMAL case, not an edge case."""
        ens = self._ens(self._child("wx_v3", {**self.IDENTITY, "quote_basis": "real_fresh"}))
        out = await ens.on_market_data("TEST-1", _md())
        meta = out[0].metadata
        for key in self.IDENTITY:
            assert key not in meta, f"{key} forged onto strategy='signal_ensemble'"
        assert meta["quote_basis"] == "real_fresh", "provenance must still survive"

    @pytest.mark.asyncio
    async def test_children_agreeing_on_an_identity_does_not_make_it_the_ensembles(self):
        """Two wrappers of one base model agree on `model_id`. Agreement about
        WHOSE prediction it was does not transfer authorship to the blend."""
        ens = self._ens(
            self._child("a", {"model_id": "lgbm-crypto", "model_version": 17}),
            self._child("b", {"model_id": "lgbm-crypto", "model_version": 17}),
        )
        out = await ens.on_market_data("TEST-1", _md())
        meta = out[0].metadata
        assert "model_id" not in meta
        assert "model_version" not in meta

    @pytest.mark.asyncio
    async def test_a_never_carried_key_is_not_reported_as_a_conflict_either(self):
        """It was never a candidate, so naming it would imply the children
        disagreed about something the ensemble was willing to adopt."""
        ens = self._ens(
            self._child("a", {"model_id": "A"}),
            self._child("b", {"model_id": "B"}),
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert "model_id" not in out[0].metadata.get("child_metadata_conflicts", [])


class TestCarriedValuesAreIsolatedAndTypeChecked:
    def _child(self, name, meta):
        sig = make_signal(strategy=name)
        sig.metadata = dict(meta)
        return FakeStrategy(name, [sig]), sig

    def _ens(self, *children):
        roster = [*children, FakeStrategy("silent", [])]
        return SignalEnsembleStrategy(roster, config=EnsembleConfig(min_agreement=0.0))

    @pytest.mark.asyncio
    async def test_a_carried_container_is_not_shared_with_the_child(self):
        """`carried[key] = first` would alias child 0's object. The child Signal
        outlives the call -- the caller still holds it in `sigs` -- so a later
        in-place mutation through the combined signal would reach back and edit
        a decision that has already been made."""
        strat, child_sig = self._child("a", {"tags": ["x"]})
        ens = self._ens(strat)
        out = await ens.on_market_data("TEST-1", _md())
        out[0].metadata["tags"].append("MUTATED")
        assert child_sig.metadata["tags"] == ["x"], "combined signal aliases the child"

    @pytest.mark.asyncio
    async def test_int_and_float_do_not_agree(self):
        """`2 == 2.0` is True, so the carried TYPE would depend on child order --
        the same contributors recording `2` or `2.0` based on iteration alone."""
        a, _ = self._child("a", {"model_rev": 2})
        b, _ = self._child("b", {"model_rev": 2.0})
        out = await self._ens(a, b).on_market_data("TEST-1", _md())
        assert "model_rev" not in out[0].metadata
        assert "model_rev" in out[0].metadata.get("child_metadata_conflicts", [])

    @pytest.mark.asyncio
    async def test_int_and_bool_do_not_agree(self):
        """`0 == False` is True; a downstream `is False` or `type(...) is bool`
        check would then depend on which child happened to be first."""
        a, _ = self._child("a", {"flag": 0})
        b, _ = self._child("b", {"flag": False})
        out = await self._ens(a, b).on_market_data("TEST-1", _md())
        assert "flag" not in out[0].metadata


class TestMetadataCannotKillATick:
    """A metadata key is decoration on this path; the decision is not.

    `Signal.metadata` is typed `Any`, so a value that refuses to be copied is
    reachable without anyone doing anything wrong. Before the guard,
    `copy.deepcopy` raised straight out of `_combine_signals`, out of
    `on_market_data`, and killed the tick for EVERY contract in the batch --
    trading a whole cycle for one undecorated key.

    Drives the production path, matching this file's convention: calling
    `_combine_signals` directly would not prove the tick survives.
    """

    class _Uncopyable:
        def __deepcopy__(self, memo):
            raise TypeError("this value refuses to be copied")

        def __eq__(self, other):
            return isinstance(other, type(self))

        def __hash__(self):
            return 0

    def _child(self, name, meta):
        sig = make_signal(strategy=name)
        sig.metadata = dict(meta)
        return FakeStrategy(name, [sig])

    def _ens(self, *children):
        roster = [*children, FakeStrategy("silent", [])]
        return SignalEnsembleStrategy(roster, config=EnsembleConfig(min_agreement=0.0))

    @pytest.mark.asyncio
    async def test_an_uncopyable_value_is_dropped_not_raised(self):
        bad = self._Uncopyable()
        ens = self._ens(
            self._child("a", {"weird": bad, "ok_key": "v"}),
            self._child("b", {"weird": bad, "ok_key": "v"}),
        )
        out = await ens.on_market_data("TEST-1", _md())

        assert len(out) == 1, "the tick must survive an uncopyable metadata value"
        combined = out[0]
        assert combined.metadata["ok_key"] == "v", "a good key must still carry"
        assert "weird" not in combined.metadata
        assert "weird" in combined.metadata.get("child_metadata_conflicts", []), (
            "a dropped key needs a voice — a silent drop is how forecast_prob was lost"
        )


class TestForecastProbIsBlendedNotCarried:
    """ADR-021 #24: the parent's `forecast_prob` is the BLEND, never a child's.

    `_ENSEMBLE_OWNED_KEYS` excludes it from the generic carry, and the hand-copy
    that computes the blend must still run AFTER the carry builds the dict. Two
    regressions: the hand-copy moves before the dict is built, or someone deletes
    it believing the new rule covers it.

    The existing forecast_prob coverage uses children with NO stamp of their own,
    so it cannot tell a blend from a carry. These children stamp DIFFERENT values
    -- which the carry rule would drop and a naive carry would forge.
    """

    def _child(self, name, prob, model_prob):
        sig = make_signal(strategy=name, model_prob=model_prob)
        sig.metadata = {"forecast_prob": prob}
        return FakeStrategy(name, [sig])

    @pytest.mark.asyncio
    async def test_differing_child_probs_yield_a_blend_equal_to_neither(self):
        ens = SignalEnsembleStrategy(
            [self._child("a", 0.80, 0.80), self._child("b", 0.60, 0.60), FakeStrategy("s", [])],
            config=EnsembleConfig(min_agreement=0.0),
        )
        out = await ens.on_market_data("TEST-1", _md())
        assert len(out) == 1
        combined = out[0]

        fp = combined.metadata.get("forecast_prob")
        assert fp is not None, "a dropped forecast_prob is ADR-021 #24 back"
        assert fp not in (0.80, 0.60), (
            f"forecast_prob={fp} equals a CHILD's value — a child's probability "
            "was forged as the group's blend"
        )
        assert fp == pytest.approx(combined.model_prob), (
            "yes-side: the ledger's P(YES) must equal the blended model_prob"
        )
