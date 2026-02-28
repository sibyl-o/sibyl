# Weather Trading Strategies Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build 6 weather-specific trading strategies to extract alpha from data freshness, resolution, spatial lag, ensemble fat tails, precipitation timing, and market making spread capture.

**Architecture:** Each strategy is a standalone `TradingStrategy` subclass following the `WeatherStraddleStrategy` pattern — config dataclass, `on_market_data()` returning `list[Signal]`, state tracking with cooldowns. Strategy 6 is a factory + bridge over existing `MarketMaker`. Strategy 5 needs a new hourly precip fetcher method.

**Tech Stack:** Python 3.13, dataclasses, httpx (async fetcher), math.erfc (CDF), existing TradingStrategy/Signal/MarketData ABCs.

---

### Task 1: GFS Cycle Sniper — Strategy + Tests

**Files:**
- Create: `src/sibyl/domains/weather/cycle_sniper.py`
- Create: `tests/unit/domains/weather/test_cycle_sniper.py`

**Step 1: Write the test file**

```python
"""Tests for CycleSniperStrategy — GFS data freshness edge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy


def _make_registry(prob: float = 0.65, lead_days: int = 2) -> MagicMock:
    """Create a mock DomainRegistry."""
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "CHI", "target_date": "2026-01-15",
        "threshold": 35, "year": 2026,
        "game_key": "2026-01-15-CHI-daily_high-35",
    }
    registry.parse_contract.return_value = metadata

    model = MagicMock()
    model.predict_full.return_value = {
        "probability": prob,
        "confidence": 0.7,
        "nwp_disagreement_f": 2.0,
        "lead_days": lead_days,
    }
    registry.get_model_for_contract.return_value = model

    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {
        "forecast_high_f": 35.0,
        "forecast_low_f": 20.0,
    }
    registry.get_plugin.return_value = plugin
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestCycleSniperConfig:
    def test_defaults(self) -> None:
        cfg = CycleSniperConfig()
        assert cfg.min_temp_shift_f == 2.0
        assert cfg.max_bonus_cents == 3
        assert cfg.kelly_fraction_cap == 0.15

    def test_custom(self) -> None:
        cfg = CycleSniperConfig(min_temp_shift_f=5.0, max_bonus_cents=5)
        assert cfg.min_temp_shift_f == 5.0
        assert cfg.max_bonus_cents == 5


class TestCycleSniperStrategy:
    @pytest.fixture()
    def strategy(self) -> CycleSniperStrategy:
        return CycleSniperStrategy(
            config=CycleSniperConfig(bankroll_cents=100_000),
            registry=_make_registry(prob=0.65),
        )

    @pytest.mark.anyio
    async def test_cycle_bonus_applied(self, strategy: CycleSniperStrategy) -> None:
        """When we have a cycle advantage + shift, edge bonus is added."""
        # Simulate: previous forecast was 30F, now 35F (5F shift)
        strategy.record_forecast("CHI", 30.0)
        # Set last_refresh to now (fresh data)
        strategy._last_refresh = datetime.now(UTC)

        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert len(signals) >= 1
        assert signals[0].metadata.get("cycle_bonus_cents", 0) > 0

    @pytest.mark.anyio
    async def test_no_previous_forecast_no_bonus(self, strategy: CycleSniperStrategy) -> None:
        """Without previous forecast, no cycle bonus but still trades on base edge."""
        strategy._last_refresh = datetime.now(UTC)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        # Should still produce signal if base edge is sufficient
        for s in signals:
            assert s.metadata.get("cycle_bonus_cents", 0) == 0

    @pytest.mark.anyio
    async def test_small_shift_no_bonus(self, strategy: CycleSniperStrategy) -> None:
        """Shift below min_temp_shift_f gets no bonus."""
        strategy.record_forecast("CHI", 34.5)  # Only 0.5F shift from 35F
        strategy._last_refresh = datetime.now(UTC)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        for s in signals:
            assert s.metadata.get("cycle_bonus_cents", 0) == 0

    @pytest.mark.anyio
    async def test_bonus_capped(self, strategy: CycleSniperStrategy) -> None:
        """Bonus never exceeds max_bonus_cents."""
        strategy.record_forecast("CHI", 20.0)  # 15F shift
        strategy._last_refresh = datetime.now(UTC)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        for s in signals:
            assert s.metadata.get("cycle_bonus_cents", 0) <= strategy._config.max_bonus_cents

    @pytest.mark.anyio
    async def test_non_weather_skipped(self) -> None:
        """Non-weather contracts are ignored."""
        registry = _make_registry()
        registry.parse_contract.return_value.domain = "nfl"
        strategy = CycleSniperStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXNFL-26-WIN-KC", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_stale_refresh_reduces_advantage(self, strategy: CycleSniperStrategy) -> None:
        """When last refresh is old, cycles_ahead is reduced."""
        strategy.record_forecast("CHI", 25.0)
        strategy._last_refresh = datetime.now(UTC) - timedelta(hours=12)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        # Still produces signal but bonus may be 0 due to stale refresh
        # (no cycle advantage if our data is also old)

    @pytest.mark.anyio
    async def test_multi_city_tracking(self, strategy: CycleSniperStrategy) -> None:
        """Tracks forecasts independently per city."""
        strategy.record_forecast("CHI", 30.0)
        strategy.record_forecast("NYC", 40.0)
        assert strategy._prev_forecasts["CHI"] == 30.0
        assert strategy._prev_forecasts["NYC"] == 40.0
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/weather/test_cycle_sniper.py -v`
Expected: FAIL (ImportError — module doesn't exist yet)

**Step 3: Write the implementation**

```python
"""GFS Cycle Sniper — exploit data freshness advantage over market.

GFS runs every 6h at 00Z/06Z/12Z/18Z. Market prices often embed the prior
run. When the newest run shifts the forecast >=2F, we have a 1-3 cycle
advantage worth 0-3c edge bonus.

Usage:
    sniper = CycleSniperStrategy(config=CycleSniperConfig(), registry=registry)
    signals = await sniper.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.data.staleness import forecast_cycle_advantage
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class CycleSniperConfig(StrategyConfig):
    """Configuration for GFS cycle sniper strategy."""

    min_temp_shift_f: float = 2.0
    max_bonus_cents: int = 3
    min_edge_cents: int = 3
    kelly_fraction_cap: float = 0.15
    bankroll_cents: int = 100_000
    cooldown_seconds: int = 300


class CycleSniperStrategy(TradingStrategy):
    """Trade on GFS data freshness advantage.

    Wraps forecast_cycle_advantage() from staleness module. Tracks previous
    forecast per city to detect inter-run temperature shifts.
    """

    def __init__(
        self,
        config: CycleSniperConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or CycleSniperConfig()
        super().__init__(cfg)
        self._config: CycleSniperConfig = cfg
        self._registry = registry
        self._prev_forecasts: dict[str, float] = {}
        self._last_refresh: datetime | None = None
        self._last_signal_time: dict[str, datetime] = {}

    @property
    def name(self) -> str:
        return "cycle_sniper"

    def record_forecast(self, city: str, forecast_high_f: float) -> None:
        """Record a forecast for later shift detection."""
        self._prev_forecasts[city.upper()] = forecast_high_f

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        if self._registry is None:
            return []

        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return []

        # Cooldown check
        now = datetime.now(UTC)
        last = self._last_signal_time.get(contract_id)
        if last and (now - last).total_seconds() < self._config.cooldown_seconds:
            return []

        # Get prediction
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []
        plugin = self._registry.get_plugin("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        if prediction is None:
            return []

        # Compute cycle advantage
        city = metadata.extra.get("city", "").upper()
        current_high = context.get("forecast_high_f")
        prev_high = self._prev_forecasts.get(city)
        cycle_bonus = 0.0

        if current_high is not None and self._last_refresh is not None:
            adv = forecast_cycle_advantage(
                self._last_refresh,
                current_high,
                prev_high,
                reference_time=now,
                min_temp_shift_f=self._config.min_temp_shift_f,
            )
            cycle_bonus = min(adv["edge_bonus_cents"], self._config.max_bonus_cents)

            # Update previous forecast
            self._prev_forecasts[city] = current_high

        # Market price
        if market_data.yes_bid_cents is not None and market_data.yes_ask_cents is not None:
            market_cents = (market_data.yes_bid_cents + market_data.yes_ask_cents) // 2
        elif market_data.last_price_cents is not None:
            market_cents = market_data.last_price_cents
        else:
            return []

        # Edge calculation
        prob = prediction.get("probability", 0.5)
        model_cents = round(prob * 100)
        base_edge = abs(model_cents - market_cents)
        total_edge = base_edge + cycle_bonus

        if total_edge < self._config.min_edge_cents:
            return []

        # Kelly sizing
        c = market_cents / 100.0
        if prob <= c or prob <= 0 or prob >= 1 or c <= 0 or c >= 1:
            side = Side.NO if prob < c else Side.YES
            if prob >= c:
                return []
            kelly_raw = (c - prob) / c if prob < c else 0.0
        else:
            kelly_raw = (prob - c) / (1.0 - c)
            side = Side.YES

        if prob < c:
            side = Side.NO
            kelly_raw = (c - prob) / c

        kelly = min(kelly_raw, self._config.kelly_fraction_cap)
        bankroll_dollars = self._config.bankroll_cents / 100.0
        price = c if side == Side.YES else (1.0 - c)
        quantity = int(kelly * bankroll_dollars / max(price, 0.01))
        quantity = max(0, min(quantity, 50))

        if quantity <= 0:
            return []

        self._last_signal_time[contract_id] = now

        return [Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=market_cents,
            edge_cents=int(total_edge),
            model_prob=prob,
            confidence=prediction.get("confidence", 0.5),
            strategy=self.name,
            metadata={
                "cycle_bonus_cents": cycle_bonus,
                "base_edge_cents": base_edge,
                "city": city,
            },
        )]
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/domains/weather/test_cycle_sniper.py -v`
Expected: All 8 tests PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/weather/cycle_sniper.py tests/unit/domains/weather/test_cycle_sniper.py
git commit -m "Add GFS Cycle Sniper strategy — data freshness edge (0-3c bonus)"
```

---

### Task 2: HRRR Short-Range Override — Strategy + Tests

**Files:**
- Create: `src/sibyl/domains/weather/hrrr_override.py`
- Create: `tests/unit/domains/weather/test_hrrr_override.py`

**Step 1: Write the test file**

```python
"""Tests for HRRROverrideStrategy — short-range resolution edge."""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy


def _make_registry(
    prob: float = 0.65,
    lead_days: int = 1,
    hrrr_high: float | None = 40.0,
    gfs_high: float = 35.0,
) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "CHI", "target_date": "2026-01-15",
        "threshold": 35, "year": 2026,
        "game_key": "2026-01-15-CHI-daily_high-35",
    }
    registry.parse_contract.return_value = metadata

    model = MagicMock()
    model.predict_full.return_value = {
        "probability": prob, "confidence": 0.7,
        "lead_days": lead_days, "nwp_disagreement_f": 3.0,
    }
    registry.get_model_for_contract.return_value = model

    hrrr_data = MagicMock()
    hrrr_data.forecast_high_f = hrrr_high
    hrrr_data.forecast_low_f = 22.0
    hrrr_data.wind_speed_max_mph = 20.0

    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {
        "forecast_high_f": gfs_high,
        "forecast_low_f": 20.0,
        "hrrr": hrrr_data,
    }
    registry.get_plugin.return_value = plugin
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestHRRROverrideConfig:
    def test_defaults(self) -> None:
        cfg = HRRROverrideConfig()
        assert cfg.trigger_disagreement_f == 3.0
        assert cfg.hrrr_weight == 0.8
        assert cfg.max_lead_days == 1


