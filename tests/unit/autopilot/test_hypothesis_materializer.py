"""Unit tests for the HYPOTHESIS → candidate materializer (Wedge 3C)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.autopilot.hypothesis_materializer import (
    FeatureAddition,
    materialize,
    parse_feature_addition,
)
from sibyl.learning.feature_store import FeatureStore, FeatureStoreConfig

# ---------------------------------------------------------------------------
# parse_feature_addition
# ---------------------------------------------------------------------------


class TestParseFeatureAddition:
    def test_bare_string(self) -> None:
        item = parse_feature_addition("vol_ratio")
        assert item == FeatureAddition(name="vol_ratio", formula=None)

    def test_dict_with_formula(self) -> None:
        item = parse_feature_addition(
            {"name": "vol_ratio", "formula": "ratio(volume_30d, volume_90d)"}
        )
        assert item is not None
        assert item.name == "vol_ratio"
        assert item.formula == "ratio(volume_30d, volume_90d)"

    def test_dict_without_formula(self) -> None:
        item = parse_feature_addition({"name": "vol_ratio"})
        assert item == FeatureAddition(name="vol_ratio", formula=None)

    def test_dict_empty_formula_treated_as_none(self) -> None:
        item = parse_feature_addition({"name": "vol_ratio", "formula": "  "})
        assert item is not None
        assert item.formula is None

    def test_empty_string_returns_none(self) -> None:
        assert parse_feature_addition("") is None
        assert parse_feature_addition("   ") is None

    def test_dict_without_name_returns_none(self) -> None:
        assert parse_feature_addition({"formula": "x"}) is None
        assert parse_feature_addition({}) is None

    def test_unknown_type_returns_none(self) -> None:
        assert parse_feature_addition(42) is None
        assert parse_feature_addition(None) is None
        assert parse_feature_addition([1, 2]) is None


# ---------------------------------------------------------------------------
# materialize — bare-name passthrough
# ---------------------------------------------------------------------------


class TestMaterializeBareNames:
    def test_bare_names_pass_through(self) -> None:
        result = materialize(["a", "b", "c"], domain="crypto")
        assert result.names == ["a", "b", "c"]
        assert result.registered == []
        assert result.skipped == []

    def test_unparseable_items_dropped(self) -> None:
        result = materialize(["valid", 42, None, ""], domain="crypto")
        assert result.names == ["valid"]
        assert len(result.skipped) == 3


# ---------------------------------------------------------------------------
# materialize — formula registration
# ---------------------------------------------------------------------------


@pytest.fixture
def hist_df() -> pd.DataFrame:
    rng = np.random.default_rng(42)
    n = 300
    target = rng.normal(0, 1, size=n)
    return pd.DataFrame(
        {
            "target": target,
            "volume_30d": rng.uniform(50, 150, size=n),
            "volume_90d": rng.uniform(80, 120, size=n),
            "close_return_5d": target + rng.normal(0, 0.5, size=n),
        }
    )


@pytest.fixture
def store(tmp_path: Path) -> FeatureStore:
    return FeatureStore(FeatureStoreConfig(store_dir=str(tmp_path / "fs")))


class TestMaterializeFormulas:
    def test_formula_skipped_without_store(self, hist_df: pd.DataFrame) -> None:
        result = materialize(
            [{"name": "vr", "formula": "ratio(volume_30d, volume_90d)"}],
            domain="crypto",
            historical_df=hist_df,
            store=None,
        )
        assert result.names == []
        assert result.registered == []
        assert result.skipped == [("vr", "no_store_or_data")]

    def test_formula_skipped_without_data(self, store: FeatureStore) -> None:
        result = materialize(
            [{"name": "vr", "formula": "ratio(volume_30d, volume_90d)"}],
            domain="crypto",
            historical_df=None,
            store=store,
        )
        assert result.names == []
        assert ("vr", "no_store_or_data") in result.skipped

    def test_valid_formula_registers(
        self,
        hist_df: pd.DataFrame,
        store: FeatureStore,
    ) -> None:
        items = [
            {
                "name": "vol_ratio_signed",
                "formula": "ratio(volume_30d, volume_90d) * sign(close_return_5d)",
            }
        ]
        result = materialize(
            items,
            domain="crypto",
            historical_df=hist_df,
            store=store,
        )
        assert "vol_ratio_signed" in result.names
        assert "vol_ratio_signed" in result.registered
        # Was actually written to the catalog
        meta = store.get_metadata("vol_ratio_signed")
        assert "candidate" in meta.tags
        assert "from_hypothesis" in meta.tags
        assert "crypto" in meta.tags

    def test_invalid_formula_drops(
        self,
        hist_df: pd.DataFrame,
        store: FeatureStore,
    ) -> None:
        items = [{"name": "bad_feat", "formula": "ratio(does_not_exist, volume_90d)"}]
        result = materialize(
            items,
            domain="crypto",
            historical_df=hist_df,
            store=store,
        )
        assert "bad_feat" not in result.names
        assert any(reason.startswith("formula_error") for _, reason in result.skipped)

    def test_constant_formula_rejected_by_validator(
        self,
        hist_df: pd.DataFrame,
        store: FeatureStore,
    ) -> None:
        # ratio(X, X) = 1.0 everywhere → fails variance check.
        items = [{"name": "constant_feat", "formula": "ratio(volume_90d, volume_90d)"}]
        result = materialize(
            items,
            domain="crypto",
            historical_df=hist_df,
            store=store,
        )
        assert "constant_feat" not in result.names
        assert any(reason.startswith("validator_rejected") for _, reason in result.skipped)

    def test_duplicate_name_dropped(
        self,
        hist_df: pd.DataFrame,
        store: FeatureStore,
    ) -> None:
        # Pre-register
        store.register(
            "vol_ratio",
            df=pd.DataFrame({"vol_ratio": [0.1, 0.2]}),
            domain="crypto",
            description="prior",
            tags=["candidate", "llm", "crypto"],
        )
        result = materialize(
            [{"name": "vol_ratio", "formula": "ratio(volume_30d, volume_90d)"}],
            domain="crypto",
            historical_df=hist_df,
            store=store,
        )
        assert "vol_ratio" not in result.names
        assert any(reason == "already_registered" for _, reason in result.skipped)


# ---------------------------------------------------------------------------
# Mixed bare + formula
# ---------------------------------------------------------------------------


class TestMixedItems:
    def test_bare_and_formula_coexist(
        self,
        hist_df: pd.DataFrame,
        store: FeatureStore,
    ) -> None:
        items = [
            "existing_bare_feat",
            {
                "name": "new_formula_feat",
                "formula": "ratio(volume_30d, volume_90d) * sign(close_return_5d)",
            },
            "another_bare",
        ]
        result = materialize(
            items,
            domain="crypto",
            historical_df=hist_df,
            store=store,
        )
        assert set(result.names) == {
            "existing_bare_feat",
            "new_formula_feat",
            "another_bare",
        }
        assert result.registered == ["new_formula_feat"]


# ---------------------------------------------------------------------------
# MaterializationResult shape
# ---------------------------------------------------------------------------


class TestResultShape:
    def test_result_is_frozen(self) -> None:
        r = materialize([], domain="crypto")
        with pytest.raises(Exception):
            r.names = ["x"]  # type: ignore[misc]

    def test_default_lists(self) -> None:
        r = materialize([], domain="crypto")
        assert r.names == []
        assert r.registered == []
        assert r.skipped == []
