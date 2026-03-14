"""Tests for PMXT LOB ingester and microstructure features."""

from __future__ import annotations

import pytest

from sibyl.execution.pmxt_lob import (
    PMXTLOBConfig,
    PMXTLOBIngester,
    PMXTMicrostructureFeatures,
    PMXTSnapshot,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def balanced_book() -> PMXTSnapshot:
    """Symmetric order book: 3 levels each side, equal sizes."""
    return PMXTSnapshot(
        token_id="token_abc",
        timestamp_ms=1000,
        bids=[(0.50, 100.0), (0.49, 200.0), (0.48, 300.0)],
        asks=[(0.51, 100.0), (0.52, 200.0), (0.53, 300.0)],
    )


@pytest.fixture()
def imbalanced_book() -> PMXTSnapshot:
    """Heavy bid side, light ask side."""
    return PMXTSnapshot(
        token_id="token_abc",
        timestamp_ms=2000,
        bids=[(0.50, 500.0), (0.49, 400.0), (0.48, 300.0)],
        asks=[(0.51, 50.0), (0.52, 30.0), (0.53, 20.0)],
    )


@pytest.fixture()
def ingester() -> PMXTLOBIngester:
    """Default ingester."""
    return PMXTLOBIngester()


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    """Configuration dataclass tests."""

    def test_defaults(self) -> None:
        cfg = PMXTLOBConfig()
        assert cfg.max_depth == 10
        assert cfg.snapshot_interval_ms == 1000
        assert cfg.min_levels == 3
        assert cfg.kyle_lambda_lookback == 20

    def test_custom_values(self) -> None:
        cfg = PMXTLOBConfig(max_depth=5, kyle_lambda_lookback=50)
        assert cfg.max_depth == 5
        assert cfg.kyle_lambda_lookback == 50

    def test_frozen(self) -> None:
        cfg = PMXTLOBConfig()
        with pytest.raises(AttributeError):
            cfg.max_depth = 20  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestPMXTSnapshot
# ---------------------------------------------------------------------------


class TestPMXTSnapshot:
    """Snapshot dataclass tests."""

    def test_creation(self) -> None:
        snap = PMXTSnapshot(
            token_id="tok1",
            timestamp_ms=123,
            bids=[(0.5, 10.0)],
            asks=[(0.6, 20.0)],
        )
        assert snap.token_id == "tok1"
        assert snap.timestamp_ms == 123
        assert len(snap.bids) == 1
        assert len(snap.asks) == 1

    def test_frozen(self) -> None:
        snap = PMXTSnapshot(
            token_id="t", timestamp_ms=0, bids=[], asks=[]
        )
        with pytest.raises(AttributeError):
            snap.token_id = "x"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestFeatures
# ---------------------------------------------------------------------------


class TestFeatures:
    """PMXTMicrostructureFeatures dataclass tests."""

    def test_defaults(self) -> None:
        f = PMXTMicrostructureFeatures()
        assert f.weighted_midprice == 0.0
        assert f.depth_imbalance == 0.0
        assert f.n_bid_levels == 0

    def test_mutable(self) -> None:
        f = PMXTMicrostructureFeatures()
        f.weighted_midprice = 0.55
        assert f.weighted_midprice == 0.55


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    """Feature extraction from snapshots."""

    def test_balanced_book(self, ingester: PMXTLOBIngester, balanced_book: PMXTSnapshot) -> None:
        f = ingester.extract_features(balanced_book)
        assert f.n_bid_levels == 3
        assert f.n_ask_levels == 3
        assert f.top_bid == 0.50
        assert f.top_ask == 0.51
        # Balanced book → imbalance near 0
        assert abs(f.depth_imbalance) < 1e-9
        assert f.spread_bps > 0.0

    def test_imbalanced_book(self, ingester: PMXTLOBIngester, imbalanced_book: PMXTSnapshot) -> None:
        f = ingester.extract_features(imbalanced_book)
        # Bid depth >> ask depth → positive imbalance
        assert f.depth_imbalance > 0.5
        assert f.bid_depth > f.ask_depth

    def test_wide_spread(self, ingester: PMXTLOBIngester) -> None:
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[(0.30, 100.0)],
            asks=[(0.70, 100.0)],
        )
        f = ingester.extract_features(snap)
        # spread = 0.40 / 0.50 * 10000 = 8000 bps
        assert abs(f.spread_bps - 8000.0) < 1.0

    def test_narrow_spread(self, ingester: PMXTLOBIngester) -> None:
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[(0.500, 100.0)],
            asks=[(0.501, 100.0)],
        )
        f = ingester.extract_features(snap)
        # spread = 0.001 / 0.5005 * 10000 ≈ 19.98 bps
        assert 19.0 < f.spread_bps < 21.0


# ---------------------------------------------------------------------------
# TestExtractFeaturesDict
# ---------------------------------------------------------------------------


