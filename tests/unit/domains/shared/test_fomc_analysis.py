"""Tests for FOMCMinutesAnalyzer — FOMC minutes keyword sentiment scoring."""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path

import pytest

from sibyl.domains.shared.fomc_analysis import (
    FOMCAnalysisResult,
    FOMCMinutesAnalyzer,
    FOMCMinutesConfig,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_fomc_dir(tmp_path: Path) -> Path:
    """Create a temporary directory for FOMC text files."""
    d = tmp_path / "fomc_minutes"
    d.mkdir()
    return d


@pytest.fixture
def hawkish_text() -> str:
    """Text with predominantly hawkish terms."""
    return (
        "The committee noted elevated inflation and strong labor markets. "
        "Members discussed further tightening amid persistent price pressures. "
        "Inflation remains above target with upside risks to the outlook. "
        "Restrictive policy is warranted given the overheating economy."
    )


@pytest.fixture
def dovish_text() -> str:
    """Text with predominantly dovish terms."""
    return (
        "The committee discussed easing conditions and the potential for "
        "a rate cut given the slowdown in economic activity. Members noted "
        "progress on inflation and cooling demand. The labor market shows "
        "signs of labor softening. A patient approach was recommended given "
        "downside risks and subdued growth prospects. Disinflation continues."
    )


@pytest.fixture
def neutral_text() -> str:
    """Text with no hawkish or dovish terms."""
    return (
        "The committee met to discuss recent economic developments. "
        "Participants reviewed data on employment, output, and trade. "
        "The next meeting will take place in six weeks."
    )


@pytest.fixture
def analyzer(tmp_fomc_dir: Path) -> FOMCMinutesAnalyzer:
    """Analyzer pointed at the temp directory."""
    config = FOMCMinutesConfig(text_dir=str(tmp_fomc_dir))
    return FOMCMinutesAnalyzer(config)


# ---------------------------------------------------------------------------
# FOMCMinutesConfig
# ---------------------------------------------------------------------------


class TestFOMCMinutesConfig:
    def test_defaults(self):
        config = FOMCMinutesConfig()
        assert config.text_dir == "data/fomc_minutes"
        assert len(config.hawkish_terms) > 0
        assert len(config.dovish_terms) > 0

    def test_custom_terms(self):
        config = FOMCMinutesConfig(
            hawkish_terms=["hawk"],
            dovish_terms=["dove"],
        )
        assert config.hawkish_terms == ["hawk"]
        assert config.dovish_terms == ["dove"]


# ---------------------------------------------------------------------------
# FOMCAnalysisResult
# ---------------------------------------------------------------------------


class TestFOMCAnalysisResult:
    def test_frozen(self):
        result = FOMCAnalysisResult(
            meeting_date=datetime(2026, 1, 28),
            hawkish_count=10,
            dovish_count=5,
            total_terms=15,
            net_sentiment=1 / 3,
        )
        with pytest.raises(AttributeError):
            result.hawkish_count = 20  # type: ignore[misc]

    def test_fields(self):
        result = FOMCAnalysisResult(
            meeting_date=datetime(2026, 1, 28),
            hawkish_count=3,
            dovish_count=7,
            total_terms=10,
            net_sentiment=-0.4,
        )
        assert result.meeting_date == datetime(2026, 1, 28)
        assert result.hawkish_count == 3
        assert result.dovish_count == 7
        assert result.total_terms == 10
        assert result.net_sentiment == pytest.approx(-0.4)


# ---------------------------------------------------------------------------
# analyze_text
# ---------------------------------------------------------------------------


class TestAnalyzeText:
    def test_hawkish_text(self, analyzer, hawkish_text):
        result = analyzer.analyze_text(hawkish_text, datetime(2026, 1, 28))
        assert result.hawkish_count > result.dovish_count
        assert result.net_sentiment > 0
        assert -1.0 <= result.net_sentiment <= 1.0

    def test_dovish_text(self, analyzer, dovish_text):
        result = analyzer.analyze_text(dovish_text, datetime(2026, 1, 28))
        assert result.dovish_count > result.hawkish_count
        assert result.net_sentiment < 0
        assert -1.0 <= result.net_sentiment <= 1.0

    def test_neutral_text(self, analyzer, neutral_text):
        result = analyzer.analyze_text(neutral_text, datetime(2026, 1, 28))
        assert result.total_terms == 0
        assert result.net_sentiment == 0.0

    def test_empty_text(self, analyzer):
        result = analyzer.analyze_text("", datetime(2026, 1, 28))
        assert result.hawkish_count == 0
        assert result.dovish_count == 0
        assert result.total_terms == 0
        assert result.net_sentiment == 0.0

    def test_case_insensitive(self, analyzer):
        text = "INFLATION is a concern. inflation persists. Inflation rising."
        result = analyzer.analyze_text(text, datetime(2026, 1, 28))
        assert result.hawkish_count == 3

    def test_whole_word_matching(self, analyzer):
        """Should not match partial words like 'disinflation' for 'inflation'."""
        # "inflation" as a hawkish term must match whole-word only
        config = FOMCMinutesConfig(
            hawkish_terms=["inflation"],
            dovish_terms=["disinflation"],
        )
        a = FOMCMinutesAnalyzer(config)
        text = "disinflation is continuing as inflation subsides"
        result = a.analyze_text(text, datetime(2026, 1, 28))
        assert result.hawkish_count == 1  # "inflation" (not "disinflation")
        assert result.dovish_count == 1  # "disinflation"

    def test_multi_word_terms(self, analyzer):
        text = "There are upside risks and further tightening is warranted."
        result = analyzer.analyze_text(text, datetime(2026, 1, 28))
        assert result.hawkish_count >= 2  # "upside risks", "further tightening"

    def test_sentiment_bounds(self, analyzer):
        """Net sentiment must be in [-1, 1]."""
        # All hawkish
        text = "inflation " * 50
        result = analyzer.analyze_text(text, datetime(2026, 1, 28))
        assert result.net_sentiment == 1.0

        # All dovish
        text = "easing " * 50
        result = analyzer.analyze_text(text, datetime(2026, 1, 28))
        assert result.net_sentiment == -1.0

    def test_meeting_date_passthrough(self, analyzer):
        dt = datetime(2025, 6, 15, 14, 0)
        result = analyzer.analyze_text("test", dt)
        assert result.meeting_date == dt


# ---------------------------------------------------------------------------
# load_latest
# ---------------------------------------------------------------------------


class TestLoadLatest:
    def test_no_files(self, analyzer):
        assert analyzer.load_latest(datetime(2026, 6, 1)) is None

    def test_single_file(self, tmp_fomc_dir, analyzer, hawkish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        result = analyzer.load_latest(datetime(2026, 6, 1))
        assert result is not None
        assert result.meeting_date == datetime(2026, 1, 28)
        assert result.hawkish_count > 0

    def test_respects_as_of(self, tmp_fomc_dir, analyzer, hawkish_text, dovish_text):
        """Only considers meetings on or before as_of."""
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        (tmp_fomc_dir / "2026-03-18.txt").write_text(dovish_text)

        # as_of before the March meeting
        result = analyzer.load_latest(datetime(2026, 2, 15))
        assert result is not None
        assert result.meeting_date == datetime(2026, 1, 28)

        # as_of after both meetings
        result = analyzer.load_latest(datetime(2026, 6, 1))
        assert result is not None
        assert result.meeting_date == datetime(2026, 3, 18)

    def test_as_of_before_all_meetings(self, tmp_fomc_dir, analyzer, hawkish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        result = analyzer.load_latest(datetime(2025, 12, 1))
        assert result is None

    def test_as_of_on_meeting_day(self, tmp_fomc_dir, analyzer, hawkish_text):
        """Meeting day itself should be included."""
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        result = analyzer.load_latest(datetime(2026, 1, 28))
        assert result is not None
        assert result.meeting_date == datetime(2026, 1, 28)

    def test_ignores_non_date_files(self, tmp_fomc_dir, analyzer, hawkish_text):
        """Non-date filenames should be skipped."""
        (tmp_fomc_dir / "notes.txt").write_text("irrelevant")
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)

        result = analyzer.load_latest(datetime(2026, 6, 1))
        assert result is not None
        assert result.meeting_date == datetime(2026, 1, 28)

    def test_nonexistent_directory(self):
        config = FOMCMinutesConfig(text_dir="/nonexistent/path/fomc")
        a = FOMCMinutesAnalyzer(config)
        assert a.load_latest(datetime(2026, 6, 1)) is None


# ---------------------------------------------------------------------------
# sentiment_delta
# ---------------------------------------------------------------------------


class TestSentimentDelta:
    def test_no_files(self, analyzer):
        assert analyzer.sentiment_delta(datetime(2026, 6, 1)) is None

    def test_single_file(self, tmp_fomc_dir, analyzer, hawkish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        assert analyzer.sentiment_delta(datetime(2026, 6, 1)) is None

    def test_two_files(self, tmp_fomc_dir, analyzer, hawkish_text, dovish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        (tmp_fomc_dir / "2026-03-18.txt").write_text(dovish_text)

        delta = analyzer.sentiment_delta(datetime(2026, 6, 1))
        assert delta is not None
        # Dovish latest - hawkish prior = negative delta
        assert delta < 0

    def test_respects_as_of(self, tmp_fomc_dir, analyzer, hawkish_text, dovish_text):
        (tmp_fomc_dir / "2025-12-17.txt").write_text(dovish_text)
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        (tmp_fomc_dir / "2026-03-18.txt").write_text(dovish_text)

        # as_of between Jan and Mar: should compare Jan vs Dec
        delta = analyzer.sentiment_delta(datetime(2026, 2, 15))
        assert delta is not None
        # Hawkish (Jan) - dovish (Dec) = positive delta
        assert delta > 0

    def test_identical_texts(self, tmp_fomc_dir, analyzer, hawkish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        (tmp_fomc_dir / "2026-03-18.txt").write_text(hawkish_text)

        delta = analyzer.sentiment_delta(datetime(2026, 6, 1))
        assert delta is not None
        assert delta == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# get_features
# ---------------------------------------------------------------------------


class TestGetFeatures:
    def test_no_files_returns_nan(self, analyzer):
        features = analyzer.get_features(datetime(2026, 6, 1))
        assert math.isnan(features["fomc_hawkish_score"])
        assert math.isnan(features["fomc_surprise_delta"])

    def test_single_file_score_only(self, tmp_fomc_dir, analyzer, hawkish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        features = analyzer.get_features(datetime(2026, 6, 1))
        assert not math.isnan(features["fomc_hawkish_score"])
        assert features["fomc_hawkish_score"] > 0
        # Delta is NaN with only one file
        assert math.isnan(features["fomc_surprise_delta"])

    def test_two_files_both_populated(self, tmp_fomc_dir, analyzer, hawkish_text, dovish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        (tmp_fomc_dir / "2026-03-18.txt").write_text(dovish_text)

        features = analyzer.get_features(datetime(2026, 6, 1))
        assert not math.isnan(features["fomc_hawkish_score"])
        assert not math.isnan(features["fomc_surprise_delta"])

    def test_feature_keys(self, analyzer):
        features = analyzer.get_features(datetime(2026, 6, 1))
        assert set(features.keys()) == {"fomc_hawkish_score", "fomc_surprise_delta"}

    def test_score_in_bounds(self, tmp_fomc_dir, analyzer, hawkish_text):
        (tmp_fomc_dir / "2026-01-28.txt").write_text(hawkish_text)
        features = analyzer.get_features(datetime(2026, 6, 1))
        assert -1.0 <= features["fomc_hawkish_score"] <= 1.0


# ---------------------------------------------------------------------------
# Custom terms
# ---------------------------------------------------------------------------


class TestCustomTerms:
    def test_custom_hawkish_terms(self, tmp_fomc_dir):
        config = FOMCMinutesConfig(
            text_dir=str(tmp_fomc_dir),
            hawkish_terms=["aggressive"],
            dovish_terms=["gentle"],
        )
        a = FOMCMinutesAnalyzer(config)
        result = a.analyze_text("aggressive aggressive gentle", datetime(2026, 1, 28))
        assert result.hawkish_count == 2
        assert result.dovish_count == 1
        assert result.net_sentiment == pytest.approx(1 / 3)

    def test_empty_term_lists(self, tmp_fomc_dir):
        config = FOMCMinutesConfig(
            text_dir=str(tmp_fomc_dir),
            hawkish_terms=[],
            dovish_terms=[],
        )
        a = FOMCMinutesAnalyzer(config)
        result = a.analyze_text("inflation easing tightening", datetime(2026, 1, 28))
        assert result.total_terms == 0
        assert result.net_sentiment == 0.0


# ---------------------------------------------------------------------------
# Extractor integration
# ---------------------------------------------------------------------------


class TestExtractorIntegration:
    """Verify the 2 new features appear in CryptoFeatureExtractor."""

    def test_feature_names_include_fomc(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor()
        names = ext.feature_names()
        assert "fomc_hawkish_score" in names
        assert "fomc_surprise_delta" in names

    def test_empty_features_include_fomc(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor()
        empty = ext._empty_features()
        assert "fomc_hawkish_score" in empty
        assert "fomc_surprise_delta" in empty
        assert math.isnan(empty["fomc_hawkish_score"])
        assert math.isnan(empty["fomc_surprise_delta"])

    def test_fomc_features_are_supplementary(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor()
        core = ext.core_feature_names()
        assert "fomc_hawkish_score" not in core
        assert "fomc_surprise_delta" not in core
