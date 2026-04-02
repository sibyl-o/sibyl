"""Tests for WalletClusterer — behavioral clustering, concentration discount, persistence."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.execution.wallet_cluster import (
    ClusterCentroid,
    WalletClusterConfig,
    WalletClusterer,
    WalletClusterResult,
)
from sibyl.execution.wallet_profiler import WalletProfile


def _make_profile(
    wallet: str,
    win_rate: float = 0.6,
    trade_size: float = 500.0,
    frequency: float = 5.0,
    concentration: float = 0.3,
    holding: float = 48.0,
) -> WalletProfile:
    return WalletProfile(
        wallet=wallet,
        total_trades=100,
        win_rate=win_rate,
        avg_holding_period_hours=holding,
        trade_frequency_per_day=frequency,
        avg_trade_size_usd=trade_size,
        domain_concentration=concentration,
        top_domains=["crypto", "politics"],
        max_consecutive_wins=5,
        max_consecutive_losses=3,
        edge_consistency=0.1,
        first_trade_ts="2024-01-01T00:00:00",
        last_trade_ts="2024-06-01T00:00:00",
        profiled_at="2024-06-02T00:00:00",
    )


# ── WalletClusterer.fit ──────────────────────────────────────────────


class TestWalletClusterer:
    def test_fit_basic(self) -> None:
        """10 synthetic profiles with known feature differences produce clusters."""
        config = WalletClusterConfig(n_clusters=3)
        clusterer = WalletClusterer(config)

        # Create 10 profiles with varied features to encourage distinct clusters
        profiles = {}
        for i in range(10):
            group = i % 3
            profiles[f"0x{i:03d}"] = _make_profile(
                wallet=f"0x{i:03d}",
                win_rate=0.3 + group * 0.25,
                trade_size=100.0 + group * 500.0,
                frequency=1.0 + group * 3.0,
                concentration=0.2 + group * 0.3,
                holding=12.0 + group * 24.0,
            )

        results, centroids = clusterer.fit(profiles)
        assert len(results) == 10
        assert len(centroids) == 3
        # Every wallet has a cluster assignment
        assigned_wallets = {r.wallet for r in results}
        assert assigned_wallets == set(profiles.keys())

    def test_fit_single_wallet(self) -> None:
        """1 profile → 1 cluster, id=0."""
        clusterer = WalletClusterer()
        profiles = {"0x001": _make_profile(wallet="0x001")}

        results, centroids = clusterer.fit(profiles)
        assert len(results) == 1
        assert results[0].cluster_id == 0
        assert len(centroids) == 1
        assert centroids[0].cluster_id == 0

    def test_cluster_count_capped(self) -> None:
        """n_clusters=3 with 5 wallets → exactly 3 clusters."""
        config = WalletClusterConfig(n_clusters=3)
        clusterer = WalletClusterer(config)

        profiles = {}
        for i in range(5):
            profiles[f"0x{i:03d}"] = _make_profile(
                wallet=f"0x{i:03d}",
                win_rate=0.2 + i * 0.15,
                trade_size=100.0 + i * 200.0,
            )

        results, centroids = clusterer.fit(profiles)
        cluster_ids = {r.cluster_id for r in results}
        assert len(cluster_ids) == 3

    def test_centroids_have_correct_keys(self) -> None:
        """Centroid dict has all feature columns."""
        config = WalletClusterConfig(n_clusters=2)
        clusterer = WalletClusterer(config)

        profiles = {}
        for i in range(4):
            profiles[f"0x{i:03d}"] = _make_profile(
                wallet=f"0x{i:03d}",
                win_rate=0.3 + i * 0.2,
                trade_size=100.0 + i * 300.0,
            )

        _, centroids = clusterer.fit(profiles)
        expected_keys = set(config.feature_columns)
        for c in centroids:
            assert set(c.centroid.keys()) == expected_keys


# ── cluster_concentration_discount ───────────────────────────────────


class TestClusterConcentrationDiscount:
    def test_all_different_clusters(self) -> None:
        """4 wallets in 4 clusters → discount = 1.0."""
        assignments = {"w0": 0, "w1": 1, "w2": 2, "w3": 3}
        active = ["w0", "w1", "w2", "w3"]
        d = WalletClusterer.cluster_concentration_discount("w0", active, assignments)
        assert d == 1.0

    def test_all_same_cluster(self) -> None:
        """4 wallets in cluster 0 → discount = 0.5 (floor)."""
        assignments = {"w0": 0, "w1": 0, "w2": 0, "w3": 0}
        active = ["w0", "w1", "w2", "w3"]
        d = WalletClusterer.cluster_concentration_discount("w0", active, assignments)
        # 1 distinct cluster / 4 wallets = 0.25, clamped to 0.5
        assert d == 0.5

    def test_two_clusters_four_wallets(self) -> None:
        """2 clusters → discount = 2/4 = 0.5."""
        assignments = {"w0": 0, "w1": 0, "w2": 1, "w3": 1}
        active = ["w0", "w1", "w2", "w3"]
        d = WalletClusterer.cluster_concentration_discount("w0", active, assignments)
        assert d == 0.5

    def test_empty_active_wallets(self) -> None:
        """No active wallets → 1.0."""
        d = WalletClusterer.cluster_concentration_discount("w0", [], {})
        assert d == 1.0

    def test_single_wallet(self) -> None:
        """Single wallet → 1.0 (< 2 known)."""
        assignments = {"w0": 0}
        d = WalletClusterer.cluster_concentration_discount("w0", ["w0"], assignments)
        assert d == 1.0

    def test_unknown_wallet_ignored(self) -> None:
        """Wallet not in assignments → treated as absent."""
        assignments = {"w0": 0, "w1": 1}
        active = ["w0", "w1", "w_unknown"]
        d = WalletClusterer.cluster_concentration_discount("w0", active, assignments)
        # Only w0 and w1 are known → 2 distinct clusters / 2 wallets = 1.0
        assert d == 1.0


# ── Cluster persistence ──────────────────────────────────────────────


class TestClusterPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        config = WalletClusterConfig(data_path=tmp_path / "clusters.parquet")
        clusterer = WalletClusterer(config)

        results = [
            WalletClusterResult(wallet="0xabc", cluster_id=0),
            WalletClusterResult(wallet="0xdef", cluster_id=1),
            WalletClusterResult(wallet="0x123", cluster_id=0),
        ]
        centroids = [
            ClusterCentroid(
                cluster_id=0,
                n_members=2,
                centroid={"win_rate": 0.55, "avg_trade_size_usd": 400.0},
            ),
            ClusterCentroid(
                cluster_id=1,
                n_members=1,
                centroid={"win_rate": 0.70, "avg_trade_size_usd": 800.0},
            ),
        ]

        clusterer.save(results, centroids)
        loaded_assignments, loaded_centroids = clusterer.load()

        assert len(loaded_assignments) == 3
        assert loaded_assignments["0xabc"] == 0
        assert loaded_assignments["0xdef"] == 1
        assert loaded_assignments["0x123"] == 0
        assert len(loaded_centroids) == 2
        assert loaded_centroids[0].centroid["win_rate"] == pytest.approx(0.55)
        assert loaded_centroids[1].n_members == 1

    def test_load_nonexistent_returns_empty(self, tmp_path: Path) -> None:
        config = WalletClusterConfig(data_path=tmp_path / "no_such.parquet")
        clusterer = WalletClusterer(config)

        assignments, centroids = clusterer.load()
        assert assignments == {}
        assert centroids == []