class TestExtractFeaturesDict:
    """Dict output has correct keys."""

    def test_correct_keys(self, ingester: PMXTLOBIngester, balanced_book: PMXTSnapshot) -> None:
        d = ingester.extract_features_dict(balanced_book)
        expected_keys = {
            "weighted_midprice",
            "depth_imbalance",
            "spread_bps",
            "kyle_lambda_est",
            "bid_depth",
            "ask_depth",
            "n_bid_levels",
            "n_ask_levels",
            "top_bid",
            "top_ask",
        }
        assert set(d.keys()) == expected_keys

    def test_all_values_are_float(self, ingester: PMXTLOBIngester, balanced_book: PMXTSnapshot) -> None:
        d = ingester.extract_features_dict(balanced_book)
        for k, v in d.items():
            assert isinstance(v, float), f"{k} is {type(v)}, expected float"


# ---------------------------------------------------------------------------
# TestKyleLambda
# ---------------------------------------------------------------------------


class TestKyleLambda:
    """Kyle's lambda estimation."""

    def test_price_impact_regression(self) -> None:
        """Increasing volume → increasing price change → positive lambda."""
        ingester = PMXTLOBIngester()
        snapshots = []
        # Create snapshots with increasing depth changes and price changes.
        for i in range(10):
            mid = 0.50 + i * 0.01
            depth = 100.0 + i * 50.0
            snap = PMXTSnapshot(
                token_id="t",
                timestamp_ms=i * 1000,
                bids=[(mid - 0.01, depth)],
                asks=[(mid + 0.01, depth)],
            )
            snapshots.append(snap)

        lam = ingester.compute_kyle_lambda(snapshots)
        assert lam >= 0.0

    def test_constant_price_zero_lambda(self) -> None:
        """No price changes → lambda should be 0."""
        ingester = PMXTLOBIngester()
        snapshots = []
        for i in range(10):
            snap = PMXTSnapshot(
                token_id="t",
                timestamp_ms=i * 1000,
                bids=[(0.50, 100.0 + i * 10)],
                asks=[(0.52, 100.0 + i * 10)],
            )
            snapshots.append(snap)

        lam = ingester.compute_kyle_lambda(snapshots)
        assert lam == 0.0

    def test_trending_market(self) -> None:
        """Trending price with changing depth → positive lambda."""
        ingester = PMXTLOBIngester()
        snapshots = []
        for i in range(20):
            mid = 0.40 + i * 0.005
            depth_bid = 100.0 + i * 20
            depth_ask = 100.0 - i * 3
            snap = PMXTSnapshot(
                token_id="t",
                timestamp_ms=i * 1000,
                bids=[(mid - 0.01, max(depth_bid, 1.0))],
                asks=[(mid + 0.01, max(depth_ask, 1.0))],
            )
            snapshots.append(snap)

        lam = ingester.compute_kyle_lambda(snapshots)
        assert lam >= 0.0

    def test_insufficient_snapshots(self) -> None:
        """Fewer than 2 snapshots → 0."""
        ingester = PMXTLOBIngester()
        snap = PMXTSnapshot(
            token_id="t", timestamp_ms=0, bids=[(0.5, 10)], asks=[(0.6, 10)]
        )
        assert ingester.compute_kyle_lambda([snap]) == 0.0
        assert ingester.compute_kyle_lambda([]) == 0.0


# ---------------------------------------------------------------------------
# TestWeightedMidprice
# ---------------------------------------------------------------------------


class TestWeightedMidprice:
    """Size-weighted midprice computation."""

    def test_symmetric_book_equals_midpoint(self, ingester: PMXTLOBIngester) -> None:
        """Equal sizes on both sides → weighted mid = simple mid."""
        bids = [(0.50, 100.0)]
        asks = [(0.52, 100.0)]
        wmid = ingester._weighted_midprice(bids, asks)
        simple_mid = (0.50 + 0.52) / 2.0
        assert abs(wmid - simple_mid) < 1e-9

    def test_asymmetric_book(self, ingester: PMXTLOBIngester) -> None:
        """Heavy ask side → weighted mid shifts toward bid."""
        bids = [(0.50, 10.0)]
        asks = [(0.52, 90.0)]
        wmid = ingester._weighted_midprice(bids, asks)
        # wmid = (0.50 * 90 + 0.52 * 10) / 100 = 50.2 / 100 = 0.502
        assert abs(wmid - 0.502) < 1e-9

    def test_zero_sizes_fallback(self, ingester: PMXTLOBIngester) -> None:
        """Zero sizes → simple midpoint."""
        bids = [(0.50, 0.0)]
        asks = [(0.52, 0.0)]
        wmid = ingester._weighted_midprice(bids, asks)
        assert abs(wmid - 0.51) < 1e-9


# ---------------------------------------------------------------------------
# TestDepthImbalance
# ---------------------------------------------------------------------------


