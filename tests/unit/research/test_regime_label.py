"""tests/unit/research/test_regime_label.py — macro_v1 fail-closed regime label."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from sibyl.research.regime_label import (
    MACRO_V1_TAXONOMY,
    compute_macro_v1,
)


def _series(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime([p[0] for p in pairs], utc=True),
            "value": [p[1] for p in pairs],
        }
    )


def _macro(vix: float, oas: float, t10y2y: float = 0.5, day: str = "2026-08-24") -> dict:
    return {
        "VIXCLS": _series([(day, vix)]),
        "BAMLH0A0HYM2": _series([(day, oas)]),
        "T10Y2Y": _series([(day, t10y2y)]),
    }


def test_calm_inputs_label_risk_on():
    v = compute_macro_v1(
        _macro(vix=13.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities"
    )
    assert v.label == "risk_on"
    assert v.taxonomy == MACRO_V1_TAXONOMY
    assert v.reason == "ok"


def test_stressed_inputs_label_risk_off():
    v = compute_macro_v1(
        _macro(vix=30.0, oas=5.5), decision_date=date(2026, 8, 25), domain="crypto"
    )
    assert v.label == "risk_off"


def test_disagreeing_inputs_label_neutral():
    # VIX calm, credit stressed -> the two axes disagree -> neutral, not a coin flip.
    v = compute_macro_v1(
        _macro(vix=13.0, oas=5.5), decision_date=date(2026, 8, 25), domain="equities"
    )
    assert v.label == "neutral"


@pytest.mark.parametrize("domain", ["nhl", "mlb", "nfl", "weather"])
def test_non_financial_domains_are_not_applicable(domain):
    """A hockey model did not fail BECAUSE credit spreads widened."""
    v = compute_macro_v1(_macro(vix=30.0, oas=5.5), decision_date=date(2026, 8, 25), domain=domain)
    assert v.label is None
    assert v.reason == "regime_not_applicable"
    assert v.asof is None  # paired with label per the CHECK constraint


def test_missing_series_fails_closed_to_null():
    v = compute_macro_v1({}, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label is None
    assert v.reason == "regime_inputs_missing"


def test_none_macro_fails_closed_to_null():
    v = compute_macro_v1(None, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label is None
    assert v.reason == "regime_inputs_missing"


def test_stale_series_fails_closed_to_null():
    # Last observation is 2026-01-05; the decision is in August. Stale.
    v = compute_macro_v1(
        _macro(vix=13.0, oas=3.0, day="2026-01-05"),
        decision_date=date(2026, 8, 25),
        domain="equities",
    )
    assert v.label is None
    assert v.reason == "regime_inputs_stale"


def test_missing_non_gating_series_does_not_suppress_the_label():
    """REGRESSION: T10Y2Y is context, not a gate.

    MacroDataProvider.ALL_FRED_SERIES does not include T10Y2Y, so load() never
    returns it. An earlier revision required it and returned
    regime_inputs_missing for every date in history — the units guard caught it.
    """
    macro = {
        "VIXCLS": _series([("2026-08-24", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label == "risk_on"
    assert "T10Y2Y" not in v.inputs


def test_curve_is_derived_from_dgs10_minus_dgs2_when_t10y2y_is_absent():
    macro = {
        "VIXCLS": _series([("2026-08-24", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0)]),
        "DGS10": _series([("2026-08-24", 4.25)]),
        "DGS2": _series([("2026-08-24", 3.75)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label == "risk_on"
    assert v.inputs["T10Y2Y"] == pytest.approx(0.50)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_input_is_null_never_a_bucket(bad):
    """PANEL-FOUND, CONFIRMED: NaN silently became "neutral".

    Every comparison against NaN is False, so the value fell through every
    branch of _axis to the terminal `return "neutral"`. FRED series carry gaps,
    so this is reachable — and it is exactly the alpha_event_ledger.regime_id=1
    failure (a missing signal becoming a real bucket) that this module exists
    to prevent.
    """
    v = compute_macro_v1(
        _macro(vix=bad, oas=3.0), decision_date=date(2026, 8, 25), domain="equities"
    )
    assert v.label is None
    assert v.reason == "regime_inputs_missing"
    assert "VIXCLS" not in v.inputs


def test_non_finite_curve_is_dropped_not_recorded():
    macro = {
        "VIXCLS": _series([("2026-08-24", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0)]),
        "T10Y2Y": _series([("2026-08-24", float("nan"))]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label == "risk_on"
    assert "T10Y2Y" not in v.inputs


def test_freshness_is_time_maximal_not_positional():
    """An unsorted frame must not make a fresh series look stale."""
    macro = {
        "VIXCLS": _series([("2026-08-24", 13.0), ("2020-01-02", 13.0)]),  # newest FIRST
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0), ("2020-01-02", 3.0)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label == "risk_on", v.reason


def test_hysteresis_band_yields_null_not_a_flip():
    # VIX exactly on the calm cut (16.0) is inside the +/-5% band.
    v = compute_macro_v1(
        _macro(vix=16.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities"
    )
    assert v.label is None
    assert v.reason == "regime_boundary"


def test_reads_one_business_day_before_the_decision():
    """VIXCLS for day D is stamped D 00:00 but is D's CLOSE, published ~21:15 UTC.

    Reading as_of=D would leak up to ~21 hours of lookahead.
    """
    macro = {
        "VIXCLS": _series([("2026-08-24", 13.0), ("2026-08-25", 40.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0), ("2026-08-25", 9.0)]),
        "T10Y2Y": _series([("2026-08-24", 0.5), ("2026-08-25", 0.5)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    # Must see the 24th's calm values, NOT the 25th's panic values.
    assert v.label == "risk_on"
    assert v.asof == date(2026, 8, 24)


def test_asof_skips_the_weekend():
    # 2026-08-24 is a Monday; one business day back is Friday 2026-08-21.
    macro = {
        "VIXCLS": _series([("2026-08-21", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-21", 3.0)]),
        "T10Y2Y": _series([("2026-08-21", 0.5)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 24), domain="equities")
    assert v.asof == date(2026, 8, 21)


def test_point_in_time_appending_later_data_does_not_change_an_earlier_label():
    base = {
        "VIXCLS": _series([("2026-08-24", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0)]),
        "T10Y2Y": _series([("2026-08-24", 0.5)]),
    }
    before = compute_macro_v1(base, decision_date=date(2026, 8, 25), domain="equities")
    later = {
        "VIXCLS": _series([("2026-08-24", 13.0), ("2026-09-30", 55.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0), ("2026-09-30", 9.9)]),
        "T10Y2Y": _series([("2026-08-24", 0.5), ("2026-09-30", -0.9)]),
    }
    after = compute_macro_v1(later, decision_date=date(2026, 8, 25), domain="equities")
    assert before.label == after.label
    assert before.inputs_hash == after.inputs_hash


def test_inputs_hash_is_stable_and_changes_with_inputs():
    a = compute_macro_v1(
        _macro(vix=13.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities"
    )
    b = compute_macro_v1(
        _macro(vix=13.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities"
    )
    c = compute_macro_v1(
        _macro(vix=13.5, oas=3.0), decision_date=date(2026, 8, 25), domain="equities"
    )
    assert a.inputs_hash == b.inputs_hash
    assert a.inputs_hash != c.inputs_hash


def test_label_and_asof_are_always_paired():
    """The DB CHECK is (label IS NULL) = (asof IS NULL); the producer must honour it."""
    cases = [
        compute_macro_v1(None, decision_date=date(2026, 8, 25), domain="equities"),
        compute_macro_v1(_macro(13.0, 3.0), decision_date=date(2026, 8, 25), domain="nhl"),
        compute_macro_v1(_macro(13.0, 3.0), decision_date=date(2026, 8, 25), domain="equities"),
        compute_macro_v1(_macro(16.0, 3.0), decision_date=date(2026, 8, 25), domain="equities"),
    ]
    for v in cases:
        assert (v.label is None) == (v.asof is None)
