"""Tests for InsiderClusterDetector, ClusterEvent, and role classification."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.equities.insider_cluster import (
    ClusterEvent,
    InsiderClusterDetector,
    _classify_role,
)


# ============================================================
# Helpers
# ============================================================


def _txn(
    insider: str,
    date: str,
    title: str = "VP",
    txn_type: str = "buy",
    value: float = 100_000.0,
) -> dict:
    """Build a minimal insider transaction dict."""
    return {
        "date": date,
        "insider_name": insider,
        "title": title,
        "transaction_type": txn_type,
        "value": value,
    }


# ============================================================
# _classify_role
# ============================================================


class TestClassifyRole:
    def test_ceo_is_officer(self) -> None:
        is_off, is_dir = _classify_role("CEO")
        assert is_off is True
        assert is_dir is False

    def test_cfo_is_officer(self) -> None:
        is_off, _ = _classify_role("CFO & Treasurer")
        assert is_off is True

    def test_chief_phrase_is_officer(self) -> None:
        is_off, _ = _classify_role("Chief Technology Officer")
        assert is_off is True

    def test_director_is_director(self) -> None:
        _, is_dir = _classify_role("Independent Director")
        assert is_dir is True

    def test_board_member_is_director(self) -> None:
        _, is_dir = _classify_role("Board Member")
        assert is_dir is True

    def test_vp_is_neither(self) -> None:
        is_off, is_dir = _classify_role("VP of Engineering")
        assert is_off is False
        assert is_dir is False

    def test_executive_vp_is_officer(self) -> None:
        is_off, _ = _classify_role("Executive Vice President")
        assert is_off is True

    def test_evp_acronym_is_officer(self) -> None:
        is_off, _ = _classify_role("EVP, General Counsel")
        assert is_off is True

    def test_ceo_and_director(self) -> None:
        is_off, is_dir = _classify_role("CEO & Director")
        assert is_off is True
        assert is_dir is True

    def test_empty_string(self) -> None:
        is_off, is_dir = _classify_role("")
        assert is_off is False
        assert is_dir is False


# ============================================================
# ClusterEvent — frozen dataclass
# ============================================================


class TestClusterEvent:
    def test_frozen_dataclass(self) -> None:
        event = ClusterEvent(
            ticker="AAPL",
            start_date="2026-01-01",
            end_date="2026-01-31",
            n_insiders=3,
            total_value=500_000.0,
            insider_names=("Alice", "Bob", "Charlie"),
            cluster_score=7.5,
            has_officer=True,
            has_director=False,
        )
        with pytest.raises((AttributeError, TypeError)):
            event.ticker = "TSLA"  # type: ignore[misc]

    def test_all_fields_populated(self) -> None:
        event = ClusterEvent(
            ticker="MSFT",
            start_date="2026-02-01",
            end_date="2026-03-03",
            n_insiders=4,
            total_value=1_000_000.0,
            insider_names=("A", "B", "C", "D"),
            cluster_score=12.0,
            has_officer=True,
            has_director=True,
        )
        assert event.ticker == "MSFT"
        assert event.start_date == "2026-02-01"
        assert event.end_date == "2026-03-03"
        assert event.n_insiders == 4
        assert event.total_value == 1_000_000.0
        assert len(event.insider_names) == 4
        assert event.cluster_score == 12.0
        assert event.has_officer is True
        assert event.has_director is True


# ============================================================
# InsiderClusterDetector._compute_cluster_score (static)
# ============================================================


class TestComputeClusterScore:
    def test_officer_bonus(self) -> None:
        score_with = InsiderClusterDetector._compute_cluster_score(3, 500_000, True, False)
        score_without = InsiderClusterDetector._compute_cluster_score(3, 500_000, False, False)
        # role_weight: 1.0 + 0.5*officer. With officer → 1.5× vs 1.0×
        assert score_with > score_without
        expected_ratio = 1.5 / 1.0
        assert score_with / score_without == pytest.approx(expected_ratio)

    def test_director_bonus(self) -> None:
        score_with = InsiderClusterDetector._compute_cluster_score(3, 500_000, False, True)
        score_without = InsiderClusterDetector._compute_cluster_score(3, 500_000, False, False)
        # role_weight: 1.0 + 0.3*director
        expected_ratio = 1.3 / 1.0
        assert score_with / score_without == pytest.approx(expected_ratio)

    def test_both_bonuses(self) -> None:
        score = InsiderClusterDetector._compute_cluster_score(3, 500_000, True, True)
        base = InsiderClusterDetector._compute_cluster_score(3, 500_000, False, False)
        # role_weight: 1.0 + 0.5 + 0.3 = 1.8
        assert score / base == pytest.approx(1.8)

    def test_zero_value(self) -> None:
        # log1p(0) = 0 → score = 0
        assert InsiderClusterDetector._compute_cluster_score(3, 0.0, True, True) == 0.0

    def test_negative_value_clamped(self) -> None:
        # max(total_value, 0) → 0 → log1p(0) = 0
        assert InsiderClusterDetector._compute_cluster_score(3, -1.0, True, True) == 0.0

    def test_score_formula(self) -> None:
        # n_insiders * log1p(total_value) * role_weight
        score = InsiderClusterDetector._compute_cluster_score(4, 100_000, False, False)
        expected = 4 * math.log1p(100_000) * 1.0
        assert score == pytest.approx(expected)


# ============================================================
# InsiderClusterDetector — construction
# ============================================================


class TestDetectorConstruction:
    def test_default_params(self) -> None:
        d = InsiderClusterDetector()
        assert d.window_days == 30
        assert d.min_insiders == 3

    def test_custom_params(self) -> None:
        d = InsiderClusterDetector(window_days=14, min_insiders=2)
        assert d.window_days == 14
        assert d.min_insiders == 2

    def test_invalid_window_days(self) -> None:
        with pytest.raises(ValueError, match="window_days"):
            InsiderClusterDetector(window_days=0)

    def test_invalid_min_insiders(self) -> None:
        with pytest.raises(ValueError, match="min_insiders"):
            InsiderClusterDetector(min_insiders=1)


# ============================================================
# InsiderClusterDetector.detect_clusters
# ============================================================


@pytest.fixture
def detector() -> InsiderClusterDetector:
    return InsiderClusterDetector(min_insiders=3, window_days=14)


class TestDetectClusters:
    def test_three_insiders_detected(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Alice", "2026-01-01"),
            _txn("Bob", "2026-01-03"),
            _txn("Charlie", "2026-01-05"),
        ]
        clusters = detector.detect_clusters(txns, ticker="AAPL")
        assert len(clusters) >= 1
        assert clusters[0].n_insiders == 3
        assert clusters[0].ticker == "AAPL"

    def test_two_insiders_not_enough(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Alice", "2026-01-01"),
            _txn("Bob", "2026-01-03"),
        ]
        clusters = detector.detect_clusters(txns, ticker="AAPL")
        assert clusters == []

    def test_purchases_spread_beyond_window_no_cluster(
        self,
        detector: InsiderClusterDetector,
    ) -> None:
        txns = [
            _txn("Alice", "2026-01-01"),
            _txn("Bob", "2026-01-10"),
            _txn("Charlie", "2026-01-20"),  # 19 days after Alice > 14
        ]
        clusters = detector.detect_clusters(txns)
        assert clusters == []

    def test_purchases_within_window_detected(
        self,
        detector: InsiderClusterDetector,
    ) -> None:
        txns = [
            _txn("Alice", "2026-01-01"),
            _txn("Bob", "2026-01-07"),
            _txn("Charlie", "2026-01-13"),
        ]
        clusters = detector.detect_clusters(txns, ticker="AAPL")
        assert len(clusters) >= 1

    def test_only_buys_counted(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Alice", "2026-01-01", txn_type="sell"),
            _txn("Bob", "2026-01-02", txn_type="sell"),
            _txn("Charlie", "2026-01-03", txn_type="buy"),
            _txn("Dave", "2026-01-04", txn_type="buy"),
        ]
        clusters = detector.detect_clusters(txns)
        assert clusters == []

    def test_same_insider_multiple_buys_count_as_one(
        self,
        detector: InsiderClusterDetector,
    ) -> None:
        txns = [
            _txn("Alice", "2026-01-01", value=50_000),
            _txn("Alice", "2026-01-02", value=60_000),  # same insider
            _txn("Bob", "2026-01-03"),
        ]
        clusters = detector.detect_clusters(txns)
        # Only 2 unique insiders → no cluster
        assert clusters == []

    def test_insider_names_are_sorted(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Charlie", "2026-01-01"),
            _txn("Alice", "2026-01-02"),
            _txn("Bob", "2026-01-03"),
        ]
        clusters = detector.detect_clusters(txns, ticker="X")
        assert len(clusters) >= 1
        assert clusters[0].insider_names == ("Alice", "Bob", "Charlie")

    def test_officer_flag_set(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Alice", "2026-01-01", title="CEO"),
            _txn("Bob", "2026-01-02", title="VP"),
            _txn("Charlie", "2026-01-03", title="Manager"),
        ]
        clusters = detector.detect_clusters(txns)
        assert len(clusters) >= 1
        assert clusters[0].has_officer is True

    def test_director_flag_set(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Alice", "2026-01-01", title="Director"),
            _txn("Bob", "2026-01-02", title="VP"),
            _txn("Charlie", "2026-01-03", title="Manager"),
        ]
        clusters = detector.detect_clusters(txns)
        assert len(clusters) >= 1
        assert clusters[0].has_director is True

    def test_bad_date_skipped(self, detector: InsiderClusterDetector) -> None:
        txns = [
            _txn("Alice", "not-a-date"),
            _txn("Bob", "2026-01-02"),
            _txn("Charlie", "2026-01-03"),
        ]
        # Only 2 valid buys after filtering → no cluster
        clusters = detector.detect_clusters(txns)
        assert clusters == []

    def test_two_non_overlapping_clusters(self) -> None:
        det = InsiderClusterDetector(window_days=14, min_insiders=3)
        txns = [
            _txn("A1", "2026-01-01", value=50_000),
            _txn("A2", "2026-01-02", value=50_000),
            _txn("A3", "2026-01-03", value=50_000),
            _txn("B1", "2026-03-01", value=5_000_000),
            _txn("B2", "2026-03-02", value=5_000_000),
            _txn("B3", "2026-03-03", value=5_000_000),
        ]
        clusters = det.detect_clusters(txns, ticker="TEST")
        assert len(clusters) == 2

    def test_empty_txns(self, detector: InsiderClusterDetector) -> None:
        assert detector.detect_clusters([]) == []


# ============================================================
# InsiderClusterDetector.score_ticker (static)
# ============================================================


class TestScoreTicker:
    def test_max_score_returned(self) -> None:
        events = [
            ClusterEvent(
                "X", "2026-01-01", "2026-01-31", 3, 100_000, ("A", "B", "C"), 5.0, False, False
            ),
            ClusterEvent(
                "X", "2026-03-01", "2026-03-31", 4, 500_000, ("D", "E", "F", "G"), 15.0, True, False
            ),
        ]
        assert InsiderClusterDetector.score_ticker(events) == 15.0

    def test_empty_list_returns_zero(self) -> None:
        assert InsiderClusterDetector.score_ticker([]) == 0.0


# ============================================================
# InsiderClusterDetector.rank_tickers
# ============================================================


class TestRankTickers:
    def test_sorted_descending(self, detector: InsiderClusterDetector) -> None:
        ticker_txns = {
            "AAPL": [
                _txn("A1", "2026-01-01", value=5_000_000),
                _txn("A2", "2026-01-02", value=5_000_000),
                _txn("A3", "2026-01-03", value=5_000_000),
            ],
            "MSFT": [
                _txn("M1", "2026-01-01", value=50_000),
                _txn("M2", "2026-01-02", value=50_000),
                _txn("M3", "2026-01-03", value=50_000),
            ],
            "GOOG": [],  # no txns → no cluster → excluded
        }
        ranked = detector.rank_tickers(ticker_txns)
        scores = [score for _, score in ranked]
        assert scores == sorted(scores, reverse=True)
        assert ranked[0][0] == "AAPL"
        # GOOG excluded (no clusters)
        tickers = [t for t, _ in ranked]
        assert "GOOG" not in tickers

    def test_empty_input(self, detector: InsiderClusterDetector) -> None:
        assert detector.rank_tickers({}) == []