class TestDepthImbalance:
    """Order book depth imbalance."""

    def test_bid_heavy_positive(self, ingester: PMXTLOBIngester) -> None:
        bids = [(0.50, 200.0)]
        asks = [(0.51, 100.0)]
        imb = ingester._depth_imbalance(bids, asks)
        # (200 - 100) / (200 + 100) = 1/3
        assert abs(imb - 1.0 / 3.0) < 1e-9

    def test_ask_heavy_negative(self, ingester: PMXTLOBIngester) -> None:
        bids = [(0.50, 100.0)]
        asks = [(0.51, 300.0)]
        imb = ingester._depth_imbalance(bids, asks)
        # (100 - 300) / (100 + 300) = -0.5
        assert abs(imb - (-0.5)) < 1e-9

    def test_equal_zero(self, ingester: PMXTLOBIngester) -> None:
        bids = [(0.50, 100.0)]
        asks = [(0.51, 100.0)]
        imb = ingester._depth_imbalance(bids, asks)
        assert abs(imb) < 1e-9


# ---------------------------------------------------------------------------
# TestSpreadBps
# ---------------------------------------------------------------------------


class TestSpreadBps:
    """Spread in basis points."""

    def test_calculation(self, ingester: PMXTLOBIngester) -> None:
        bids = [(0.50, 100.0)]
        asks = [(0.52, 100.0)]
        # spread = 0.02, mid = 0.51, bps = 0.02/0.51*10000 ≈ 392.16
        bps = ingester._spread_bps(bids, asks)
        assert abs(bps - (0.02 / 0.51 * 10000.0)) < 0.1

    def test_narrow(self, ingester: PMXTLOBIngester) -> None:
        bids = [(0.500, 100.0)]
        asks = [(0.501, 100.0)]
        bps = ingester._spread_bps(bids, asks)
        assert 19.0 < bps < 21.0

    def test_wide(self, ingester: PMXTLOBIngester) -> None:
        bids = [(0.10, 100.0)]
        asks = [(0.90, 100.0)]
        bps = ingester._spread_bps(bids, asks)
        # spread = 0.80, mid = 0.50, bps = 16000
        assert abs(bps - 16000.0) < 1.0


# ---------------------------------------------------------------------------
# TestTotalDepth
# ---------------------------------------------------------------------------


class TestTotalDepth:
    """Total depth computation."""

    def test_multiple_levels(self, ingester: PMXTLOBIngester) -> None:
        levels = [(0.50, 100.0), (0.49, 200.0), (0.48, 50.0)]
        assert abs(ingester._total_depth(levels) - 350.0) < 1e-9

    def test_single_level(self, ingester: PMXTLOBIngester) -> None:
        levels = [(0.50, 42.0)]
        assert abs(ingester._total_depth(levels) - 42.0) < 1e-9

    def test_empty(self, ingester: PMXTLOBIngester) -> None:
        assert ingester._total_depth([]) == 0.0


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Edge cases: empty sides, single level, crossed book."""

    def test_empty_bids(self, ingester: PMXTLOBIngester) -> None:
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[],
            asks=[(0.60, 100.0)],
        )
        f = ingester.extract_features(snap)
        assert f.bid_depth == 0.0
        assert f.n_bid_levels == 0
        assert f.top_bid == 0.0
        assert f.top_ask == 0.60

    def test_empty_asks(self, ingester: PMXTLOBIngester) -> None:
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[(0.50, 100.0)],
            asks=[],
        )
        f = ingester.extract_features(snap)
        assert f.ask_depth == 0.0
        assert f.n_ask_levels == 0
        assert f.top_ask == 0.0
        assert f.top_bid == 0.50

    def test_single_level_each(self, ingester: PMXTLOBIngester) -> None:
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[(0.50, 10.0)],
            asks=[(0.55, 10.0)],
        )
        f = ingester.extract_features(snap)
        assert f.n_bid_levels == 1
        assert f.n_ask_levels == 1
        assert f.weighted_midprice == pytest.approx(0.525)
        assert f.spread_bps > 0.0

    def test_crossed_book(self, ingester: PMXTLOBIngester) -> None:
        """Best bid >= best ask → spread_bps = 0, midprice averaged."""
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[(0.55, 100.0)],
            asks=[(0.50, 100.0)],
        )
        f = ingester.extract_features(snap)
        assert f.spread_bps == 0.0
        assert f.weighted_midprice == pytest.approx(0.525)

    def test_both_sides_empty(self, ingester: PMXTLOBIngester) -> None:
        snap = PMXTSnapshot(
            token_id="t", timestamp_ms=100, bids=[], asks=[]
        )
        f = ingester.extract_features(snap)
        assert f.bid_depth == 0.0
        assert f.ask_depth == 0.0
        assert f.weighted_midprice == 0.0

    def test_max_depth_truncation(self) -> None:
        """Levels beyond max_depth are ignored."""
        cfg = PMXTLOBConfig(max_depth=2)
        ing = PMXTLOBIngester(config=cfg)
        snap = PMXTSnapshot(
            token_id="t",
            timestamp_ms=100,
            bids=[(0.50, 10.0), (0.49, 10.0), (0.48, 10.0)],
            asks=[(0.51, 10.0), (0.52, 10.0), (0.53, 10.0)],
        )
        f = ing.extract_features(snap)
        assert f.n_bid_levels == 2
        assert f.n_ask_levels == 2
        assert f.bid_depth == pytest.approx(20.0)
        assert f.ask_depth == pytest.approx(20.0)
