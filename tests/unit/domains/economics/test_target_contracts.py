"""Contract target identity must survive the real ticker parsing boundary."""

from __future__ import annotations

import pytest

from sibyl.domains.economics.parser import EconomicsContractParser


@pytest.mark.parametrize(
    "suffix,action,basis_points,comparison",
    [
        ("H0", "hold", 0, "equal"),
        ("H25", "hike", 25, "equal"),
        ("H26", "hike", 25, "greater"),
        ("C25", "cut", 25, "equal"),
        ("C26", "cut", 25, "greater"),
    ],
)
def test_fed_ticker_declares_exact_target(suffix, action, basis_points, comparison):
    meta = EconomicsContractParser().parse(f"KXFEDDECISION-26SEP-{suffix}")
    assert meta is not None
    assert meta.contract_type == "fed_decision"
    assert meta.extra["action"] == action
    assert meta.extra["basis_points"] == basis_points
    assert meta.extra.get("comparison") == comparison
    assert meta.extra.get("category") == suffix
    assert meta.extra.get("target_contract") == "us_fomc_target_range_change_bps_v1"


@pytest.mark.parametrize("strike", ["0.3", "-0.1", "+0.2"])
def test_cpi_ticker_declares_signed_monthly_reported_target(strike):
    meta = EconomicsContractParser().parse(f"KXCPI-26JUL-T{strike}")
    assert meta is not None
    assert meta.contract_type == "cpi"
    assert meta.extra["threshold"] == float(strike)
    assert meta.extra["direction"] == "above"
    assert meta.extra.get("comparison") == "greater"
    assert meta.extra.get("target_contract") == "us_cpi_u_sa_mom_pct_reported_1dp_v1"


@pytest.mark.parametrize(
    "ticker",
    [
        "KXFEDDECISION-26SEP-C1",
        "KXFEDDECISION-26SEP-C2",
        "KXFEDDECISION-26SEP-I1",
        "KXFEDDECISION-26SEP-H1",
        "KXFEDDECISION-26SEP-C0",
        "KXCPI-26JUL-B0.3",
        "KXCPI-26JUL",
        "KXCPI-26JUL-0.3",
    ],
)
def test_unsupported_legacy_target_is_recognized_but_not_priceable(ticker):
    parser = EconomicsContractParser()
    assert parser.can_handle(ticker)
    meta = parser.parse(ticker)
    assert meta is not None
    assert meta.extra.get("target_error") == "unsupported_contract"
    assert "target_contract" not in meta.extra


def test_annual_cpi_keeps_its_distinct_indicator():
    meta = EconomicsContractParser().parse("KXLCPIMAXYOY-27-P3")
    assert meta is not None
    assert meta.extra["indicator"] == "CPI_MAX_YOY"
    assert meta.extra["threshold"] == 3.0


def test_fed_predicates_form_one_partition_on_supported_policy_moves():
    from sibyl.domains.economics.targets import FED_CATEGORIES, fed_decision_matches

    for delta in range(-100, 101, 25):
        assert sum(fed_decision_matches(category, delta) for category in FED_CATEGORIES) == 1
    assert fed_decision_matches("C26", -50)
    assert not fed_decision_matches("C25", -50)


@pytest.mark.parametrize(
    "threshold,actual,expected", [(0.3, 0.3, False), (0.3, 0.4, True), (-0.1, -0.1, False)]
)
def test_cpi_payout_uses_the_reported_signed_value_and_strict_threshold(
    threshold, actual, expected
):
    from sibyl.domains.economics.targets import cpi_matches

    assert cpi_matches(threshold, actual) is expected


@pytest.mark.parametrize("actual", [0.333, float("nan"), float("inf")])
def test_non_reported_cpi_value_cannot_become_a_settlement(actual):
    from sibyl.domains.economics.targets import cpi_matches

    with pytest.raises(ValueError):
        cpi_matches(0.3, actual)


@pytest.mark.parametrize("strike,cutoff", [(0.3, 0.35), (0.31, 0.35), (0.29, 0.25), (-0.1, -0.05)])
def test_continuous_cpi_price_respects_one_decimal_reporting(strike, cutoff):
    from sibyl.domains.economics.targets import cpi_forecast_cutoff

    assert cpi_forecast_cutoff(strike) == pytest.approx(cutoff)


@pytest.mark.parametrize(
    "ticker,event_id",
    [
        ("KXCPI-26JUL-B0.3", "ECON:CPI:2026-07"),
        ("KXCPI-26JUL", "ECON:CPI:2026-07"),
        ("KXFEDDECISION-26SEP-C1", "ECON:FED_DECISION:2026-09"),
    ],
)
def test_unsupported_target_preserves_known_period_for_existing_exposure(ticker, event_id):
    from sibyl.domains.economics.model import EconomicsPredictionModel
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    metadata = EconomicsContractParser().parse(ticker)
    assert scalar_bracket_event_id(ticker) == event_id
    assert metadata.extra["target_error"] == "unsupported_contract"
    assert "target_contract" not in metadata.extra
    assert "threshold" not in metadata.extra
    prediction = EconomicsPredictionModel().predict_full(ticker, metadata)
    assert prediction["refusal_reason"] == "unsupported_contract"
    assert prediction["confidence"] == 0.0
