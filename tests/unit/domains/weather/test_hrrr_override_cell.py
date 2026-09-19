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

EVENT = "KXHIGHCHI-26JAN15"
# less 70 | [70,71] | [72,73] | [74,75] | [76,77] | greater 77
LADDER = [70.0, 70.5, 72.5, 74.5, 76.5, 77.0]


def _registry(strike: float, *, hrrr_high: float, gfs_high: float) -> MagicMock:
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
        "probability": 0.0,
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


def _blended(strike: float, *, hrrr_high: float, gfs_high: float) -> float | None:
    """The strategy's blended probability for one leg, read off the emitted signal."""
    import asyncio

    strategy = HRRROverrideStrategy(
        config=HRRROverrideConfig(bankroll_cents=100_000, min_edge_cents=1),
        registry=_registry(strike, hrrr_high=hrrr_high, gfs_high=gfs_high),
    )
    md = MagicMock()
    md.yes_bid_cents, md.yes_ask_cents, md.last_price_cents = 50, 52, 51
    letter = "T" if float(strike).is_integer() else "B"
    label = int(strike) if float(strike).is_integer() else strike
    signals = asyncio.run(strategy.on_market_data(f"{EVENT}-{letter}{label}", md))
    if not signals:
        return None
    # `model_prob` is a top-level Signal field, not a metadata key.
    return float(signals[0].model_prob)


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
