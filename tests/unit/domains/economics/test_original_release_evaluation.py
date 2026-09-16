"""Only explicit original monthly observations can create CPI evidence."""

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sibyl.domains.economics.backtest import EconomicsBacktester, EconomicsBacktestEvent
from sibyl.domains.economics.data.official_releases import parse_cpi_release
from sibyl.domains.economics.targets import FED_CATEGORIES


def _release():
    html = """<pre>8:30 a.m. (ET) Tuesday, August 12, 2025
    CONSUMER PRICE INDEX - JULY 2025
    The Consumer Price Index for All Urban Consumers (CPI-U) increased 0.2 percent
    on a seasonally adjusted basis in July.</pre>"""
    return parse_cpi_release(
        html, "https://www.bls.gov/news.release/archives/cpi_08122025.htm", 2025, 7
    )


def test_no_original_records_means_no_generated_cpi_evidence():
    assert EconomicsBacktester.generate_cpi_events() == []


def test_cpi_events_use_reported_monthly_strict_outcomes_and_no_outcome_derived_prices():
    release = _release()
    events = EconomicsBacktester.generate_cpi_events([release], thresholds=[0.1, 0.2, 0.3])
    assert [e.outcome for e in events] == [1, 0, 0]
    assert all(e.contract_id.startswith("KXCPI-25JUL-T") for e in events)
    assert {e.market_mid_cents for e in events} == {50}
    assert {e.event_date for e in events} == {release.published_at - timedelta(seconds=1)}
    assert all(e.source_url == release.source_url for e in events)


def test_each_historical_fed_meeting_has_the_modern_complete_partition():
    events = EconomicsBacktester.generate_fed_events()
    by_event = {}
    for event in events:
        group = by_event.setdefault(event.contract_id.rsplit("-", 1)[0], [])
        group.append(event)
    for group in by_event.values():
        assert {e.contract_id.rsplit("-", 1)[1] for e in group} == set(FED_CATEGORIES)
        assert sum(e.outcome for e in group) == 1


@pytest.mark.parametrize(
    "prediction",
    [
        {"probability": 0.5, "confidence": 0.0, "refusal_reason": "incompatible_target_artifact"},
        {"probability": float("nan"), "confidence": 0.7},
        {"probability": 1.5, "confidence": 0.7},
    ],
)
def test_refused_or_invalid_prediction_does_not_create_quality_or_pnl_evidence(prediction):
    model = SimpleNamespace(predict_full=lambda *a, **k: prediction)
    event = EconomicsBacktestEvent("KXCPI-25JUL-T0.2", 0, datetime(2025, 8, 12, 12, 29, tzinfo=UTC))
    result = EconomicsBacktester(model).run([event])
    assert result.n_events == 0
    assert result.trades == []
    assert result.by_indicator == {}


def test_prediction_exception_is_not_a_neutral_forecast():
    def fail(*args, **kwargs):
        raise ValueError("invalid artifact")

    model = SimpleNamespace(predict_full=fail)
    event = EconomicsBacktestEvent("KXCPI-25JUL-T0.2", 0, datetime(2025, 8, 12, 12, 29, tzinfo=UTC))
    assert EconomicsBacktester(model).run([event]).n_events == 0


@pytest.mark.parametrize(
    "corruption", [None, "value", "digest", "html", "target", "duplicate", "missing_source"]
)
def test_release_dataset_revalidates_source_instead_of_trusting_labels(tmp_path, corruption):
    from sibyl.domains.economics.data.official_releases import load_cpi_releases

    row = asdict(_release())
    row["published_at"] = row["published_at"].isoformat()
    if corruption == "value":
        row["value"] = 2.7
    elif corruption == "digest":
        row["content_sha256"] = "0" * 64
    elif corruption == "html":
        row["source_html"] += " CORRECTED RELEASE"
    elif corruption == "target":
        row["target_contract"] = "cpi_yoy"
    elif corruption == "missing_source":
        row.pop("source_html")
    rows = [row, row] if corruption == "duplicate" else [row]
    path = tmp_path / "releases.json"
    path.write_text(json.dumps(rows))
    if corruption is None:
        assert load_cpi_releases(path) == [_release()]
    else:
        with pytest.raises(ValueError):
            load_cpi_releases(path)


def test_valid_even_odds_forecast_is_scoreable_despite_zero_edge_confidence():
    model = SimpleNamespace(
        predict_full=lambda *a, **k: {
            "probability": 0.5,
            "confidence": 0.0,
            "model_type": "fed_category_rule_baseline",
        }
    )
    event = EconomicsBacktestEvent("KXFEDDECISION-25MAR-H0", 1, datetime(2025, 3, 19, tzinfo=UTC))
    result = EconomicsBacktester(model).run([event])
    assert result.n_events == 1
    assert result.brier_score == 0.25


def test_equivalent_offset_input_exports_source_canonical_utc(tmp_path):
    from sibyl.domains.economics.data.official_releases import load_cpi_releases

    row = asdict(_release())
    row["published_at"] = row["published_at"].astimezone(timezone(timedelta(hours=14))).isoformat()
    path = tmp_path / "offset-release.json"
    path.write_text(json.dumps([row]))
    loaded = load_cpi_releases(path)[0]
    assert loaded.published_at.tzinfo is UTC
    assert loaded.published_at.isoformat() == "2025-08-12T12:30:00+00:00"
