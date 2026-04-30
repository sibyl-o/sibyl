"""Tests for FeatureStore — centralized feature management with versioning and lineage."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.feature_store import (
    FeatureLineage,
    FeatureMetadata,
    FeatureStore,
    FeatureStoreConfig,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sample_df(n_rows: int = 50, n_cols: int = 5, seed: int = 42) -> pd.DataFrame:
    """Create a small synthetic DataFrame for testing."""
    rng = np.random.RandomState(seed)
    data = {f"feat_{i}": rng.randn(n_rows) for i in range(n_cols)}
    return pd.DataFrame(data)


def _make_store(tmp_path: Path, **overrides: object) -> FeatureStore:
    """Convenience: build a FeatureStore rooted in *tmp_path*."""
    cfg = FeatureStoreConfig(store_dir=str(tmp_path / "store"), **overrides)  # type: ignore[arg-type]
    return FeatureStore(config=cfg)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestFeatureStoreConfig:
    def test_defaults(self) -> None:
        cfg = FeatureStoreConfig()
        assert cfg.store_dir == "data/feature_store"
        assert cfg.catalog_file == "catalog.json"
        assert cfg.max_versions == 10
        assert cfg.enable_lineage is True

    def test_custom_values(self) -> None:
        cfg = FeatureStoreConfig(
            store_dir="/tmp/fs",
            catalog_file="meta.json",
            max_versions=3,
            enable_lineage=False,
        )
        assert cfg.store_dir == "/tmp/fs"
        assert cfg.catalog_file == "meta.json"
        assert cfg.max_versions == 3
        assert cfg.enable_lineage is False


# ---------------------------------------------------------------------------
# Metadata dataclass
# ---------------------------------------------------------------------------


class TestFeatureMetadata:
    def test_required_fields(self) -> None:
        meta = FeatureMetadata(
            name="test",
            domain="crypto",
            version=1,
            created_at="2026-01-01T00:00:00+00:00",
            description="desc",
            feature_names=["a", "b"],
            n_features=2,
            n_rows=100,
            dtype_map={"a": "float64", "b": "int64"},
        )
        assert meta.name == "test"
        assert meta.n_features == 2
        assert meta.parent_version is None
        assert meta.source_domains is None

    def test_optional_fields(self) -> None:
        meta = FeatureMetadata(
            name="x",
            domain="shared",
            version=2,
            created_at="",
            description="",
            feature_names=[],
            n_features=0,
            n_rows=0,
            dtype_map={},
            tags=["technical"],
            parent_version=1,
            source_domains=["crypto", "economics"],
        )
        assert meta.tags == ["technical"]
        assert meta.parent_version == 1
        assert meta.source_domains == ["crypto", "economics"]


# ---------------------------------------------------------------------------
# Core registration and retrieval
# ---------------------------------------------------------------------------


class TestFeatureStore:
    def test_register_creates_parquet_and_catalog(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_rows=20, n_cols=3)
        meta = store.register("test_set", df, domain="crypto", description="test features")

        assert meta.version == 1
        assert meta.n_features == 3
        assert meta.n_rows == 20
        assert meta.domain == "crypto"
        assert meta.name == "test_set"

        parquet = Path(store._store_dir) / "crypto" / "test_set" / "v1.parquet"
        assert parquet.exists()

        catalog = json.loads(store._catalog_path.read_text())
        assert len(catalog) == 1
        assert catalog[0]["name"] == "test_set"

    def test_register_with_all_kwargs(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df()
        meta = store.register(
            "full_set",
            df,
            domain="nfl",
            description="full desc",
            extractor_class="NFLFeatureExtractor",
            tags=["fundamental", "elo"],
            source_domains=["nfl"],
        )
        assert meta.extractor_class == "NFLFeatureExtractor"
        assert meta.tags == ["fundamental", "elo"]
        assert meta.source_domains == ["nfl"]

    def test_get_returns_correct_data(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_rows=10, n_cols=2)
        store.register("roundtrip", df, domain="crypto", description="rt")

        loaded = store.get("roundtrip")
        pd.testing.assert_frame_equal(loaded, df)

    def test_get_metadata_without_loading_data(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_rows=30, n_cols=4)
        store.register("meta_only", df, domain="economics", description="meta test")

        meta = store.get_metadata("meta_only")
        assert meta.n_rows == 30
        assert meta.n_features == 4
        assert "feat_0" in meta.feature_names

    def test_get_nonexistent_raises_key_error(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        with pytest.raises(KeyError, match="not found"):
            store.get("does_not_exist")

    def test_get_metadata_nonexistent_raises_key_error(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        with pytest.raises(KeyError, match="not found"):
            store.get_metadata("nope")

    def test_dtype_map_populated(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = pd.DataFrame({"a": [1, 2], "b": [1.5, 2.5], "c": ["x", "y"]})
        meta = store.register("typed", df, domain="shared", description="typed")

        assert "int64" in meta.dtype_map["a"]
        assert "float64" in meta.dtype_map["b"]
        assert "object" in meta.dtype_map["c"]

    def test_list_features_empty_store(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        assert store.list_features() == []

    def test_list_features_by_domain(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register("a", df, domain="crypto", description="crypto set")
        store.register("b", df, domain="nfl", description="nfl set")
        store.register("c", df, domain="crypto", description="crypto set 2")

        crypto = store.list_features(domain="crypto")
        assert len(crypto) == 2
        assert all(m.domain == "crypto" for m in crypto)

    def test_list_features_by_tags(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register("t1", df, domain="crypto", description="d", tags=["technical", "vol"])
        store.register("t2", df, domain="crypto", description="d", tags=["fundamental"])
        store.register("t3", df, domain="nfl", description="d", tags=["technical", "vol", "elo"])

        vol_tech = store.list_features(tags=["technical", "vol"])
        assert len(vol_tech) == 2
        names = {m.name for m in vol_tech}
        assert names == {"t1", "t3"}


# ---------------------------------------------------------------------------
# Versioning
# ---------------------------------------------------------------------------


class TestVersioning:
    def test_auto_increment_version(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        m1 = store.register("inc", df, domain="crypto", description="v1")
        m2 = store.register("inc", df, domain="crypto", description="v2")
        m3 = store.register("inc", df, domain="crypto", description="v3")

        assert m1.version == 1
        assert m2.version == 2
        assert m3.version == 3

    def test_parent_version_set_after_v1(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        m1 = store.register("pv", df, domain="nfl", description="v1")
        m2 = store.register("pv", df, domain="nfl", description="v2")

        assert m1.parent_version is None
        assert m2.parent_version == 1

    def test_get_specific_version(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df1 = _sample_df(n_rows=10, n_cols=2)
        df2 = _sample_df(n_rows=20, n_cols=3)
        store.register("ver", df1, domain="crypto", description="v1")
        store.register("ver", df2, domain="crypto", description="v2")

        loaded_v1 = store.get("ver", version=1)
        assert len(loaded_v1) == 10
        assert len(loaded_v1.columns) == 2

        loaded_v2 = store.get("ver", version=2)
        assert len(loaded_v2) == 20
        assert len(loaded_v2.columns) == 3

    def test_get_latest_returns_newest(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df1 = _sample_df(n_rows=10, n_cols=2)
        df2 = _sample_df(n_rows=20, n_cols=3)
        store.register("latest", df1, domain="nfl", description="v1")
        store.register("latest", df2, domain="nfl", description="v2")

        latest = store.get("latest")
        assert len(latest) == 20

    def test_get_nonexistent_version_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register("one_ver", df, domain="crypto", description="v1")

        with pytest.raises(KeyError, match="version 99"):
            store.get("one_ver", version=99)

    def test_compare_versions(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df_a = pd.DataFrame({"a": [1], "b": [2], "c": [3]})
        df_b = pd.DataFrame({"b": [2], "c": [3], "d": [4], "e": [5]})
        store.register("cmp", df_a, domain="shared", description="v1")
        store.register("cmp", df_b, domain="shared", description="v2")

        diff = store.compare("cmp", 1, 2)
        assert diff["added"] == ["d", "e"]
        assert diff["removed"] == ["a"]
        assert diff["common"] == ["b", "c"]
        assert diff["n_rows_a"] == 1
        assert diff["n_rows_b"] == 1
        assert diff["n_rows_diff"] == 0

    def test_compare_row_count_diff(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        store.register("rd", _sample_df(n_rows=10, n_cols=2), domain="nfl", description="v1")
        store.register("rd", _sample_df(n_rows=50, n_cols=2), domain="nfl", description="v2")

        diff = store.compare("rd", 1, 2)
        assert diff["n_rows_diff"] == 40


# ---------------------------------------------------------------------------
# Lineage
# ---------------------------------------------------------------------------


class TestLineage:
    def test_record_lineage(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        lineage = store.record_lineage(
            feature_set_name="crypto_base",
            feature_set_version=3,
            model_id="crypto_v11",
            model_version=11,
            features_used=["feat_0", "feat_1"],
        )
        assert isinstance(lineage, FeatureLineage)
        assert lineage.feature_set_name == "crypto_base"
        assert lineage.n_features_used == 2

    def test_query_lineage_by_feature_set(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        store.record_lineage("fs_a", 1, "model_x", 1, ["a"])
        store.record_lineage("fs_b", 1, "model_y", 1, ["b"])
        store.record_lineage("fs_a", 2, "model_z", 1, ["a", "c"])

        results = store.get_lineage(feature_set_name="fs_a")
        assert len(results) == 2
        assert all(r.feature_set_name == "fs_a" for r in results)

    def test_query_lineage_by_model_id(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        store.record_lineage("fs_a", 1, "model_x", 1, ["a"])
        store.record_lineage("fs_a", 2, "model_x", 2, ["a", "b"])
        store.record_lineage("fs_b", 1, "model_y", 1, ["c"])

        results = store.get_lineage(model_id="model_x")
        assert len(results) == 2

    def test_lineage_persisted_to_disk(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        store.record_lineage("fs", 1, "m", 1, ["x"])

        raw = json.loads(store._lineage_path.read_text())
        assert len(raw) == 1
        assert raw[0]["feature_set_name"] == "fs"

    def test_lineage_disabled_skips_disk_write(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, enable_lineage=False)
        store.record_lineage("fs", 1, "m", 1, ["x"])

        # In-memory still tracked
        assert len(store.get_lineage()) == 1
        # But no file written
        assert not store._lineage_path.exists()

    def test_empty_lineage(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        assert store.get_lineage() == []
        assert store.get_lineage(feature_set_name="missing") == []
        assert store.get_lineage(model_id="missing") == []


# ---------------------------------------------------------------------------
# Cross-domain
# ---------------------------------------------------------------------------


class TestCrossDomain:
    def test_cross_domain_lookup_source_match(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register("econ_regime", df, domain="economics", description="regime signals")
        store.register("crypto_base", df, domain="crypto", description="ohlcv")

        results = store.cross_domain_lookup(source_domain="economics", target_domain="crypto")
        assert len(results) == 1
        assert results[0].domain == "economics"

    def test_cross_domain_lookup_via_source_domains(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register(
            "equities_cross",
            df,
            domain="equities",
            description="cross-domain",
            source_domains=["economics", "crypto"],
        )
        store.register("pure_equities", df, domain="equities", description="pure")

        results = store.cross_domain_lookup(source_domain="economics", target_domain="equities")
        assert len(results) == 1
        assert results[0].name == "equities_cross"

    def test_cross_domain_lookup_no_results(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register("nfl_game", df, domain="nfl", description="nfl only")

        results = store.cross_domain_lookup(source_domain="weather", target_domain="crypto")
        assert results == []

    def test_register_with_source_domains(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        meta = store.register(
            "shared_macro",
            df,
            domain="shared",
            description="macro",
            source_domains=["economics", "equities"],
        )
        assert meta.source_domains == ["economics", "equities"]


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


class TestCleanup:
    def test_delete_old_versions_default_keep(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, max_versions=2)
        df = _sample_df(n_cols=2)
        for _ in range(5):
            store.register("cleanup", df, domain="crypto", description="d")

        deleted = store.delete_old_versions("cleanup")
        assert deleted == 3

        # Only v4 and v5 remain
        remaining = store.list_features(domain="crypto")
        versions = {m.version for m in remaining}
        assert versions == {4, 5}

    def test_delete_old_versions_custom_keep(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        for _ in range(4):
            store.register("keep3", df, domain="nfl", description="d")

        deleted = store.delete_old_versions("keep3", keep=1)
        assert deleted == 3

    def test_delete_old_versions_nothing_to_delete(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, max_versions=10)
        df = _sample_df(n_cols=2)
        store.register("few", df, domain="crypto", description="d")
        store.register("few", df, domain="crypto", description="d")

        deleted = store.delete_old_versions("few")
        assert deleted == 0

    def test_delete_removes_parquet_files(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, max_versions=1)
        df = _sample_df(n_cols=2)
        store.register("pq_del", df, domain="crypto", description="d")
        store.register("pq_del", df, domain="crypto", description="d")
        store.register("pq_del", df, domain="crypto", description="d")

        v1_path = store._store_dir / "crypto" / "pq_del" / "v1.parquet"
        v2_path = store._store_dir / "crypto" / "pq_del" / "v2.parquet"
        v3_path = store._store_dir / "crypto" / "pq_del" / "v3.parquet"
        assert v1_path.exists()

        store.delete_old_versions("pq_del")
        assert not v1_path.exists()
        assert not v2_path.exists()
        assert v3_path.exists()

    def test_catalog_persists_across_instances(self, tmp_path: Path) -> None:
        """Verify that catalog written by one FeatureStore is readable by another."""
        cfg = FeatureStoreConfig(store_dir=str(tmp_path / "store"))

        store1 = FeatureStore(config=cfg)
        df = _sample_df(n_rows=15, n_cols=3)
        store1.register("persist", df, domain="crypto", description="persist test")

        # New instance, same config
        store2 = FeatureStore(config=cfg)
        meta = store2.get_metadata("persist")
        assert meta.n_rows == 15
        assert meta.n_features == 3

        loaded = store2.get("persist")
        pd.testing.assert_frame_equal(loaded, df)

    def test_multiple_domains_coexist(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _sample_df(n_cols=2)
        store.register("d1", df, domain="crypto", description="crypto")
        store.register("d2", df, domain="nfl", description="nfl")
        store.register("d3", df, domain="economics", description="econ")
        store.register("d4", df, domain="weather", description="wx")

        all_features = store.list_features()
        assert len(all_features) == 4
        domains = {m.domain for m in all_features}
        assert domains == {"crypto", "nfl", "economics", "weather"}


# ---------------------------------------------------------------------------
# auto_promote (Wedge 3A — feature-genesis pillar)
# ---------------------------------------------------------------------------


class TestAutoPromote:
    """End-to-end FeatureStore.auto_promote behavior.

    The decision rule is exhaustively unit-tested in
    test_feature_promotion.py. These tests focus on the catalog
    mutation path: tags get appended (not replaced), file_lock is
    honored, decisions for unknown candidates raise KeyError.
    """

    def _register_candidate(
        self,
        store: FeatureStore,
        name: str = "cand_x",
        domain: str = "crypto",
    ) -> None:
        df = _sample_df(n_rows=20, n_cols=1)
        store.register(
            name,
            df,
            domain=domain,
            description="autopilot candidate",
            tags=["candidate", "llm", domain],
        )

    def test_promote_adds_adopted_tag_preserves_existing(
        self,
        tmp_path: Path,
    ) -> None:
        from sibyl.learning.feature_promotion import PromotionEvidence

        store = _make_store(tmp_path)
        self._register_candidate(store, name="cand_x", domain="crypto")

        history = [
            PromotionEvidence(
                retrain_id=f"r{i}",
                shap_importance=0.10,
                shap_p50_of_active=0.05,
                shap_p10_of_active=0.01,
                psi_drift_30d=0.05,
                backtest_ic_delta=0.01,
            )
            for i in range(2)
        ]
        decision = store.auto_promote("cand_x", history)
        assert decision.action == "promote"

        meta = store.get_metadata("cand_x")
        # Adopted is appended; original tags stay (audit trail intact)
        assert "adopted" in meta.tags
        assert "candidate" in meta.tags
        assert "llm" in meta.tags
        assert "crypto" in meta.tags

    def test_deprecate_adds_deprecated_tag(self, tmp_path: Path) -> None:
        from sibyl.learning.feature_promotion import PromotionEvidence

        store = _make_store(tmp_path)
        self._register_candidate(store, name="cand_y")
        history = [
            PromotionEvidence(
                retrain_id=f"r{i}",
                shap_importance=0.005,
                shap_p50_of_active=0.05,
                shap_p10_of_active=0.01,
                psi_drift_30d=0.05,
                backtest_ic_delta=0.001,
            )
            for i in range(2)
        ]
        decision = store.auto_promote("cand_y", history)
        assert decision.action == "deprecate"

        meta = store.get_metadata("cand_y")
        assert "deprecated" in meta.tags

    def test_hold_does_not_mutate_tags(self, tmp_path: Path) -> None:
        from sibyl.learning.feature_promotion import PromotionEvidence

        store = _make_store(tmp_path)
        self._register_candidate(store, name="cand_z")
        # Single pass — insufficient streak.
        history = [
            PromotionEvidence(
                retrain_id="r1",
                shap_importance=0.10,
                shap_p50_of_active=0.05,
                shap_p10_of_active=0.01,
                psi_drift_30d=0.05,
                backtest_ic_delta=0.01,
            )
        ]
        decision = store.auto_promote("cand_z", history)
        assert decision.action == "hold"

        meta = store.get_metadata("cand_z")
        assert "adopted" not in meta.tags
        assert "deprecated" not in meta.tags
        # Original tags untouched
        assert set(meta.tags) == {"candidate", "llm", "crypto"}

    def test_unknown_candidate_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        with pytest.raises(KeyError):
            store.auto_promote("nonexistent", [])

    def test_idempotent_re_promote(self, tmp_path: Path) -> None:
        """Re-running on already-adopted candidate is hold + no-op."""
        from sibyl.learning.feature_promotion import PromotionEvidence

        store = _make_store(tmp_path)
        self._register_candidate(store, name="cand_a")
        history = [
            PromotionEvidence(
                retrain_id=f"r{i}",
                shap_importance=0.10,
                shap_p50_of_active=0.05,
                shap_p10_of_active=0.01,
                psi_drift_30d=0.05,
                backtest_ic_delta=0.01,
            )
            for i in range(2)
        ]
        first = store.auto_promote("cand_a", history)
        assert first.action == "promote"

        # Same history, second call — already terminal, holds.
        second = store.auto_promote("cand_a", history)
        assert second.action == "hold"
        assert second.reason == "terminal_state"

        # Tags should still be exactly one "adopted"
        meta = store.get_metadata("cand_a")
        assert meta.tags.count("adopted") == 1
