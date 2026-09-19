"""A refusal must not become a 50/50 bet.

`predict_full` now REFUSES any contract it cannot place in the venue's partition
(`cell_unplaceable`), and refusal is expressed by `_no_prediction`, which returns an
ordinary dict:

    {"probability": 0.5, "confidence": 0.0, "model_type": ..., "skip_reason": ...}

Every weather strategy guards with `if prediction is None: return []`. A dict is not
None, so the refusal passes the guard and `probability=0.5` flows on as if the model
had an opinion. The strategies have no confidence floor between there and signal
emission, so a refused contract priced anywhere but 50c shows an edge.

Blast radius today, measured on the live ledger 2026-09-18:

    directional        5865      <- routes through PredictionQualityGate
    weather_baseline   1775      <- record-only, quantity=0

so the five strategies below have produced ZERO rows and nothing is being mispriced
right now. That is a fact about wiring, not a property of the code, and this PR makes
the refusal fire for EVERY contract whenever the ladder is unregistered. The protection
on the live path is also incidental: the gate's confidence floor (Check 2) catches
confidence=0.0, not any statement that the model declined.

So the refusal states itself (`should_trade=False`, the gate's Check 1) and each
strategy checks it.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy
from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader
from sibyl.domains.weather.precip_timing import PrecipTimingConfig, PrecipTimingScanner

# The exact shape predict_full returns when it cannot place the contract.
REFUSAL = WeatherPredictionModel._no_prediction("cell_unplaceable")


def _registry_returning(prediction: dict) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "CHI",
        "target_date": "2026-01-15",
        "threshold": 35,
        "year": 2026,
        "direction": "T",
        "game_key": "2026-01-15-CHI-daily_high-35",
    }
    registry.parse_contract.return_value = metadata

    model = MagicMock()
    model.predict_full.return_value = prediction
    registry.get_model_for_contract.return_value = model

    hrrr = MagicMock()
    hrrr.forecast_high_f = 42.0
    hrrr.forecast_low_f = 22.0
    hrrr.wind_speed_max_mph = 20.0

    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {
        "forecast_high_f": 35.0,
        "forecast_low_f": 20.0,
        "hrrr": hrrr,
        "precip_prob": 0.5,
    }
    registry.get_plugin_by_name.return_value = plugin
    return registry


def _market_data(yes_bid: int = 10, yes_ask: int = 14) -> MagicMock:
    """Priced FAR from 50c, so a 0.5 refusal shows a ~38c edge if it leaks through."""
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


STRATEGIES = [
    (CycleSniperStrategy, CycleSniperConfig),
    (HRRROverrideStrategy, HRRROverrideConfig),
    (CrossCityPairTrader, CrossCityPairConfig),
    (PrecipTimingScanner, PrecipTimingConfig),
]


class TestTheRefusalContract:
    def test_a_refusal_declares_itself_not_tradeable(self) -> None:
        """`should_trade=False` is the STATEMENT; confidence=0.0 is a side effect.

        PredictionQualityGate Check 1 blocks `should_trade=False` explicitly, and its
        Check 2 blocks `confidence <= 1e-6`. Relying on Check 2 means a future change
        that gives a refusal a nonzero confidence would silently start trading it.
        """
        assert REFUSAL["should_trade"] is False
        assert REFUSAL["skip_reason"] == "cell_unplaceable"
        assert REFUSAL["confidence"] == 0.0

    def test_the_quality_gate_blocks_a_refusal_on_the_should_trade_check(self) -> None:
        from sibyl.risk.prediction_quality_gate import PredictionQualityGate

        result = PredictionQualityGate().check(REFUSAL, context={"data_freshness": {}})
        assert not result.passed
        assert "should_trade" in str(result.reason).lower()


class TestNoStrategyTradesARefusal:
    @pytest.mark.anyio
    @pytest.mark.parametrize(("cls", "cfg"), STRATEGIES, ids=lambda x: getattr(x, "__name__", x))
    async def test_a_refused_contract_produces_no_signal(self, cls, cfg) -> None:
        """MEASURED COVERAGE, so this does not read as stronger than it is.

        Reverting the guard makes CycleSniperStrategy and HRRROverrideStrategy FAIL here;
        they are the two this proves. CrossCityPairTrader and PrecipTimingScanner return
        `[]` with or without it, because these mocks bail earlier in those two (the pair
        trader wants a second city, the precip scanner a precip contract). Their guard is
        real but unexercised — driving them needs fixtures this file does not build, and
        calling all four "covered" would be the vacuous-test shape this PR exists to
        remove.
        """
        strategy = cls(config=cfg(bankroll_cents=100_000), registry=_registry_returning(REFUSAL))
        signals = await strategy.on_market_data("KXHIGHCHI-26JAN15-T35", _market_data())
        assert signals == [], f"{cls.__name__} traded a refusal: {signals}"

    @pytest.mark.anyio
    async def test_the_control_still_trades_a_real_prediction(self) -> None:
        """Proves the harness can emit a signal at all — otherwise the test above is vacuous.

        Without this, deleting the refusal guard entirely would still leave the suite green
        if these mocks simply never produce signals.
        """
        live = {"probability": 0.92, "confidence": 0.8, "lead_days": 1, "nwp_disagreement_f": 5.0}
        strategy = CycleSniperStrategy(
            config=CycleSniperConfig(bankroll_cents=100_000),
            registry=_registry_returning(live),
        )
        signals = await strategy.on_market_data("KXHIGHCHI-26JAN15-T35", _market_data())
        assert signals, "the harness cannot emit a signal, so the refusal tests prove nothing"


def test_is_tradeable_narrows_only_the_true_branch() -> None:
    """`TypeGuard`, never `TypeIs`: False does not mean None, because a refusal IS a dict.

    `TypeIs[dict]` on a `dict | None` argument narrows the False branch to the complement,
    `None`. mypy then reads every refusal branch as `p: None`, marks code there that handles
    the refusal dict — logging its `skip_reason` — unreachable, and stops checking it. It
    was accepted without complaint, which is exactly why this pin exists: a type checker
    that is satisfied is not the same as an annotation that is sound.
    """
    from typing import Any, TypeGuard, get_args, get_origin, get_type_hints

    from sibyl.domains.weather.model import is_tradeable

    hint = get_type_hints(is_tradeable)["return"]
    assert get_origin(hint) is TypeGuard
    # The ARGUMENT too: `TypeGuard[Any]` keeps the origin and narrows to nothing useful.
    assert get_args(hint) == (dict[str, Any],), hint
