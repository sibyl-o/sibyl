"""The economics contract terms are the VENUE's, read from its own records.

VENUE_RECORDS below are copied from Kalshi's public trade-api/v2 on 2026-10-12
(``/markets/<ticker>`` and ``/historical/markets/<ticker>``). Every case here asks:
does our rule give the verdict the venue gave, or would give, for this value?
"""

from __future__ import annotations

import math
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.economics.model import EconomicsPredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.release_calendar import FOMC_MEETINGS
from sibyl.domains.economics.venue_terms import (
    POINT_STRIKE_TYPES,
    pricing_threshold,
    published_cpi_change,
    published_value,
    venue_outcome,
)

REPO = Path(__file__).resolve().parents[4]

VENUE_RECORDS = {
    "KXGDP-26JUL30-T1.5": {
        "strike_type": "greater",
        "floor_strike": 1.5,
        "status": "finalized",
        "result": "no",
        "expiration_value": "1.5",
        "rules_primary": (
            "If real GDP (as measured by the BEA's seasonally adjusted and annualized "
            "Advance Estimate) increases by more than 1.5, then the market resolves to Yes."
        ),
    },
    "KXCPI-26SEP-T0.2": {
        "strike_type": "greater",
        "floor_strike": 0.2,
        "rules_primary": (
            "If the Consumer Price Index (CPI) increases by more than 0.2% (single-decimal) "
            "in September 2026, then the market resolves to Yes."
        ),
    },
    "KXPAYROLLS-26OCT-T50000": {
        "strike_type": "greater",
        "floor_strike": 50000,
        "rules_primary": (
            "If the increase in total non-farm payroll employment is above 50000 as reported "
            "by the Bureau of Labor Statistics Monthly Employment Situation Report for the "
            "month of October 2026, then the market resolves to Yes."
        ),
    },
    "KXRATECUTCOUNT-26DEC31-T2": {
        "strike_type": "between",
        "floor_strike": 2,
        "cap_strike": 2,
        "yes_sub_title": "Exactly 2 cuts",
    },
}


def _parse(cid: str):
    meta = EconomicsContractParser().parse(cid)
    assert meta is not None, cid
    return meta


def test_the_settled_gdp_market_gets_the_venue_verdict():
    record = VENUE_RECORDS["KXGDP-26JUL30-T1.5"]
    meta = _parse("KXGDP-26JUL30-T1.5")
    # What GDPC1 gave this repo (the realized_value on gmk's ledger rows); it recorded YES.
    observed = 1.5001516732581655
    assert published_value(meta.contract_type, observed) == float(record["expiration_value"])
    verdict = venue_outcome(
        meta.contract_type, meta.extra["direction"], meta.extra["threshold"], observed
    )
    assert verdict is (record["result"] == "yes")


@pytest.mark.parametrize(
    ("cid", "actual", "yes"),
    [
        # CPI: "more than 0.2% (single-decimal)".
        ("KXCPI-26SEP-T0.2", 0.2, False),
        ("KXCPI-26SEP-T0.2", 0.2499, False),
        ("KXCPI-26SEP-T0.2", 0.25, True),
        ("KXCPI-26SEP-T0.2", 0.3, True),
        # Payrolls: "above 50000" (the parser's threshold is 50 thousand).
        ("KXPAYROLLS-26OCT-T50000", 50.0, False),
        ("KXPAYROLLS-26OCT-T50000", 50.4, False),
        ("KXPAYROLLS-26OCT-T50000", 51.0, True),
        # Rate cuts: "Exactly N cuts".
        ("KXRATECUTCOUNT-26DEC31-T2", 1.0, False),
        ("KXRATECUTCOUNT-26DEC31-T2", 2.0, True),
        ("KXRATECUTCOUNT-26DEC31-T2", 3.0, False),
    ],
)
def test_each_series_settles_on_the_venue_rule(cid, actual, yes):
    record = VENUE_RECORDS[cid]
    meta = _parse(cid)
    if record["strike_type"] == "between":
        assert record["floor_strike"] == record["cap_strike"] == meta.extra["threshold"]
        assert meta.contract_type in POINT_STRIKE_TYPES
    else:
        assert record["strike_type"] == "greater"
        assert meta.extra["direction"] == "above"
    assert (
        venue_outcome(meta.contract_type, meta.extra["direction"], meta.extra["threshold"], actual)
        is yes
    )


@pytest.mark.parametrize(
    ("ctype", "unit", "strikes"),
    [
        ("cpi", 0.1, [-0.1, 0.0, 0.1, 0.2, 0.3]),
        ("gdp", 0.1, [0.5, 1.0, 1.5, 2.0]),
        ("payrolls", 1.0, [0.0, 50.0, 100.0]),
    ],
)
@pytest.mark.parametrize("direction", ["above", "below"])
def test_the_model_cut_point_prices_the_event_the_settler_scores(ctype, unit, strikes, direction):
    # The model prices P(x >= cut) (or x < cut); the settler scores the venue rule
    # on the rounded value. They must be the same event at every x, the cut itself and
    # its neighbouring floats included.
    for strike in strikes:
        cut = pricing_threshold(ctype, direction, strike)
        xs = [strike + i * unit / 20 + 1e-7 for i in range(-40, 41)]
        xs += [cut, math.nextafter(cut, -math.inf), math.nextafter(cut, math.inf)]
        for x in xs:
            if x == cut and cut < 0:
                # ROUND_HALF_UP's tie at a negative midpoint: the one documented
                # exception (pricing_threshold's docstring); no listed strike reaches it.
                continue
            expected = x >= cut if direction == "above" else x < cut
            assert venue_outcome(ctype, direction, strike, x) is expected, (
                ctype,
                direction,
                strike,
                x,
            )


