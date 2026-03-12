"""Tests for FilingAnalyzer."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from sibyl.domains.equities.filing_analyzer import FilingAnalyzer


@pytest.fixture
def analyzer() -> FilingAnalyzer:
    return FilingAnalyzer()


@pytest.fixture
def as_of() -> datetime:
    return datetime(2026, 3, 1, tzinfo=timezone.utc)


def _make_filings(
    as_of: datetime,
    form_types: list[str] | None = None,
    days_ago: list[int] | None = None,
) -> pd.DataFrame:
    """Create synthetic filings DataFrame."""
    if form_types is None:
        form_types = ["10-K", "10-Q", "10-Q", "10-Q"]
    if days_ago is None:
        days_ago = [200, 110, 50, 20]
    dates = [as_of - timedelta(days=d) for d in days_ago]
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates, utc=True),
            "form_type": form_types,
        }
    )


# ------------------------------------------------------------------ #
#  Metadata features                                                    #
# ------------------------------------------------------------------ #


class TestMetadataFeatures:
    def test_none_returns_nan(self, analyzer: FilingAnalyzer) -> None:
        features = analyzer.extract_metadata_features(None)
        assert all(math.isnan(v) for v in features.values())

    def test_empty_df_returns_nan(self, analyzer: FilingAnalyzer) -> None:
        features = analyzer.extract_metadata_features(pd.DataFrame())
        assert all(math.isnan(v) for v in features.values())

    def test_correct_keys(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        df = _make_filings(as_of)
        features = analyzer.extract_metadata_features(df, as_of)
        expected_keys = {
            "filing_count_90d",
            "filing_recency_days",
            "has_recent_10k",
            "has_recent_10q",
            "filing_frequency",
        }
        assert set(features.keys()) == expected_keys

    def test_filing_count_90d(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        df = _make_filings(as_of, days_ago=[200, 80, 50, 20])
        features = analyzer.extract_metadata_features(df, as_of)
        # 80, 50, 20 are within 90 days
        assert features["filing_count_90d"] == 3.0

    def test_filing_recency_days(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        df = _make_filings(as_of, days_ago=[200, 110, 50, 20])
        features = analyzer.extract_metadata_features(df, as_of)
        assert features["filing_recency_days"] == pytest.approx(20.0, abs=1.0)

    def test_has_recent_10k(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        df = _make_filings(as_of, form_types=["10-K"], days_ago=[350])
        features = analyzer.extract_metadata_features(df, as_of)
        assert features["has_recent_10k"] == 1.0  # 350 < 400

    def test_no_recent_10k(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        df = _make_filings(as_of, form_types=["10-K"], days_ago=[500])
        features = analyzer.extract_metadata_features(df, as_of)
        assert features["has_recent_10k"] == 0.0  # 500 > 400

    def test_has_recent_10q(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        df = _make_filings(as_of, form_types=["10-Q"], days_ago=[100])
        features = analyzer.extract_metadata_features(df, as_of)
        assert features["has_recent_10q"] == 1.0

    def test_filing_frequency(self, analyzer: FilingAnalyzer, as_of: datetime) -> None:
        # 4 filings over ~360 days ≈ 4 quarters → ~1.0 per quarter
        df = _make_filings(as_of, days_ago=[360, 270, 180, 90])
        features = analyzer.extract_metadata_features(df, as_of)
        assert 0.5 < features["filing_frequency"] < 2.0


# ------------------------------------------------------------------ #
#  Text features                                                        #
# ------------------------------------------------------------------ #


class TestTextFeatures:
    def test_none_returns_nan(self, analyzer: FilingAnalyzer) -> None:
        features = analyzer.extract_text_features(None)
        assert all(math.isnan(v) for v in features.values())

    def test_empty_list_returns_nan(self, analyzer: FilingAnalyzer) -> None:
        features = analyzer.extract_text_features([])
        assert all(math.isnan(v) for v in features.values())

    def test_officer_change_detected(self, analyzer: FilingAnalyzer) -> None:
        texts = [
            {"text": "Item 5.02 Departure of Directors or Certain Officers", "form_type": "8-K"},
        ]
        features = analyzer.extract_text_features(texts)
        assert features["filing_officer_change"] == 1.0

    def test_severity_from_acquisition(self, analyzer: FilingAnalyzer) -> None:
        texts = [
            {
                "text": "Item 2.01 Completion of Acquisition or Disposition of Assets",
                "form_type": "8-K",
            },
        ]
        features = analyzer.extract_text_features(texts)
        assert features["filing_event_severity_max"] == 5.0

    def test_sentiment_negative(self, analyzer: FilingAnalyzer) -> None:
        texts = [
            {"text": "loss impairment decline adverse risk litigation penalty", "form_type": "8-K"},
        ]
        features = analyzer.extract_text_features(texts)
        assert features["filing_sentiment_avg"] < 0

    def test_sentiment_positive(self, analyzer: FilingAnalyzer) -> None:
        texts = [
            {
                "text": "gain growth improvement benefit profit increase recovery",
                "form_type": "8-K",
            },
        ]
        features = analyzer.extract_text_features(texts)
        assert features["filing_sentiment_avg"] > 0

    def test_8k_count(self, analyzer: FilingAnalyzer) -> None:
        texts = [
            {"text": "Item 8.01 Other Events", "form_type": "8-K"},
            {"text": "Item 7.01 Regulation FD Disclosure", "form_type": "8-K"},
        ]
        features = analyzer.extract_text_features(texts)
        assert features["filing_8k_count_90d"] == 2.0
