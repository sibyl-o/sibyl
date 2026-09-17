"""A historical CPI decision cannot borrow revised inputs or its own outcome."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from sibyl.domains.economics.backtest import EconomicsBacktester
from sibyl.domains.economics.data.official_releases import parse_cpi_release
from sibyl.domains.economics.data.vintage_archive import (
    VintageArchive,
    make_capture,
    request_parameters,
)
from sibyl.domains.economics.historical_context import CPI_SERIES, CPIHistoricalContext
from sibyl.domains.economics.model import EconomicsPredictionModel


def releases():
    rows = []
    for month, period, release_date, stamp in [
        (6, "JUNE", "July 15, 2025", "07152025"),
        (7, "JULY", "August 12, 2025", "08122025"),
    ]:
        html = f"""<pre>Transmission of material in this release is embargoed until
        8:30 a.m. (ET) Tuesday, {release_date}
        CONSUMER PRICE INDEX - {period} 2025
        The Consumer Price Index for All Urban Consumers (CPI-U) increased 0.2 percent
        on a seasonally adjusted basis in {period.title()}.</pre>"""
        row = parse_cpi_release(
            html, f"https://www.bls.gov/news.release/archives/cpi_{stamp}.htm", 2025, month
        )
        assert row is not None
        rows.append(row)
    return rows


def context(tmp_path):
    archive = VintageArchive(tmp_path)
    vintage = date(2025, 8, 11)
    for series in CPI_SERIES:
        request = request_parameters(series, vintage)
        raw = json.dumps(
            {
                "realtime_start": str(vintage),
                "realtime_end": str(vintage),
                "units": "lin",
                "output_type": 1,
                "count": 1,
                "offset": 0,
                "observations": [
                    {
                        "date": str(vintage),
                        "value": "3.5",
                        "realtime_start": str(vintage),
                        "realtime_end": str(vintage),
                    }
                ],
            }
        ).encode()
        archive.store(make_capture(request, raw, captured_at=datetime(2026, 9, 17, tzinfo=UTC)))
    return CPIHistoricalContext(releases(), archive)


def event():
    return EconomicsBacktester.generate_cpi_events([releases()[1]], thresholds=[0.1])[0]


def test_original_prior_and_per_decision_vintage_reach_real_model(tmp_path):
    history = context(tmp_path)
    inputs = history.for_event(event())
    assert inputs["cpi_prior_release"].month == 6
    assert inputs["historical_macro_provenance"]["vintage_date"] == "2025-08-11"
    result = EconomicsBacktester(EconomicsPredictionModel()).run(
        [event()], historical_context=history
    )
    assert result.n_events == 1
    assert result.input_basis == "original_cpi_and_fred_point_vintages"
    assert result.pnl_basis == "simulated_midpoints_without_execution_costs"
    assert result.historical_input_proofs[0]["prior_release_sha256"] == releases()[0].content_sha256


@pytest.mark.parametrize(
    "change",
    [
        {"outcome": 0},
        {"source_url": "https://example.invalid"},
        {"event_date": datetime(2025, 8, 12, 13, tzinfo=UTC)},
        {"target_contract": "annual_cpi"},
    ],
)
def test_wrong_outcome_source_target_or_decision_refuses(tmp_path, change):
    with pytest.raises(ValueError):
        context(tmp_path).for_event(replace(event(), **change))


def test_missing_macro_vintage_is_not_silently_skipped(tmp_path):
    history = CPIHistoricalContext(releases(), VintageArchive(tmp_path))
    with pytest.raises(FileNotFoundError):
        EconomicsBacktester(EconomicsPredictionModel()).run([event()], historical_context=history)


def test_shared_current_context_cannot_mix_with_historical_inputs(tmp_path):
    with pytest.raises(ValueError):
        EconomicsBacktester(EconomicsPredictionModel()).run(
            [event()], historical_context=context(tmp_path), macro_context={"macro": {}}
        )


def test_ordinary_research_backtest_discloses_unverified_inputs():
    result = EconomicsBacktester(EconomicsPredictionModel()).run([])
    assert result.input_basis == "unverified_shared_or_default_inputs"
    assert result.historical_input_proofs == []


def test_training_payload_has_cutoff_and_same_features_as_serving(tmp_path):
    history = context(tmp_path)
    from sibyl.domains.economics.features import EconomicsFeatureExtractor

    payload = history.training_payload(datetime(2025, 9, 1, tzinfo=UTC))
    inputs = history.for_event(event())
    features = EconomicsFeatureExtractor().extract(
        inputs["macro"],
        event().event_date,
        cpi_reference_period=(2025, 7),
        cpi_prior_release=inputs["cpi_prior_release"],
    )
    assert payload["rows"][0]["features"] == {
        name: features[name] for name in payload["feature_names"]
    }
    assert payload["trained_through"] == "2025-08-12T12:30:00+00:00"
    assert payload["fit_before"] == "2025-09-01T00:00:00+00:00"
    assert payload["rows"][0]["value"] == 0.2
    assert len(payload["input_sha256"]) == 64
    with pytest.raises(ValueError, match="no eligible"):
        history.training_payload(datetime(2025, 8, 12, 12, 30, tzinfo=UTC))
