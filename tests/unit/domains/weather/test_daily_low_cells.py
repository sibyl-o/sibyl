"""`daily_low` is a CDF, and the cell block differenced it as if it were a survival curve.

`_canonical_probability` returns the metric's canonical side:

    daily_high -> P(high > t)   DECREASING in t   (a survival function)
    daily_low  -> P(low  < t)   INCREASING in t   (a CDF)

`enforce_monotonicity` knows this and preserves each orientation. The cell block did not:
it computes `s_lo - s_hi` with outer values 1 and 0, which is only valid for a decreasing
survival curve. Measured against the real model before the fix, on the partition
[20, 20.5, 22.5, 24.5, 25]:

    low=  5F  cells=[0.0006 0.5000 0.5000 0.5000 1.0000]  sum=2.500633
    low= 40F  cells=[1.0000 0.5000 0.5000 0.5000 0.0006]  sum=2.500633

Both tails INVERTED — a 5F low puts 0.0006 on "at or below 19F" and 1.0 on "at or above
26F" — and every interval refused with `non_monotone_survival`, because an increasing
ladder trips the monotonicity check by construction.

This is latent, not live: all 7,640 weather rows in the ledger are `KXHIGH*` across five
cities (2084+1548+1355+1349+1304), zero `KXLOW`. It is still a real defect, and deleting
`TestContractDirection` removed the only daily_low semantic coverage this file restores.
"""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.model import WeatherPredictionModel

# less 20 | [20,21] | [22,23] | [24,25] | greater 25
LADDER = [20.0, 20.5, 22.5, 24.5, 25.0]


@pytest.fixture
def model() -> WeatherPredictionModel:
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    ladder_cache.register("CHI", "2026-01-15", "daily_low", LADDER)
    try:
        yield WeatherPredictionModel()
    finally:
        ladder_cache.clear()


def _meta(threshold: float) -> ContractMetadata:
    return ContractMetadata(
        domain="weather",
        contract_type="daily_low",
        raw_id=f"KXLOWCHI-26JAN15-X{threshold}",
        extra={
            "city": "CHI",
            "target_date": "2026-01-15",
            "threshold": threshold,
            "direction": "T" if float(threshold).is_integer() else "B",
            "year": 2026,
        },
    )


def _cells(model: WeatherPredictionModel, forecast_low_f: float) -> list[dict]:
    return [model.predict_full(f"c{t}", _meta(t), forecast_low_f=forecast_low_f) for t in LADDER]


def test_no_interval_refuses_on_a_daily_low_ladder(model) -> None:
    """A CDF read as a survival curve trips `non_monotone_survival` on every interval."""
    skips = [o.get("skip_reason") for o in _cells(model, 22.5)]
    assert skips == [None] * len(LADDER), f"daily_low intervals refused: {skips}"


def test_the_daily_low_cells_are_a_distribution(model) -> None:
    for forecast in (5.0, 22.5, 40.0):
        cells = [float(o["probability"]) for o in _cells(model, forecast)]
        assert all(c >= 0.0 for c in cells), f"negative cell at low={forecast}: {cells}"
        assert sum(cells) == pytest.approx(1.0, abs=1e-9), f"low={forecast}: {cells}"


def test_a_cold_low_puts_its_mass_on_the_BOTTOM_tail(model) -> None:
    """The inversion, stated as the thing that must not happen.

    `T20` is the `less` tail: it settles YES when the low is at or below 19F. A 5F low is
    far below that, so the mass belongs here — the broken code put 0.0006 on it and
    1.0000 on the top tail.
    """
    cells = [float(o["probability"]) for o in _cells(model, 5.0)]
    assert cells[0] > 0.9, f"a 5F low belongs at or below 19F: {cells}"
    assert cells[-1] < 0.1, f"a 5F low is not at or above 26F: {cells}"


def test_a_warm_low_puts_its_mass_on_the_TOP_tail(model) -> None:
    cells = [float(o["probability"]) for o in _cells(model, 40.0)]
    assert cells[-1] > 0.9, f"a 40F low belongs at or above 26F: {cells}"
    assert cells[0] < 0.1, f"a 40F low is not at or below 19F: {cells}"


def test_a_mid_low_puts_its_mass_on_the_containing_interval(model) -> None:
    """A 22.5F low sits in [22,23], the largest INTERVAL and the centre of the shape.

    Deliberately NOT "larger than either tail". The tails are unbounded — at sigma 4.5 a
    2-degree window cannot outweigh everything at or below 19F, and asserting it could
    was my error, not the model's. Measured: 0.2525 / 0.1596 / 0.1759 / 0.1596 / 0.2525,
    symmetric about the containing cell and summing to 1.
    """
    cells = [float(o["probability"]) for o in _cells(model, 22.5)]
    intervals = cells[1:-1]
    assert cells[2] == max(intervals), f"the containing interval is not the mode: {cells}"
    # A forecast at the centre of the ladder is symmetric about it.
    assert cells[0] == pytest.approx(cells[-1], abs=1e-6), f"asymmetric: {cells}"
    assert cells[1] == pytest.approx(cells[3], abs=1e-6), f"asymmetric: {cells}"
