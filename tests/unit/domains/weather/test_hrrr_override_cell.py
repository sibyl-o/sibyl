"""HRRR must estimate the SAME event the contract settles on.

`hrrr_override` builds its own probability from the HRRR forecast with a normal CDF at
the contract's strike:

    hrrr_prob = P(high > threshold)          # hrrr_override.py, since 36ee9176d

and blends it with the base model's number. It has NEVER read the leg's direction —
`grep -c direction` on main is 0 — so it has always priced every leg as an exceedance at
its own strike. That was wrong before this PR and wrong in a different way after it:

    on main   B leg: base = 1 - P(high > t) = P(high <= t), blended with P(high > t)
                     -> a probability blended with its own COMPLEMENT
    after     any leg: base = a CELL MASS, blended with an exceedance
                     -> two different quantities entirely

B contracts are 1,376 of 1,952 weather contracts, so the main-branch version was wrong
for ~70% of the book. It has never traded: the ledger is `directional` 5,865 +
`weather_baseline` 1,775, and all five weather strategies sit at zero rows.

The fix is not a new idea — it is the same partition the model now uses. HRRR gets the
contract's cut points and evaluates its own distribution on that cell.
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

EVENT = "KXHIGHCHI-26JAN15"
# less 70 | [70,71] | [72,73] | [74,75] | [76,77] | greater 77
LADDER = [70.0, 70.5, 72.5, 74.5, 76.5, 77.0]


def _registry(
    strike: float, *, hrrr_high: float, gfs_high: float, base_prob: float = 0.0
) -> MagicMock:
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    ladder_cache.register("CHI", "2026-01-15", "daily_high", LADDER)

    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "CHI",
        "target_date": "2026-01-15",
        "threshold": strike,
        "direction": "T" if float(strike).is_integer() else "B",
        "year": 2026,
    }
    registry.parse_contract.return_value = metadata

    model = MagicMock()
    # A base model that is CERTAIN this cell is dead. Any leak of an exceedance-shaped
    # HRRR number past the 0.2 base weight shows up as a large blended probability.
    model.predict_full.return_value = {
        "probability": base_prob,
        "confidence": 0.8,
        "lead_days": 1,
        "nwp_disagreement_f": 8.0,
    }
    registry.get_model_for_contract.return_value = model

    hrrr = MagicMock()
    hrrr.forecast_high_f = hrrr_high
    hrrr.forecast_low_f = 20.0
    hrrr.wind_speed_max_mph = 10.0

    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {
        "forecast_high_f": gfs_high,
        "forecast_low_f": 20.0,
        "hrrr": hrrr,
    }
    registry.get_plugin_by_name.return_value = plugin
    return registry


def _signal(
    strike: float,
    *,
    hrrr_high: float,
    gfs_high: float,
    base_prob: float = 0.0,
    hrrr_weight: float = 0.8,
) -> Signal | None:
    """The one signal the strategy emits for one leg, or None."""
    import asyncio

    strategy = HRRROverrideStrategy(
        config=HRRROverrideConfig(
            bankroll_cents=100_000, min_edge_cents=1, hrrr_weight=hrrr_weight
        ),
        registry=_registry(strike, hrrr_high=hrrr_high, gfs_high=gfs_high, base_prob=base_prob),
    )
    md = MagicMock()
    md.yes_bid_cents, md.yes_ask_cents, md.last_price_cents = 50, 52, 51
    letter = "T" if float(strike).is_integer() else "B"
    label = int(strike) if float(strike).is_integer() else strike
    signals = asyncio.run(strategy.on_market_data(f"{EVENT}-{letter}{label}", md))
    return signals[0] if signals else None


def _blended(
    strike: float, *, hrrr_high: float, gfs_high: float, base_prob: float = 0.0
) -> float | None:
    """The strategy's blended P(YES) for one leg, read off the emitted signal."""
    signal = _signal(strike, hrrr_high=hrrr_high, gfs_high=gfs_high, base_prob=base_prob)
    # `forecast_prob`, not `model_prob`: model_prob is SIDE-RELATIVE, so on a NO leg it is
    # 1 - P(YES) (#2165).
    return None if signal is None else float(signal.metadata["forecast_prob"])


