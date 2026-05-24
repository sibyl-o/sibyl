"""Tests for ``sibyl.domains.equities.lead_time_signal``."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pytest

from sibyl.domains.equities.lead_time_signal import (
    LEAD_TIME_WEEKS_CAP,
    LeadTimeFeatures,
    extract_lead_time_features,
    parse_lead_time_from_text,
)

# ---------------------------------------------------------------- parse_lead_time_from_text


def test_parse_finds_week_lead_time_prefix():
    text = "Our suppliers operate with a lead time of 12 weeks."
    assert parse_lead_time_from_text(text) == 12.0


def test_parse_finds_month_lead_time_prefix():
    text = "Lead time of 6 months for HBM3e parts."
    weeks = parse_lead_time_from_text(text)
    # 6 months ≈ 26.07 weeks
    assert weeks == pytest.approx(6 * 4.345, abs=0.1)


def test_parse_finds_year_lead_time_prefix():
    text = "lead time of 1 year for capacity"
    weeks = parse_lead_time_from_text(text)
    assert weeks == 52.0


def test_parse_finds_quarter_lead_time():
    text = "lead time of 2 quarters"
    weeks = parse_lead_time_from_text(text)
    assert weeks == 26.0


def test_parse_finds_suffix_pattern():
    """\"52-week lead time\" pattern."""
    text = "We have a 52-week lead time on certain components."
    weeks = parse_lead_time_from_text(text)
    assert weeks == 52.0


def test_parse_takes_high_end_of_range():
    """Conservative: longer lead-time = more revenue locked in."""
    text = "Lead time of 12 to 18 months for HBM parts."
    weeks = parse_lead_time_from_text(text)
    assert weeks == pytest.approx(18 * 4.345, abs=0.5)


def test_parse_takes_longest_match():
    text = (
        "Standard parts have a lead time of 8 weeks. "
        "Custom HBM3e parts have a lead time of 12 months."
    )
    weeks = parse_lead_time_from_text(text)
    # 12 months ≈ 52.14 weeks beats 8
    assert weeks > 50.0


def test_parse_caps_at_104_weeks():
    text = "lead time of 5 years"  # would be 260 weeks → capped at 104
    weeks = parse_lead_time_from_text(text)
    assert weeks == LEAD_TIME_WEEKS_CAP


def test_parse_returns_nan_when_no_match():
    assert math.isnan(parse_lead_time_from_text("No relevant text here."))


def test_parse_empty_text_returns_nan():
    assert math.isnan(parse_lead_time_from_text(""))


def test_parse_handles_decimals():
    text = "lead time of 1.5 years"
    weeks = parse_lead_time_from_text(text)
    assert weeks == pytest.approx(78.0, abs=0.1)


# ---------------------------------------------------------------- extract_lead_time_features


def test_extract_with_llm_takes_precedence():
    """LLM value beats SEC text + supply-chain proxy."""
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 52},
        filing_text="lead time of 12 weeks",  # would give 12
        supply_chain={"supplier_dependency_score": 0.5},  # would give 26
    )
    assert out.llm_lead_time_weeks == 52.0
    assert out.source == "llm"


def test_extract_falls_back_to_sec_text():
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": None},
        filing_text="The supplier agreement has a lead time of 6 months.",
    )
    assert out.llm_lead_time_weeks == pytest.approx(26.07, abs=0.1)
    assert out.source == "sec_text"


def test_extract_falls_back_to_proxy():
    out = extract_lead_time_features(supply_chain={"supplier_dependency_score": 0.5})
    # 0.5 × 52 = 26 weeks
    assert out.llm_lead_time_weeks == 26.0
    assert out.source == "proxy"


def test_extract_no_sources_returns_nan():
    out = extract_lead_time_features()
    assert math.isnan(out.llm_lead_time_weeks)
    assert math.isnan(out.llm_lead_time_x_capex_ratio)
    assert out.source == "none"


def test_extract_llm_zero_falls_through():
    """LLM returning 0 means 'no binding lead-time' — fall through to next source."""
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 0},
        filing_text="lead time of 12 weeks",
    )
    # 0 is not in (0, CAP], so we move to SEC text
    assert out.llm_lead_time_weeks == 12.0
    assert out.source == "sec_text"


def test_extract_llm_above_cap_falls_through():
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 200},
        filing_text="lead time of 4 weeks",
    )
    # 200 > CAP, falls through
    assert out.llm_lead_time_weeks == 4.0
    assert out.source == "sec_text"


def test_extract_llm_non_numeric_falls_through():
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": "not a number"},
        filing_text="lead time of 4 weeks",
    )
    assert out.llm_lead_time_weeks == 4.0
    assert out.source == "sec_text"


def test_extract_ratio_uses_capex_revenue():
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 52},
        capex=10_000_000,
        revenue=100_000_000,
    )
    # 52 × (10M / 100M) = 5.2
    assert out.llm_lead_time_x_capex_ratio == pytest.approx(5.2, abs=0.001)


def test_extract_ratio_nan_when_revenue_zero():
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 52},
        capex=10_000_000,
        revenue=0,
    )
    assert out.llm_lead_time_weeks == 52.0
    assert math.isnan(out.llm_lead_time_x_capex_ratio)


def test_extract_ratio_nan_when_capex_missing():
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 52},
        revenue=100_000_000,
    )
    assert math.isnan(out.llm_lead_time_x_capex_ratio)


def test_extract_with_dataclass_llm_analysis():
    """LLM analysis can also be a dataclass-shaped object, not just a dict."""

    @dataclass
    class _Analysis:
        lead_time_weeks: int = 52

    out = extract_lead_time_features(llm_analysis=_Analysis())
    assert out.llm_lead_time_weeks == 52.0
    assert out.source == "llm"


def test_extract_supply_chain_dependency_zero_falls_through():
    out = extract_lead_time_features(supply_chain={"supplier_dependency_score": 0.0})
    assert math.isnan(out.llm_lead_time_weeks)
    assert out.source == "none"


def test_extract_supply_chain_dependency_nan_falls_through():
    out = extract_lead_time_features(supply_chain={"supplier_dependency_score": float("nan")})
    assert math.isnan(out.llm_lead_time_weeks)
    assert out.source == "none"


def test_extract_returns_frozen_features():
    out = extract_lead_time_features()
    assert isinstance(out, LeadTimeFeatures)
    with pytest.raises((AttributeError, TypeError)):
        out.source = "modified"  # type: ignore[misc]


def test_extract_mu_scenario_end_to_end():
    """The exact $MU scenario the operator described."""
    # LLM read the 10-K, found a 52-week binding on HBM3e supply.
    # Capex/revenue is high (capital intensive).
    out = extract_lead_time_features(
        llm_analysis={"lead_time_weeks": 52, "catalyst_present": True},
        capex=14_000_000_000,
        revenue=25_000_000_000,
    )
    assert out.llm_lead_time_weeks == 52.0
    assert out.source == "llm"
    # 52 × (14B / 25B) = 29.12
    assert out.llm_lead_time_x_capex_ratio == pytest.approx(29.12, abs=0.1)
