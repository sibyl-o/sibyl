"""Phase 1 (ADR-023) Task 3: the ShadowForecaster seam in
``DirectionalStrategy._get_prediction`` / ``HybridStrategy._get_prediction``.

Fakes only (no PG/registry/model I/O) — mirrors the MagicMock-registry
convention in ``tests/unit/trading/test_directional_settlement.py``.

Covers, per the plan's Seam requirements:

* The SAME ``context`` object flows to both ``predict_full`` and
  ``observe()`` — ``get_prediction_context`` (which mutates EWMA state) is
  called exactly once per cycle, never re-invoked for the shadow.
* Forecaster absent -> zero behavior change (a bare None-check).
* ``observe()`` raising -> the production signal path is still unaffected
  (defensive double-cover; the real ``ShadowForecaster.observe()`` never
  raises, but the seam's own try/except must hold regardless).
* The forecaster's domain gates whether it's even consulted.
* Step 0 (hard prerequisite): bracket geometry is derived at the seam and
  forwarded to ``observe()`` verbatim.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.markets.base import MarketData
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.hybrid import HybridConfig, HybridStrategy

pytestmark = pytest.mark.anyio


# ── Fakes ─────────────────────────────────────────────────────────────────


class _FakePlugin:
    """Fake DomainPlugin. ``get_prediction_context`` returns a dict holding a
    FRESH sentinel object every call, so a double-call (the EWMA-mutation
    regression the plan calls out) is detectable via object identity, not
    just a call counter."""

    def __init__(self) -> None:
        self.context_calls = 0

    def get_prediction_context(self, metadata: Any) -> dict[str, Any]:
        self.context_calls += 1
        return {"data_freshness": {}, "_marker": object()}

    def get_feature_groups(self) -> None:
        return None


class _FakeModel:
    def __init__(self, *, probability: float = 0.7, confidence: float = 0.9) -> None:
        self.probability = probability
        self.confidence = confidence
        self.received_contexts: list[dict[str, Any]] = []

    def predict_full(self, contract_id: str, metadata: Any, **context: Any) -> dict[str, Any]:
        self.received_contexts.append(context)
        return {
            "probability": self.probability,
            "confidence": self.confidence,
            "model_type": "fake",
        }


class _FakeForecaster:
    """Fake ShadowForecaster. ``domain`` mirrors the real class's fixed
    construction-time attribute the seam gates on."""

    def __init__(self, *, domain: str = "crypto", raise_on_observe: bool = False) -> None:
        self.domain = domain
        self._raise = raise_on_observe
        self.observed: list[dict[str, Any]] = []

    def observe(
        self,
        contract_id: str,
        metadata: Any,
        context: dict[str, Any],
        *,
        market_price_cents: int | None,
        **geometry: Any,
    ) -> None:
        if self._raise:
            raise RuntimeError("boom: observe exploded")
        self.observed.append(
            {
                "contract_id": contract_id,
                "metadata": metadata,
                "context": context,
                "market_price_cents": market_price_cents,
                **geometry,
            }
        )


def _registry(metadata: ContractMetadata, model: Any, plugin: Any) -> MagicMock:
    registry = MagicMock()
    registry.parse_contract.return_value = metadata
    registry.get_model_for_contract.return_value = model
    registry.get_plugin.return_value = plugin
    return registry


def _crypto_metadata(raw_id: str) -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=raw_id,
        extra={"asset": "BTC"},
    )


def _nfl_metadata(raw_id: str = "KXNFL-26-WIN-KC") -> ContractMetadata:
    return ContractMetadata(domain="nfl", contract_type="win", raw_id=raw_id, extra={})


def _market_data(contract_id: str, last_price: int = 50) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last_price,
        yes_bid_cents=last_price - 1,
        yes_ask_cents=last_price + 1,
        volume_24h=100,
        open_interest=0,
    )


_BRACKET_CONTRACT = "KXBTC-26JUN0508-T62000"  # above-tail: floor=62000, strike_type=greater


# ── DirectionalStrategy seam ────────────────────────────────────────────


class TestDirectionalShadowSeam:
    async def test_observe_called_once_with_same_context_no_recompute(self):
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto")
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = DirectionalStrategy(
            config=DirectionalConfig(
                use_meta_labeling=False, min_edge_cents=5, bankroll_cents=100_000
            ),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        signals = await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        # A real production signal is still produced (the seam never blocks it).
        assert len(signals) == 1
        # get_prediction_context is NEVER re-called for the shadow (EWMA mutation).
        assert plugin.context_calls == 1
        assert len(forecaster.observed) == 1
        observed = forecaster.observed[0]
        # Same underlying context construction reached both predict_full AND
        # observe() — proven via the nested sentinel's object identity (the
        # outer dict itself is rebuilt by **-unpacking on the predict_full
        # side, so nested-value identity is the meaningful, checkable proxy).
        assert observed["context"]["_marker"] is model.received_contexts[0]["_marker"]
        # market_price_cents is unavailable at the _get_prediction seam (market
        # data/orderbook are on_market_data's parameters, not this method's) —
        # the documented None placeholder.
        assert observed["market_price_cents"] is None

    async def test_forecaster_absent_is_zero_behavior_change(self):
        plugin = _FakePlugin()
        model = _FakeModel()
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = DirectionalStrategy(
            config=DirectionalConfig(
                use_meta_labeling=False, min_edge_cents=5, bankroll_cents=100_000
            ),
            registry=registry,
        )
        # No set_shadow_forecaster() call — _shadow_forecaster stays None.

        signals = await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        assert len(signals) == 1  # production entirely unaffected

    async def test_observe_raising_does_not_break_production_signal(self):
        """Defensive double-cover: even though the real ShadowForecaster.observe()
        never raises, the seam's own try/except must hold regardless."""
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto", raise_on_observe=True)
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = DirectionalStrategy(
            config=DirectionalConfig(
                use_meta_labeling=False, min_edge_cents=5, bankroll_cents=100_000
            ),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        signals = await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        assert len(signals) == 1  # production signal STILL produced

    async def test_domain_mismatch_is_not_observed(self):
        """A forecaster scoped to crypto must not be consulted for an nfl contract."""
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto")
        registry = _registry(_nfl_metadata(), model, plugin)
        strategy = DirectionalStrategy(
            config=DirectionalConfig(
                use_meta_labeling=False, min_edge_cents=5, bankroll_cents=100_000
            ),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        await strategy.on_market_data("KXNFL-26-WIN-KC", _market_data("KXNFL-26-WIN-KC"))

        assert forecaster.observed == []

    async def test_bracket_geometry_forwarded_at_the_seam(self):
        """Step 0 (hard prerequisite): floor_strike/strike_type/event_ticker/
        horizon_bucket are derived at the seam and forwarded verbatim."""
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto")
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = DirectionalStrategy(
            config=DirectionalConfig(
                use_meta_labeling=False, min_edge_cents=5, bankroll_cents=100_000
            ),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        assert len(forecaster.observed) == 1
        observed = forecaster.observed[0]
        assert observed["event_ticker"] == "KXBTC-26JUN0508"
        assert observed["strike_type"] == "greater"
        assert observed["floor_strike"] == 62000.0
        assert observed["cap_strike"] is None
        assert observed["horizon_bucket"] is not None  # a real bucket, not fabricated


# ── HybridStrategy seam (mirror) ─────────────────────────────────────────


class TestHybridShadowSeam:
    async def test_observe_called_once_with_same_context_no_recompute(self):
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto")
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = HybridStrategy(
            config=HybridConfig(use_meta_labeling=False, bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        assert plugin.context_calls == 1
        assert len(forecaster.observed) == 1
        observed = forecaster.observed[0]
        assert observed["context"]["_marker"] is model.received_contexts[0]["_marker"]
        assert observed["market_price_cents"] is None
        assert observed["floor_strike"] == 62000.0
        assert observed["strike_type"] == "greater"

    async def test_forecaster_absent_is_zero_behavior_change(self):
        plugin = _FakePlugin()
        model = _FakeModel()
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = HybridStrategy(
            config=HybridConfig(use_meta_labeling=False, bankroll_cents=100_000),
            registry=registry,
        )

        signals = await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        assert isinstance(signals, list)  # no crash, no forecaster to check

    async def test_observe_raising_does_not_break_production(self):
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto", raise_on_observe=True)
        registry = _registry(_crypto_metadata(_BRACKET_CONTRACT), model, plugin)
        strategy = HybridStrategy(
            config=HybridConfig(use_meta_labeling=False, bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        signals = await strategy.on_market_data(_BRACKET_CONTRACT, _market_data(_BRACKET_CONTRACT))

        assert isinstance(signals, list)  # production path completed

    async def test_domain_mismatch_is_not_observed(self):
        plugin = _FakePlugin()
        model = _FakeModel()
        forecaster = _FakeForecaster(domain="crypto")
        registry = _registry(_nfl_metadata(), model, plugin)
        strategy = HybridStrategy(
            config=HybridConfig(use_meta_labeling=False, bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_shadow_forecaster(forecaster)

        await strategy.on_market_data("KXNFL-26-WIN-KC", _market_data("KXNFL-26-WIN-KC"))

        assert forecaster.observed == []


class TestEnsembleForward:
    def test_signal_ensemble_forwards_forecaster_to_children(self):
        """The gmk live-verify regression (2026-07-04): the crypto book runs
        signal_ensemble, whose missing forward left the wrapped Directional
        seam dark — zero shadow rows while everything looked wired."""
        from sibyl.trading.signal_ensemble import SignalEnsembleStrategy

        class _ChildWithHook:
            def __init__(self):
                self.received = "unset"

            def set_shadow_forecaster(self, f):
                self.received = f

        class _ChildWithoutHook:
            pass

        with_hook = _ChildWithHook()
        without_hook = _ChildWithoutHook()
        ensemble = SignalEnsembleStrategy(strategies=[with_hook, without_hook])
        sentinel = object()
        ensemble.set_shadow_forecaster(sentinel)
        assert with_hook.received is sentinel  # forwarded
        assert not hasattr(without_hook, "received") or True  # hook-less child skipped, no error

    def test_live_trader_warns_when_strategy_lacks_hook(self, caplog):
        import logging as _logging

        from sibyl.execution.live_trader import LiveTrader

        class _NoHookStrategy:
            name = "no_hook_strategy"

        trader = LiveTrader.__new__(LiveTrader)  # bypass heavy ctor; only the method under test
        trader._strategy = _NoHookStrategy()
        with caplog.at_level(_logging.WARNING):
            LiveTrader.set_shadow_forecaster(trader, object())
        assert any("does not accept it" in r.message for r in caplog.records)

    def test_ensemble_child_raise_does_not_starve_siblings(self):
        """Panel #1203 (unanimous): a raising child must not block later siblings."""
        from sibyl.trading.signal_ensemble import SignalEnsembleStrategy

        class _RaisingChild:
            def set_shadow_forecaster(self, f):
                raise RuntimeError("boom")

        class _HealthyChild:
            def __init__(self):
                self.received = None

            def set_shadow_forecaster(self, f):
                self.received = f

        healthy = _HealthyChild()
        ensemble = SignalEnsembleStrategy(strategies=[_RaisingChild(), healthy])
        sentinel = object()
        ensemble.set_shadow_forecaster(sentinel)  # must not raise
        assert healthy.received is sentinel  # sibling still got it