def test_an_interval_is_not_priced_as_an_exceedance() -> None:
    """`B70.5` is [70,71]. A 95F HRRR forecast must put ~0 on it, not ~1.

    The exceedance reading gives P(high > 70.5) ~= 1.0 for a 95F forecast — a two-degree
    bracket at near certainty on a 95-degree day, which is the letter bug's signature.
    """
    blended = _blended(70.5, hrrr_high=95.0, gfs_high=75.0)
    assert blended is not None, "no signal emitted — the test cannot see the blend"
    assert blended < 0.10, f"P(70 <= high <= 71) at a 95F HRRR forecast is ~0, got {blended:.4f}"


def test_the_bottom_tail_is_not_priced_as_an_exceedance() -> None:
    """`T70` is the `less` tail: YES when the high is at or below 69F."""
    blended = _blended(70.0, hrrr_high=95.0, gfs_high=75.0)
    assert blended is not None, "no signal emitted — the test cannot see the blend"
    assert blended < 0.10, f"P(high <= 69) at a 95F HRRR forecast is ~0, got {blended:.4f}"


def test_the_top_tail_is_still_right() -> None:
    """The control: `T77` IS an exceedance, so the old reading was correct here."""
    blended = _blended(77.0, hrrr_high=95.0, gfs_high=75.0)
    assert blended is not None, "no signal emitted — the test cannot see the blend"
    # The blend caps at hrrr_weight (0.8) because this base model says 0.0, so the
    # control asserts the ceiling, not 1.0 — the point is that it is the ONLY leg up here.
    assert blended > 0.75, f"P(high >= 78) at a 95F HRRR forecast is ~1, got {blended:.4f}"


def test_the_hrrr_cells_of_one_event_total_one() -> None:
    """Whatever HRRR believes, it must believe a distribution over the partition."""
    from sibyl.domains.weather import ladder_cache
    from sibyl.domains.weather.hrrr_override import _hrrr_cell_probability

    ladder_cache.clear()
    ladder_cache.register("CHI", "2026-01-15", "daily_high", LADDER)
    total = sum(
        _hrrr_cell_probability(strike=s, event_strikes=LADDER, forecast_f=76.0, sigma=3.0)
        for s in LADDER
    )
    assert total == pytest.approx(1.0, abs=1e-9), f"HRRR cells total {total}, not 1"


def test_the_cell_helper_matches_a_hand_computed_normal() -> None:
    """Pins the arithmetic itself, not just its shape."""
    from sibyl.domains.weather.hrrr_override import _hrrr_cell_probability

    def survival(t: float, mu: float, sigma: float) -> float:
        return 0.5 * math.erfc((t - mu) / sigma / math.sqrt(2.0))

    got = _hrrr_cell_probability(strike=72.5, event_strikes=LADDER, forecast_f=76.0, sigma=3.0)
    want = survival(71.5, 76.0, 3.0) - survival(73.5, 76.0, 3.0)
    assert got == pytest.approx(want, abs=1e-12)


# A 95F forecast: HRRR puts ~all its mass on the top tail, and so does this base model.
_CONFIDENT_BASE = {70.0: 0.0, 70.5: 0.0, 72.5: 0.0, 74.5: 0.0, 76.5: 0.0, 77.0: 1.0}


def test_the_emitted_cells_of_one_event_total_one() -> None:
    """The partition invariant on the number the strategy EMITS, not on the helper.

    `test_the_hrrr_cells_of_one_event_total_one` is the control: it sums
    `_hrrr_cell_probability` BEFORE the blend, so it stayed green while the signals this
    strategy emitted summed to 1.04 — `_safe_clamp` floored every dead cell of a confident
    forecast at 0.01, `[.01, .01, .01, .01, .01, .99]`. That clamp is the one this PR removed
    from the model's cell path, left standing one layer downstream.
    """
    emitted = [
        _blended(s, hrrr_high=95.0, gfs_high=75.0, base_prob=_CONFIDENT_BASE[s]) for s in LADDER
    ]
    assert None not in emitted, f"a leg emitted no signal, so the sum cannot be read: {emitted}"
    total = sum(p for p in emitted if p is not None)
    assert total == pytest.approx(1.0, abs=1e-9), f"emitted cells total {total}: {emitted}"


