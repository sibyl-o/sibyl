"""The economics contract terms are the VENUE's, read from its own records.

VENUE_RECORDS below are copied from Kalshi's public trade-api/v2 on 2026-10-12
(``/markets/<ticker>`` and ``/historical/markets/<ticker>``). Every case here asks:
does our rule give the verdict the venue gave, or would give, for this value?
"""

from __future__ import annotations

import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from sibyl.domains.economics.model import EconomicsPredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.venue_terms import (
    POINT_STRIKE_TYPES,
    pricing_threshold,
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
    # 1.50014 is what GDPC1 levels gave this repo; it recorded YES.
    observed = 1.500143799414566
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
    # on the rounded value. They must be the same event at every x.
    for strike in strikes:
        cut = pricing_threshold(ctype, direction, strike)
        for i in range(-40, 41):
            x = strike + i * unit / 20 + 1e-7
            if abs(x - cut) < 1e-6:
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
    assert published_value("fed_decision", 25.0) == 25.0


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


def test_the_model_prices_the_shifted_cut_point(monkeypatch):
    model = EconomicsPredictionModel()
    seen: list[tuple] = []

    def capture(indicator, features, threshold, direction):
        seen.append((indicator, threshold, direction))
        return 0.4

    monkeypatch.setattr(model, "_predict_distribution", capture)
    model.predict(
        "KXCPI-26SEP-T0.2",
        _parse("KXCPI-26SEP-T0.2"),
        macro=_macro(),
        as_of=datetime(2026, 10, 1, tzinfo=UTC),
    )
    assert seen == [("CPI", pytest.approx(0.25), "above")]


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