def test_a_type_without_a_published_precision_is_unchanged():
    assert pricing_threshold("rate_cuts", "above", 2.0) == 2.0
    assert pricing_threshold("FED_DECISION", "above", 25.0) == 25.0
    assert published_value("fed_decision", 25.0) == 25.0


def test_the_cut_point_carries_no_binary_artifact():
    # 0.2 - 0.05 in floats is 0.15000000000000002; x = 0.15 publishes as 0.2 (NO on
    # "below 0.2"), so the cut must be exactly 0.15.
    assert pricing_threshold("cpi", "below", 0.2) == 0.15
    assert pricing_threshold("cpi", "above", 0.2) == 0.25
    assert pricing_threshold("gdp", "above", 1.5) == 1.55
    assert pricing_threshold("payrolls", "above", 50.0) == 50.5


def test_published_value_takes_numpy_scalars_and_passes_non_finite_through():
    assert published_value("cpi", np.float64(0.25)) == 0.3
    assert math.isinf(published_value("cpi", math.inf))
    assert math.isnan(published_value("gdp", math.nan))


@pytest.mark.parametrize(
    ("curr", "prev", "published"),
    [
        # Exactly +0.25%: publishes 0.3. The float quotient is 0.24999999999999592.
        (280.700, 280.000, 0.3),
        (300.600, 300.000, 0.2),
        # Three-decimal indexes only: CPIAUCSL carries three, and a fourth digit
        # would be re-quantized away (300.7497 -> 300.750 -> +0.25%, 0.3).
        (300.749, 300.000, 0.2),
        (299.400, 300.000, -0.2),
    ],
)
def test_the_cpi_change_rounds_three_decimal_indexes_half_up(curr, prev, published):
    assert published_cpi_change(curr, prev) == published


def test_a_degenerate_cpi_input_is_never_a_verdict():
    assert math.isnan(published_cpi_change(math.nan, 280.0))
    assert math.isnan(published_cpi_change(280.0, 0.0004))


def _macro(n: int = 60) -> dict[str, pd.DataFrame]:
    ts = pd.to_datetime(
        [datetime(2026, 8, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)], utc=True
    )
    return {
        sid: pd.DataFrame({"timestamp": ts, "value": [v] * n})
        for sid, v in {
            "DFF": 4.25,
            "DGS10": 4.1,
            "DGS2": 3.9,
            "VIXCLS": 17.0,
            "DTWEXBGS": 120.0,
        }.items()
    }


@pytest.mark.parametrize(
    ("cid", "indicator", "cut"),
    [
        # KXCPI left this list with #2593: it settles on the MoM change and every CPI
        # path is YoY, so the model refuses it before any cut-point is priced (the
        # test below). pricing_threshold's CPI arithmetic is pinned on its own above.
        ("KXGDP-26OCT30-T1.5", "GDP", 1.55),
        ("KXPAYROLLS-26OCT-T50000", "PAYROLLS", 50.5),
    ],
)
def test_the_model_prices_the_shifted_cut_point(monkeypatch, cid, indicator, cut):
    model = EconomicsPredictionModel()
    seen: list[tuple] = []

    def capture(indicator, features, threshold, direction):
        seen.append((indicator, threshold, direction))
        return 0.4

    monkeypatch.setattr(model, "_predict_distribution", capture)
    model.predict(cid, _parse(cid), macro=_macro(), as_of=datetime(2026, 10, 1, tzinfo=UTC))
    assert seen == [(indicator, cut, "above")]


def test_a_kxcpi_strike_never_reaches_a_pricing_path(monkeypatch):
    from sibyl.domains.base import PredictionRefusedError

    model = EconomicsPredictionModel()
    seen: list[tuple] = []

    def capture(indicator, features, threshold, direction):
        seen.append((indicator, threshold, direction))
        return 0.4

    monkeypatch.setattr(model, "_predict_distribution", capture)
    cid = "KXCPI-26SEP-T0.2"
    with pytest.raises(PredictionRefusedError, match="settles=cpi_mom_pct"):
        model.predict(cid, _parse(cid), macro=_macro(), as_of=datetime(2026, 10, 1, tzinfo=UTC))
    assert seen == []


def test_the_curated_list_carries_no_series_the_model_misprices():
    # model._predict_rate_cuts prices N-or-more; the venue lists Exactly-N. Until
    # the model prices a point mass, no point-strike series may be listed.
    config = tomllib.loads((REPO / "configs" / "paper_economics.toml").read_text())
    contract_ids = config["trader"]["contract_ids"]
    assert contract_ids
    for cid in contract_ids:
        meta = _parse(cid)
        assert meta.contract_type not in POINT_STRIKE_TYPES, cid
        if meta.contract_type != "fed_decision":
            assert meta.extra.get("threshold") is not None, cid


def test_each_listed_fed_decision_is_a_meeting_on_the_calendar():
    # The 07-16 list rotted because hand-listed dates drifted; pin each FOMC ticker's
    # month to an announcement day in release_calendar.FOMC_MEETINGS.
    config = tomllib.loads((REPO / "configs" / "paper_economics.toml").read_text())
    months = {
        "JAN": 1,
        "FEB": 2,
        "MAR": 3,
        "APR": 4,
        "MAY": 5,
        "JUN": 6,
        "JUL": 7,
        "AUG": 8,
        "SEP": 9,
        "OCT": 10,
        "NOV": 11,
        "DEC": 12,
    }
    fed = [c for c in config["trader"]["contract_ids"] if c.startswith("KXFEDDECISION-")]
    assert fed
    for cid in fed:
        event = cid.split("-")[1]
        year, month = 2000 + int(event[:2]), months[event[2:]]
        assert any(d.month == month for d in FOMC_MEETINGS.get(year, ())), cid