def test_a_certain_dead_cell_still_trades_on_the_order_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Taking the floor off the BELIEF must not take it off the ORDER.

    `touchable_entry` refuses a probability of exactly 0 or 1 (Kelly at p=1 is 1.0 before
    any cap). An honest cell mass can be exactly 0 once erfc saturates, so if the floor
    moved nowhere the override would go silent on the cells it is most certain about. The
    floor belongs on the sizing input; the Signal carries what the strategy believes.
    """
    import sibyl.domains.weather.hrrr_override as hrrr_override

    monkeypatch.setattr(hrrr_override, "_hrrr_cell_probability", lambda **_: 0.0)
    signal = _signal(70.5, hrrr_high=95.0, gfs_high=75.0, base_prob=0.0)
    assert signal is not None, "a certain-dead cell against a 50c bid must still be sold"
    assert signal.side is Side.NO
    belief = signal.metadata["forecast_prob"]
    assert belief == 0.0, f"the Signal must carry the belief, got {belief}"
    assert signal.model_prob == 1.0, "side-relative: a certain-dead cell is a certain NO"
    # The order: NO costs 100 - bid = 50c, and its edge is taken against the FLOORED
    # probability (1c), because that is what sized it — not against the belief (0c, 50c
    # edge) and not against the mid (51c), which no order can capture.
    assert signal.price_cents == 50
    assert signal.edge_cents == 49, f"recorded edge is not the executed one: {signal.edge_cents}"
    assert signal.metadata["order_prob"] == pytest.approx(0.01)


def test_a_certain_live_cell_still_trades_on_the_order_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror: a belief of exactly 1 buys YES, sized against 0.99, carried as 1.0."""
    import sibyl.domains.weather.hrrr_override as hrrr_override

    monkeypatch.setattr(hrrr_override, "_hrrr_cell_probability", lambda **_: 1.0)
    signal = _signal(77.0, hrrr_high=95.0, gfs_high=75.0, base_prob=1.0)
    assert signal is not None, "a certain-live cell against a 52c ask must still be bought"
    assert signal.side is Side.YES
    assert signal.metadata["forecast_prob"] == 1.0
    assert signal.model_prob == 1.0
    assert signal.price_cents == 52
    assert signal.edge_cents == 47, f"recorded edge is not the executed one: {signal.edge_cents}"
    assert signal.metadata["order_prob"] == pytest.approx(0.99)


@pytest.mark.parametrize("weight", [1.25, -0.25, float("nan")])
def test_a_weight_outside_zero_one_is_rejected_at_construction(weight: float) -> None:
    """A weight outside [0, 1] extrapolates rather than blends. Caught at the blend alone,
    it is caught only sometimes: with EQUAL operands (hrrr = base = 0.5) any weight gives
    0.5 and trades on a nonsense configuration. The weight has to be refused where it is set.
    """
    with pytest.raises(ValueError, match="hrrr_weight"):
        HRRROverrideConfig(hrrr_weight=weight)


def test_a_blend_outside_zero_one_refuses() -> None:
    """The runtime guard still stands behind the config check (the dataclass is mutable).

    1.25 x ~1.0 - 0.25 x 0.0 = ~1.25 on the top tail. The clamp used to turn that into a
    confident 0.99 trade; without the guard a Signal would carry 1.25 as a probability.
    """
    import asyncio

    strategy = HRRROverrideStrategy(
        config=HRRROverrideConfig(bankroll_cents=100_000, min_edge_cents=1),
        registry=_registry(77.0, hrrr_high=95.0, gfs_high=75.0, base_prob=0.0),
    )
    strategy._config.hrrr_weight = 1.25  # bypasses construction-time validation
    md = MagicMock()
    md.yes_bid_cents, md.yes_ask_cents, md.last_price_cents = 50, 52, 51
    signals = asyncio.run(strategy.on_market_data(f"{EVENT}-T77", md))
    assert signals == [], f"an out-of-range blend traded: {signals}"
