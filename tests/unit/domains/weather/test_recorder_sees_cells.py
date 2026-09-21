"""The baseline recorder must find a probability for every contract the model priced.

The cell rewrite gave `_ladder_memo` TWO entries per event whose keys differ only in
their last element: one priced at the contract STRIKES, one at the partition's
half-integer CUTS. `_weather_ladder_index` collapses memo keys on (city, date, metric)
and keeps the last writer — the cut ladder — after which `_probability_for` looked up
contract strike `70.5` in a grid of {69.5, 71.5, 73.5, 75.5, 77.5} and got `None`.

Every baseline observation silently became None: no rows, no error, in the one pass whose
entire job is measuring whether the model is any good. `weather_baseline` is 1,775 of the
7,640 weather ledger rows, so this is a measured, populated path, not a hypothetical one.

Driven through the REAL model and the REAL index function. A test that injects a memo
shape cannot catch this, because the memo shape IS the defect.
"""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.model import WeatherPredictionModel

EVENT = "KXHIGHCHI-26SEP18"
LADDER = [70.0, 70.5, 72.5, 74.5, 76.5, 77.0]


def _meta(threshold: float) -> ContractMetadata:
    return ContractMetadata(
        domain="weather",
        contract_type="daily_high",
        raw_id=f"{EVENT}-X{threshold}",
        extra={
            "city": "CHI",
            "target_date": "2026-09-18",
            "threshold": threshold,
            "direction": "T" if float(threshold).is_integer() else "B",
            "year": 2026,
        },
    )


@pytest.fixture
def priced() -> tuple[WeatherPredictionModel, list[float]]:
    """A model that has just priced a whole event, exactly as a predict loop leaves it."""
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    ladder_cache.register("CHI", "2026-09-18", "daily_high", LADDER)
    model = WeatherPredictionModel()
    cells = [
        float(model.predict_full(f"c{t}", _meta(t), forecast_high_f=76.5)["probability"])
        for t in LADDER
    ]
    try:
        yield model, cells
    finally:
        ladder_cache.clear()


def test_the_index_holds_every_contract_strike(priced) -> None:
    """The exact failure: contract strikes absent from the grid the index selected."""
    from sibyl.domains.weather import ladder_cache
    from sibyl.execution.live_trader import LiveTrader

    model, _ = priced
    index = LiveTrader._weather_ladder_index(None, model, ladder_cache.generation())
    assert index, "the recorder found no ladder at all for the generation just priced"

    entry = index.get(("CHI", "2026-09-18", "daily_high"))
    assert entry is not None, f"no entry for the event just priced; index keys={list(index)}"

    served = entry[0]
    missing = [t for t in LADDER if served.get(t) is None]
    assert not missing, f"contract strikes absent from the recorder's ladder: {missing}"


def test_the_recorded_number_is_the_one_the_book_acted_on(priced) -> None:
    """Not merely present — EQUAL to what predict_full returned.

    The strike ladder would satisfy the test above while holding SURVIVAL values, which
    is a different number for the same contract and the reason "is it present" is not a
    sufficient assertion here.
    """
    from sibyl.domains.weather import ladder_cache
    from sibyl.execution.live_trader import LiveTrader

    model, cells = priced
    index = LiveTrader._weather_ladder_index(None, model, ladder_cache.generation())
    served = index[("CHI", "2026-09-18", "daily_high")][0]

    for strike, acted_on in zip(LADDER, cells, strict=True):
        assert served[strike] == pytest.approx(acted_on, abs=1e-12), (
            f"strike {strike}: recorder has {served[strike]}, book acted on {acted_on}"
        )
    assert sum(served[t] for t in LADDER) == pytest.approx(1.0, abs=1e-9)
