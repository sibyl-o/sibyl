"""Tests for LeaderCorrelationTracker."""

from __future__ import annotations

from sibyl.execution.leader_correlation import LeaderCorrelationTracker


class TestRecordOutcome:
    def test_record_and_count(self) -> None:
        tracker = LeaderCorrelationTracker()
        tracker.record_outcome("0xa", "tok1", True)
        tracker.record_outcome("0xa", "tok2", False)
        assert tracker.tracked_leaders == 1
        assert tracker.total_outcomes == 2

    def test_multiple_leaders(self) -> None:
        tracker = LeaderCorrelationTracker()
        tracker.record_outcome("0xa", "tok1", True)
        tracker.record_outcome("0xb", "tok1", True)
        assert tracker.tracked_leaders == 2


class TestPairwiseCorrelation:
    def test_insufficient_overlap_returns_none(self) -> None:
        tracker = LeaderCorrelationTracker()
        for i in range(3):
            tracker.record_outcome("0xa", f"tok{i}", True)
            tracker.record_outcome("0xb", f"tok{i}", True)
        assert tracker.pairwise_correlation("0xa", "0xb") is None

    def test_perfect_positive_correlation(self) -> None:
        tracker = LeaderCorrelationTracker()
        for i in range(10):
            win = i % 2 == 0
            tracker.record_outcome("0xa", f"tok{i}", win)
            tracker.record_outcome("0xb", f"tok{i}", win)
        rho = tracker.pairwise_correlation("0xa", "0xb")
        assert rho is not None
        assert abs(rho - 1.0) < 1e-9

    def test_perfect_negative_correlation(self) -> None:
        tracker = LeaderCorrelationTracker()
        for i in range(10):
            tracker.record_outcome("0xa", f"tok{i}", i % 2 == 0)
            tracker.record_outcome("0xb", f"tok{i}", i % 2 == 1)
        rho = tracker.pairwise_correlation("0xa", "0xb")
        assert rho is not None
        assert abs(rho - (-1.0)) < 1e-9

    def test_zero_correlation_all_same(self) -> None:
        """All same outcome → zero variance → rho=0."""
        tracker = LeaderCorrelationTracker()
        for i in range(10):
            tracker.record_outcome("0xa", f"tok{i}", True)
            tracker.record_outcome("0xb", f"tok{i}", True)
        rho = tracker.pairwise_correlation("0xa", "0xb")
        assert rho is not None
        assert abs(rho) < 1e-9

    def test_unknown_wallets(self) -> None:
        tracker = LeaderCorrelationTracker()
        assert tracker.pairwise_correlation("0xa", "0xb") is None


class TestConvergenceDiscount:
    def test_no_active_wallets_returns_1(self) -> None:
        tracker = LeaderCorrelationTracker()
        assert tracker.convergence_discount("0xa", []) == 1.0

    def test_high_correlation_reduces_discount(self) -> None:
        tracker = LeaderCorrelationTracker()
        # Two perfectly correlated leaders
        for i in range(10):
            win = i % 2 == 0
            tracker.record_outcome("0xa", f"tok{i}", win)
            tracker.record_outcome("0xb", f"tok{i}", win)
        discount = tracker.convergence_discount("0xa", ["0xa", "0xb"])
        assert discount < 1.0
        assert discount >= 0.5  # floor

    def test_no_overlap_returns_1(self) -> None:
        """Leaders with no common markets → no correlation → full discount."""
        tracker = LeaderCorrelationTracker()
        for i in range(5):
            tracker.record_outcome("0xa", f"set_a_{i}", True)
            tracker.record_outcome("0xb", f"set_b_{i}", True)
        discount = tracker.convergence_discount("0xa", ["0xb"])
        assert discount == 1.0

    def test_self_only_in_active(self) -> None:
        """Signal wallet is the only one active → no others → 1.0."""
        tracker = LeaderCorrelationTracker()
        tracker.record_outcome("0xa", "tok1", True)
        assert tracker.convergence_discount("0xa", ["0xa"]) == 1.0


# ── Phase 3 GAP 4: Market-level correlation ──────────────────────


class TestMarketOutcomeRecording:
    def test_record_market_outcome(self) -> None:
        tracker = LeaderCorrelationTracker()
        tracker.record_market_outcome("tok1", True)
        assert tracker._market_outcomes["tok1"] is True


class TestMarketPairCorrelation:
    def test_insufficient_leaders_returns_none(self) -> None:
        """Need _MIN_OVERLAP leaders trading both markets."""
        tracker = LeaderCorrelationTracker()
        for i in range(3):
            tracker.record_outcome(f"w{i}", "tok_a", True)
            tracker.record_outcome(f"w{i}", "tok_b", True)
        assert tracker.market_pair_correlation("tok_a", "tok_b") is None

    def test_perfectly_correlated_markets(self) -> None:
        """Leaders who win on A also win on B → high correlation."""
        tracker = LeaderCorrelationTracker()
        for i in range(10):
            win = i % 2 == 0
            tracker.record_outcome(f"w{i}", "tok_a", win)
            tracker.record_outcome(f"w{i}", "tok_b", win)
        rho = tracker.market_pair_correlation("tok_a", "tok_b")
        assert rho is not None
        assert abs(rho - 1.0) < 1e-9

    def test_uncorrelated_markets(self) -> None:
        """Leaders have opposite outcomes on different markets."""
        tracker = LeaderCorrelationTracker()
        for i in range(10):
            tracker.record_outcome(f"w{i}", "tok_a", i % 2 == 0)
            tracker.record_outcome(f"w{i}", "tok_b", i % 2 == 1)
        rho = tracker.market_pair_correlation("tok_a", "tok_b")
        assert rho is not None
        assert abs(rho - (-1.0)) < 1e-9

    def test_no_common_leaders(self) -> None:
        tracker = LeaderCorrelationTracker()
        for i in range(5):
            tracker.record_outcome(f"set_a_{i}", "tok_a", True)
            tracker.record_outcome(f"set_b_{i}", "tok_b", True)
        assert tracker.market_pair_correlation("tok_a", "tok_b") is None


class TestPortfolioCorrelationDiscount:
    def test_no_active_tokens_full_discount(self) -> None:
        tracker = LeaderCorrelationTracker()
        assert tracker.portfolio_correlation_discount("tok_new", []) == 1.0

    def test_correlated_portfolio_reduces_discount(self) -> None:
        tracker = LeaderCorrelationTracker()
        for i in range(10):
            win = i % 2 == 0
            tracker.record_outcome(f"w{i}", "tok_a", win)
            tracker.record_outcome(f"w{i}", "tok_b", win)
        discount = tracker.portfolio_correlation_discount("tok_a", ["tok_a", "tok_b"])
        assert discount < 1.0
        assert discount >= 0.5  # floor

    def test_no_overlap_full_discount(self) -> None:
        tracker = LeaderCorrelationTracker()
        for i in range(5):
            tracker.record_outcome(f"set_a_{i}", "tok_a", True)
            tracker.record_outcome(f"set_b_{i}", "tok_b", True)
        assert tracker.portfolio_correlation_discount("tok_a", ["tok_b"]) == 1.0