class TestHRRROverrideStrategy:
    @pytest.mark.anyio
    async def test_hrrr_override_triggers(self) -> None:
        """Large HRRR-GFS disagreement on short lead → override signal."""
        registry = _make_registry(prob=0.60, lead_days=1, hrrr_high=42.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert len(signals) == 1
        assert signals[0].metadata.get("hrrr_override") is True

    @pytest.mark.anyio
    async def test_no_hrrr_data_passthrough(self) -> None:
        """Without HRRR data, no signal."""
        registry = _make_registry(hrrr_high=None)
        registry.get_plugin.return_value.get_prediction_context.return_value = {
            "forecast_high_f": 35.0, "forecast_low_f": 20.0,
        }
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_lead_time_filter(self) -> None:
        """Lead days > max_lead_days → no signal."""
        registry = _make_registry(lead_days=3, hrrr_high=42.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_small_disagreement_no_signal(self) -> None:
        """HRRR-GFS disagreement below trigger → no signal."""
        registry = _make_registry(lead_days=1, hrrr_high=36.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_hrrr_weight_in_blend(self) -> None:
        """HRRR-weighted probability uses configured weight."""
        registry = _make_registry(prob=0.50, lead_days=0, hrrr_high=45.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(hrrr_weight=0.9, bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=40, yes_ask=44)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert len(signals) == 1
        # HRRR says much warmer, so probability should be higher than base 0.50
        assert signals[0].model_prob > 0.50

    @pytest.mark.anyio
    async def test_non_weather_skipped(self) -> None:
        registry = _make_registry()
        registry.parse_contract.return_value.domain = "crypto"
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXBTC-26JAN15-T50000", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_probability_bounded(self) -> None:
        """Output probability stays in [0.01, 0.99]."""
        registry = _make_registry(prob=0.95, lead_days=0, hrrr_high=60.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        if signals:
            assert 0.01 <= signals[0].model_prob <= 0.99

    @pytest.mark.anyio
    async def test_daily_low_contract(self) -> None:
        """Works for daily_low contracts too."""
        registry = _make_registry(lead_days=0, hrrr_high=42.0, gfs_high=35.0)
        registry.parse_contract.return_value.contract_type = "daily_low"
        hrrr_data = MagicMock()
        hrrr_data.forecast_high_f = 42.0
        hrrr_data.forecast_low_f = 15.0  # HRRR says much colder low
        registry.get_plugin.return_value.get_prediction_context.return_value = {
            "forecast_high_f": 35.0, "forecast_low_f": 22.0, "hrrr": hrrr_data,
        }
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data()
        signals = await strategy.on_market_data("KXLOW-26JAN15-CHI-T020", md)
        # Should produce signal since low disagrees by 7F
        assert len(signals) >= 1
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/weather/test_hrrr_override.py -v`
Expected: FAIL (ImportError)

**Step 3: Write the implementation**

```python
"""HRRR Short-Range Override — exploit 3km resolution advantage.

For same-day and next-day contracts, HRRR (3km) is superior to GFS (25km)
for convective events. When HRRR disagrees with GFS by >=3F, override the
probability blend to weight HRRR at 80%.

Usage:
    strategy = HRRROverrideStrategy(config=HRRROverrideConfig(), registry=registry)
    signals = await strategy.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class HRRROverrideConfig(StrategyConfig):
    """Configuration for HRRR short-range override strategy."""

    trigger_disagreement_f: float = 3.0
    hrrr_weight: float = 0.8
    max_lead_days: int = 1
    min_edge_cents: int = 4
    kelly_fraction_cap: float = 0.12
    bankroll_cents: int = 100_000
    cooldown_seconds: int = 300
    sigma_default_f: float = 3.5  # Default forecast uncertainty


class HRRROverrideStrategy(TradingStrategy):
    """Override model probability with HRRR-weighted blend for short-range.

    Only fires when:
    1. lead_days <= max_lead_days
    2. |hrrr_temp - gfs_temp| >= trigger_disagreement_f
    3. HRRR data is available in prediction context
    """

    def __init__(
        self,
        config: HRRROverrideConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or HRRROverrideConfig()
        super().__init__(cfg)
        self._config: HRRROverrideConfig = cfg
        self._registry = registry
        self._last_signal_time: dict[str, datetime] = {}

    @property
    def name(self) -> str:
        return "hrrr_override"

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        if self._registry is None:
            return []

        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return []
        if metadata.contract_type not in ("daily_high", "daily_low"):
            return []

        # Get prediction and context
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []
        plugin = self._registry.get_plugin("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        if prediction is None:
            return []

        # Lead time filter
        lead_days = prediction.get("lead_days")
        if lead_days is not None and lead_days > self._config.max_lead_days:
            return []

        # HRRR data required
        hrrr = context.get("hrrr")
        if hrrr is None:
            return []

        # Compare HRRR vs GFS
        threshold = metadata.extra.get("threshold", 0)
        if metadata.contract_type == "daily_high":
            hrrr_temp = getattr(hrrr, "forecast_high_f", None)
            gfs_temp = context.get("forecast_high_f")
        else:  # daily_low
            hrrr_temp = getattr(hrrr, "forecast_low_f", None)
            gfs_temp = context.get("forecast_low_f")

        if hrrr_temp is None or gfs_temp is None:
            return []

        disagreement = abs(hrrr_temp - gfs_temp)
        if disagreement < self._config.trigger_disagreement_f:
            return []

        # Cooldown
        now = datetime.now(UTC)
        last = self._last_signal_time.get(contract_id)
        if last and (now - last).total_seconds() < self._config.cooldown_seconds:
            return []

        # Compute HRRR-weighted probability using normal CDF
        sigma = self._config.sigma_default_f
        base_prob = prediction.get("probability", 0.5)

        # CDF-based probability from HRRR forecast
        z_hrrr = (threshold - hrrr_temp) / max(sigma, 0.1)
        if metadata.contract_type == "daily_high":
            # P(high > threshold) = 1 - Phi(z) = erfc(z/sqrt(2))/2
            hrrr_prob = 0.5 * math.erfc(z_hrrr / math.sqrt(2.0))
        else:
            # P(low < threshold) = Phi(z)
            hrrr_prob = 0.5 * math.erfc(-z_hrrr / math.sqrt(2.0))

        # Blend: HRRR dominates
        w = self._config.hrrr_weight
        blended_prob = w * hrrr_prob + (1.0 - w) * base_prob
        blended_prob = max(0.01, min(0.99, blended_prob))

        # Market price
        if market_data.yes_bid_cents is not None and market_data.yes_ask_cents is not None:
            market_cents = (market_data.yes_bid_cents + market_data.yes_ask_cents) // 2
        elif market_data.last_price_cents is not None:
            market_cents = market_data.last_price_cents
        else:
            return []

        # Edge
        model_cents = round(blended_prob * 100)
        edge = abs(model_cents - market_cents)
        if edge < self._config.min_edge_cents:
            return []

        # Kelly sizing
        c = market_cents / 100.0
        if blended_prob > c:
            side = Side.YES
            kelly_raw = (blended_prob - c) / (1.0 - c)
        elif blended_prob < c:
            side = Side.NO
            kelly_raw = (c - blended_prob) / c
        else:
            return []

        kelly = min(kelly_raw, self._config.kelly_fraction_cap)
        bankroll_dollars = self._config.bankroll_cents / 100.0
        price = c if side == Side.YES else (1.0 - c)
        quantity = int(kelly * bankroll_dollars / max(price, 0.01))
        quantity = max(0, min(quantity, 50))
        if quantity <= 0:
            return []

        self._last_signal_time[contract_id] = now

        return [Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=market_cents,
            edge_cents=edge,
            model_prob=blended_prob,
            confidence=prediction.get("confidence", 0.5),
            strategy=self.name,
            metadata={
                "hrrr_override": True,
                "hrrr_temp": hrrr_temp,
                "gfs_temp": gfs_temp,
                "disagreement_f": round(disagreement, 1),
                "hrrr_weight": w,
                "base_prob": base_prob,
            },
        )]
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/domains/weather/test_hrrr_override.py -v`
Expected: All 8 tests PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/weather/hrrr_override.py tests/unit/domains/weather/test_hrrr_override.py
git commit -m "Add HRRR Override strategy — 3km resolution edge for short-range"
```

---

### Task 3: Cross-City Pair Trader — Strategy + Tests

**Files:**
- Create: `src/sibyl/domains/weather/pair_trader.py`
- Create: `tests/unit/domains/weather/test_pair_trader.py`

**Step 1: Write the test file**

```python
"""Tests for CrossCityPairTrader — spatial lag edge."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader


def _make_registry(prob: float = 0.65) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "DTW", "target_date": "2026-01-15",
        "threshold": 30, "year": 2026,
        "game_key": "2026-01-15-DTW-daily_high-30",
    }
    registry.parse_contract.return_value = metadata
    model = MagicMock()
    model.predict_full.return_value = {
        "probability": prob, "confidence": 0.7, "lead_days": 2,
    }
    registry.get_model_for_contract.return_value = model
    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {"forecast_high_f": 30.0}
    registry.get_plugin.return_value = plugin
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestCrossCityPairConfig:
    def test_defaults(self) -> None:
        cfg = CrossCityPairConfig()
        assert cfg.min_lag_f == 3.0
        assert cfg.max_open_pairs == 3
        assert cfg.cooldown_seconds == 900


class TestCrossCityPairTrader:
    @pytest.fixture()
    def trader(self) -> CrossCityPairTrader:
        return CrossCityPairTrader(
            config=CrossCityPairConfig(bankroll_cents=100_000),
            registry=_make_registry(),
        )

    @pytest.mark.anyio
    async def test_lag_detected_produces_signal(self, trader: CrossCityPairTrader) -> None:
        """CHI drops 7F, DTW hasn't moved → signal on DTW."""
        trader.update_shifts({"CHI": -7.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert len(signals) >= 1
        assert signals[0].metadata.get("source_city") == "CHI"
        assert signals[0].metadata.get("lag_f") > 0

    @pytest.mark.anyio
    async def test_no_lag_no_signal(self, trader: CrossCityPairTrader) -> None:
        """All cities shift equally → no lag."""
        trader.update_shifts({"CHI": -5.0, "DTW": -5.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_cooldown_enforced(self, trader: CrossCityPairTrader) -> None:
        """Second signal within cooldown is blocked."""
        trader.update_shifts({"CHI": -7.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        sig1 = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        sig2 = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert len(sig1) >= 1
        assert sig2 == []

    @pytest.mark.anyio
    async def test_max_pairs_limit(self, trader: CrossCityPairTrader) -> None:
        """Cannot exceed max_open_pairs."""
        trader._config.max_open_pairs = 1
        trader.update_shifts(
            {"CHI": -8.0, "DTW": 0.0, "MSP": 0.0, "STL": 0.0},
            target_date="2026-01-15",
        )
        md = _make_market_data()
        sig1 = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        # Reset cooldown for different contract
        trader._last_signal_time.clear()
        sig2 = await trader.on_market_data("KXHIGH-26JAN15-MSP-T025", md)
        assert len(sig1) >= 1
        assert sig2 == []  # max_open_pairs=1 exceeded

    @pytest.mark.anyio
    async def test_positive_shift(self, trader: CrossCityPairTrader) -> None:
        """Warming shift also detected."""
        trader.update_shifts({"CHI": 7.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert len(signals) >= 1

    @pytest.mark.anyio
    async def test_no_shifts_no_signal(self, trader: CrossCityPairTrader) -> None:
        """Without calling update_shifts, no signals."""
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_non_weather_skipped(self, trader: CrossCityPairTrader) -> None:
        trader._registry.parse_contract.return_value.domain = "nfl"
        md = _make_market_data()
        signals = await trader.on_market_data("KXNFL-26-WIN-KC", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_small_shift_ignored(self, trader: CrossCityPairTrader) -> None:
        """Source shift below min_shift is not analyzed."""
        trader._config.min_shift_f = 5.0
        trader.update_shifts({"CHI": -3.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []
```

**Step 2: Run tests, verify fail. Step 3: Write implementation.**

The implementation follows the same pattern as cycle_sniper.py. Key differences:
- Stores `_spatial_edges: list[SpatialEdge]` from `SpatialEdgeScanner.scan()`
- `update_shifts(forecast_shifts, target_date)` method called externally with inter-run deltas
- `on_market_data()` checks if contract's city is a lag target, uses estimated_edge_cents
- Tracks `_open_pairs: set[str]` and `_last_signal_time` for state

**Step 4: Run tests. Step 5: Commit.**

```bash
git commit -m "Add Cross-City Pair Trader — spatial lag edge between adjacent cities"
```

---

### Task 4: Ensemble Tail Harvester — Strategy + Tests

**Files:**
- Create: `src/sibyl/domains/weather/tail_harvester.py`
- Create: `tests/unit/domains/weather/test_tail_harvester.py`

Key logic: uses `EnsembleForecast` fields `temp_high_p10`, `temp_high_p90`, `temp_high_p75`, `temp_high_p25`, `temp_high_skew`. When spread (p90-p10) > min_spread_f, looks for contracts at extreme thresholds where ensemble supports >15% probability but market prices <25c.

Tests (~10): wide spread triggers, narrow ignored, market price filter, ensemble prob filter, skew bias, left/right tail, no ensemble data, config overrides, probability bounds, signal metadata.

**Commit:**
```bash
git commit -m "Add Ensemble Tail Harvester — fat-tail exploitation from 31-member GFS"
```

---

### Task 5: Precipitation Timing Scanner — Fetcher + Strategy + Tests

**Files:**
- Modify: `src/sibyl/domains/weather/data/openmeteo_fetcher.py` (add `fetch_hourly_precip()`)
- Create: `src/sibyl/domains/weather/precip_timing.py`
- Create: `tests/unit/domains/weather/test_precip_timing.py`

**Step 1: Add hourly precip fetcher method**

Add to `OpenMeteoFetcher`:
```python
async def fetch_hourly_precip(
    self, city: str, target_date: str,
) -> list[float]:
    """Fetch 24 hourly precipitation values (inches) for a city/date.

    Returns list of 24 floats (precip per hour in inches).
    Returns empty list on failure or unknown city.
    """
    coords = CITY_COORDS.get(city.upper())
    if coords is None:
        return []
    lat, lon = coords
    try:
        resp = await self._client.get(GFS_BASE, params={
            "latitude": lat, "longitude": lon,
            "hourly": "precipitation",
            "precipitation_unit": "inch",
            "start_date": target_date, "end_date": target_date,
            "timezone": "America/New_York",
        })
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
        return []
    hourly = data.get("hourly", {})
    values = hourly.get("precipitation", [])
    return [v if v is not None else 0.0 for v in values[:24]]
```

**Step 2: Write PrecipTimingScanner**

Key logic:
- `_concentration_ratio(hourly: list[float]) -> float` — max 3-hour sum / daily total
- `on_market_data()` — if concentration > 0.8 and market > 55c: fade (sell). If concentration < 0.3 and market < 45c: buy.
- Only fires for `precipitation` contract type.

**Step 3: Tests**

Tests for fetcher (~4): parse hourly response, empty on failure, unknown city, 24 values.
Tests for strategy (~10): concentrated fades rain, steady buys rain, trace ignored, market filters, concentration calc, sliding window, config overrides, snow excluded, signal metadata, no hourly data.

**Commit:**
```bash
git commit -m "Add Precip Timing Scanner — hourly concentration exploits thunderstorm/steady patterns"
```

---

### Task 6: Weather Market Maker — Factory + Bridge + Tests

**Files:**
- Create: `src/sibyl/domains/weather/weather_mm.py`
- Create: `tests/unit/domains/weather/test_weather_mm.py`

**Step 1: Write the test file**

```python
"""Tests for Weather Market Maker — config preset + fair value bridge."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.weather_mm import (
    WeatherFairValueBridge,
    WeatherMMConfig,
    create_weather_market_maker,
)


class TestWeatherMMConfig:
    def test_defaults(self) -> None:
        cfg = WeatherMMConfig()
        assert cfg.base_spread_cents == 4
        assert cfg.max_inventory == 30
        assert cfg.min_lead_days == 2
        assert cfg.ensemble_std_threshold_f == 5.0


class TestCreateWeatherMM:
    def test_factory_creates_valid_mm(self) -> None:
        mm = create_weather_market_maker()
        assert mm.name == "market_maker"

    def test_custom_config(self) -> None:
        cfg = WeatherMMConfig(base_spread_cents=6, max_inventory=20)
        mm = create_weather_market_maker(config=cfg)
        # Verify config was applied
        assert mm._config.base_spread_cents == 6
        assert mm._config.max_inventory == 20


class TestWeatherFairValueBridge:
    def test_inject_fair_value(self) -> None:
        """Bridge injects model probability as fair value."""
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65, "confidence": 0.8, "lead_days": 3,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"forecast_high_f": 50.0}
        registry.get_plugin.return_value = plugin

        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {"city": "CHI", "target_date": "2026-01-15"}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050")
        # Fair value should be set to 65 (= 0.65 * 100)
        assert mm._fair_values.get("KXHIGH-26JAN15-CHI-T050") is not None

    def test_short_lead_excluded(self) -> None:
        """Contracts with lead_days < min_lead_days not quoted."""
        mm = create_weather_market_maker(config=WeatherMMConfig(min_lead_days=2))
        bridge = WeatherFairValueBridge()

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65, "confidence": 0.8, "lead_days": 1,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {}
        registry.get_plugin.return_value = plugin
        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050")
        assert mm._fair_values.get("KXHIGH-26JAN15-CHI-T050") is None

    def test_ensemble_std_widens_spread(self) -> None:
        """High ensemble std increases uncertainty multiplier."""
        cfg = WeatherMMConfig(ensemble_std_threshold_f=3.0)
        mm = create_weather_market_maker(config=cfg)
        bridge = WeatherFairValueBridge()

        ensemble = MagicMock()
        ensemble.temp_high_std = 6.0  # Above threshold

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65, "confidence": 0.8, "lead_days": 3,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin.return_value = plugin
        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050", ensemble=ensemble)
        fv = mm._fair_values.get("KXHIGH-26JAN15-CHI-T050")
        assert fv is not None
        # Confidence should be reduced (wider spread)
        assert fv[1] < 0.8  # confidence reduced

    def test_non_weather_excluded(self) -> None:
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()
        registry = MagicMock()
        metadata = MagicMock()
        metadata.domain = "nfl"
        registry.parse_contract.return_value = metadata
        bridge.refresh_fair_value(mm, registry, "KXNFL-26-WIN-KC")
        assert mm._fair_values.get("KXNFL-26-WIN-KC") is None
```

**Step 2: Run tests, verify fail. Step 3: Write implementation.**

```python
"""Weather Market Maker — config preset + fair value bridge.

Factory creates a configured MarketMaker with weather-optimized params.
WeatherFairValueBridge injects model probabilities as fair values.

Usage:
    mm = create_weather_market_maker(config=WeatherMMConfig())
    bridge = WeatherFairValueBridge()
    bridge.refresh_fair_value(mm, registry, contract_id)
    signals = await mm.on_market_data(contract_id, market_data, orderbook)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class WeatherMMConfig:
    """Weather-optimized market maker configuration."""

    base_spread_cents: int = 4
    max_inventory: int = 30
    quote_size: int = 10
    uncertainty_multiplier: float = 3.0
    max_spread_cents: int = 15
    min_spread_cents: int = 3
    min_lead_days: int = 2
    refresh_interval_seconds: int = 300
    ensemble_std_threshold_f: float = 5.0
    ensemble_spread_multiplier: float = 1.5


def create_weather_market_maker(
    config: WeatherMMConfig | None = None,
) -> MarketMaker:
    """Factory: create MarketMaker with weather-optimized params."""
    cfg = config or WeatherMMConfig()
    mm_config = MarketMakerConfig(
        base_spread_cents=cfg.base_spread_cents,
        max_inventory=cfg.max_inventory,
        quote_size=cfg.quote_size,
        uncertainty_multiplier=cfg.uncertainty_multiplier,
        max_spread_cents=cfg.max_spread_cents,
        min_spread_cents=cfg.min_spread_cents,
    )
    return MarketMaker(config=mm_config)


class WeatherFairValueBridge:
    """Bridge between weather model predictions and MarketMaker fair values."""

    def refresh_fair_value(
        self,
        mm: MarketMaker,
        registry: DomainRegistry,
        contract_id: str,
        *,
        ensemble: Any = None,
        min_lead_days: int = 2,
        ensemble_std_threshold_f: float = 5.0,
    ) -> None:
        """Inject weather model fair value into MarketMaker."""
        metadata = registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return

        model = registry.get_model_for_contract(contract_id)
        if model is None:
            return

        plugin = registry.get_plugin("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        if prediction is None:
            return

        lead_days = prediction.get("lead_days")
        if lead_days is not None and lead_days < min_lead_days:
            return

        prob = prediction.get("probability", 0.5)
        confidence = prediction.get("confidence", 0.5)
        fair_value_cents = round(prob * 100)

        # Reduce confidence (= widen spread) when ensemble is uncertain
        if ensemble is not None:
            ens_std = getattr(ensemble, "temp_high_std", None)
            if ens_std is not None and ens_std > ensemble_std_threshold_f:
                confidence *= 0.6  # Reduce confidence → wider spread

        mm.set_fair_value(contract_id, fair_value_cents, confidence)
```

**Step 4: Run tests. Step 5: Commit.**

```bash
git commit -m "Add Weather Market Maker — config preset + fair value bridge for spread capture"
```

---

### Task 7: Add config dataclasses to schema.py

**Files:**
- Modify: `src/sibyl/config/schema.py`

Add all 6 config dataclasses as imports/exports so they're available from the config module. This is a wiring step — the configs are already defined in their respective modules, but add references in schema.py docstring for discoverability.

**Commit:**
```bash
git commit -m "Wire weather strategy configs into config schema"
```

---

### Task 8: Run full weather test suite

**Step 1: Run all weather tests**

Run: `uv run pytest tests/unit/domains/weather/ -q`
Expected: All tests pass (previous 445 + ~62 new ≈ 507)

**Step 2: Run full unit test suite (smoke check)**

Run: `uv run pytest tests/ -q --timeout=120`
Expected: All passing, no regressions

**Step 3: Commit any fixups, then final commit**

```bash
git add -A
git commit -m "Weather trading strategies: 6 strategies, ~62 tests, all passing"
git push
```

---

### Task 9: Update research registry

**Files:**
- Modify: `research/categories/weather.json`

Add 6 new registry items (all status=`implemented`):
- `weather-cycle-sniper`
- `weather-hrrr-override`
- `weather-pair-trader`
- `weather-tail-harvester`
- `weather-precip-timing`
- `weather-market-maker`

**Commit:**
```bash
git commit -m "Add 6 weather strategy research registry items"
```

Plan complete and saved to `docs/plans/2026-02-28-weather-trading-strategies-plan.md`. Two execution options:

**1. Subagent-Driven (this session)** — I dispatch fresh subagent per task, review between tasks, fast iteration

**2. Parallel Session (separate)** — Open new session with executing-plans, batch execution with checkpoints

Which approach?