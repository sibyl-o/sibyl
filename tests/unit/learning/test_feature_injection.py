"""Unit tests for inject_adopted_features."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.feature_injection import InjectionResult, inject_adopted_features
from sibyl.learning.feature_store import FeatureStore, FeatureStoreConfig


@pytest.fixture
def store(tmp_path: Path) -> FeatureStore:
    return FeatureStore(FeatureStoreConfig(store_dir=str(tmp_path / "fs")))


@pytest.fixture
def base_df() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    n = 200
    return pd.DataFrame(
        {
            "target": rng.normal(0, 1, size=n),
            "volume_30d": rng.uniform(50, 150, size=n),
            "volume_90d": rng.uniform(80, 120, size=n),
            "close_return_5d": rng.normal(0, 0.5, size=n),
        }
    )


def _register_adopted(
    store: FeatureStore,
    name: str,
    formula: str,
    *,
    domain: str = "crypto",
    extra_tags: list[str] | None = None,
) -> None:
    """Helper: register a 1-col DF as an adopted candidate."""
    df = pd.DataFrame({name: [0.0]})
    tags = ["candidate", "llm", domain, "adopted"]
    if extra_tags:
        tags.extend(extra_tags)
    store.register(
        name=name,
        df=df,
        domain=domain,
        description="test adopted",
        tags=tags,
        formula=formula,
    )


# ---------------------------------------------------------------------------
# Empty-store / no-adopted paths
# ---------------------------------------------------------------------------


class TestEmptyStore:
    def test_no_features_returns_unchanged_df(
        self, store: FeatureStore, base_df: pd.DataFrame
    ) -> None:
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert list(out.columns) == list(base_df.columns)
        assert result.injected == []
        assert result.skipped == []

    def test_returns_copy_not_input_object(
        self, store: FeatureStore, base_df: pd.DataFrame
    ) -> None:
        out, _ = inject_adopted_features(base_df, domain="crypto", store=store)
        assert out is not base_df

    def test_only_candidates_no_adopted(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        # Register a candidate without "adopted" tag.
        store.register(
            name="not_yet_adopted",
            df=pd.DataFrame({"not_yet_adopted": [0.0]}),
            domain="crypto",
            description="candidate only",
            tags=["candidate", "llm", "crypto"],
            formula="ratio(volume_30d, volume_90d)",
        )
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert "not_yet_adopted" not in out.columns
        assert result.injected == []


# ---------------------------------------------------------------------------
# Successful injection
# ---------------------------------------------------------------------------


class TestSuccessfulInjection:
    def test_single_adopted_feature_injected(
        self, store: FeatureStore, base_df: pd.DataFrame
    ) -> None:
        _register_adopted(store, "vol_ratio", "ratio(volume_30d, volume_90d)")
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert "vol_ratio" in out.columns
        assert result.injected == ["vol_ratio"]
        # Re-evaluated against actual data — values should match formula
        expected = base_df["volume_30d"] / base_df["volume_90d"]
        np.testing.assert_allclose(out["vol_ratio"].values, expected.values, rtol=1e-9)

    def test_multiple_adopted_features(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        _register_adopted(store, "vol_ratio", "ratio(volume_30d, volume_90d)")
        _register_adopted(store, "vol_log", "log(volume_30d)")
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert {"vol_ratio", "vol_log"} <= set(out.columns)
        assert set(result.injected) == {"vol_ratio", "vol_log"}

    def test_input_df_not_mutated(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        _register_adopted(store, "vol_ratio", "ratio(volume_30d, volume_90d)")
        original_cols = list(base_df.columns)
        inject_adopted_features(base_df, domain="crypto", store=store)
        # Caller's DF is untouched
        assert list(base_df.columns) == original_cols
        assert "vol_ratio" not in base_df.columns


# ---------------------------------------------------------------------------
# Domain isolation
# ---------------------------------------------------------------------------


class TestDomainIsolation:
    def test_other_domain_features_ignored(
        self, store: FeatureStore, base_df: pd.DataFrame
    ) -> None:
        _register_adopted(store, "equities_thing", "log(volume_30d)", domain="equities")
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert "equities_thing" not in out.columns
        assert result.injected == []

    def test_correct_domain_picked_when_both_present(
        self,
        store: FeatureStore,
        base_df: pd.DataFrame,
    ) -> None:
        _register_adopted(store, "crypto_only", "ratio(volume_30d, volume_90d)", domain="crypto")
        _register_adopted(store, "eq_only", "log(volume_30d)", domain="equities")
        out_crypto, r_crypto = inject_adopted_features(base_df, domain="crypto", store=store)
        out_eq, r_eq = inject_adopted_features(base_df, domain="equities", store=store)
        assert "crypto_only" in out_crypto.columns
        assert "eq_only" not in out_crypto.columns
        assert "eq_only" in out_eq.columns
        assert "crypto_only" not in out_eq.columns


# ---------------------------------------------------------------------------
# Skip reasons
# ---------------------------------------------------------------------------


class TestSkipReasons:
    def test_no_formula_skips(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        # Pre-2026-05-01 candidates lack formulas. Skip rather than crash.
        store.register(
            name="legacy_no_formula",
            df=pd.DataFrame({"legacy_no_formula": [0.0]}),
            domain="crypto",
            description="legacy",
            tags=["candidate", "llm", "crypto", "adopted"],
            formula=None,
        )
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert "legacy_no_formula" not in out.columns
        assert any(reason == "no_formula_recorded" for _, reason in result.skipped)

    def test_formula_error_skips(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        _register_adopted(store, "bad_feat", "ratio(does_not_exist, volume_90d)")
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert "bad_feat" not in out.columns
        assert any(reason.startswith("formula_error") for _, reason in result.skipped)

    def test_name_collision_skips(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        # Adopted feature shares a name with an existing column — skip.
        _register_adopted(store, "volume_30d", "log(volume_90d)")
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        # Existing 'volume_30d' values preserved
        np.testing.assert_array_equal(out["volume_30d"].values, base_df["volume_30d"].values)
        assert any(reason == "name_collision" for _, reason in result.skipped)

    def test_deprecated_skipped_by_default(
        self, store: FeatureStore, base_df: pd.DataFrame
    ) -> None:
        # An adopted feature that was later deprecated.
        _register_adopted(
            store,
            "vol_dep",
            "log(volume_30d)",
            extra_tags=["deprecated"],
        )
        out, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert "vol_dep" not in out.columns

    def test_deprecated_can_be_included_via_flag(
        self, store: FeatureStore, base_df: pd.DataFrame
    ) -> None:
        _register_adopted(store, "vol_dep", "log(volume_30d)", extra_tags=["deprecated"])
        out, result = inject_adopted_features(
            base_df, domain="crypto", store=store, skip_deprecated=False
        )
        assert "vol_dep" in out.columns


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


class TestRobustness:
    def test_store_outage_returns_unchanged(self, base_df: pd.DataFrame) -> None:
        class _BrokenStore:
            def list_features(self, **_: object) -> list:
                raise RuntimeError("simulated PG outage")

        out, result = inject_adopted_features(base_df, domain="crypto", store=_BrokenStore())
        assert list(out.columns) == list(base_df.columns)
        assert result.injected == []

    def test_result_is_frozen(self, store: FeatureStore, base_df: pd.DataFrame) -> None:
        _, result = inject_adopted_features(base_df, domain="crypto", store=store)
        assert isinstance(result, InjectionResult)
        with pytest.raises(Exception):
            result.injected = ["x"]  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Cross-domain sanity: same helper works for equities, nfl, etc.
# ---------------------------------------------------------------------------


class TestAllDomainsSupported:
    @pytest.mark.parametrize(
        "domain",
        ["crypto", "equities", "nfl", "mlb", "nhl", "weather", "economics"],
    )
    def test_helper_works_for_each_plugin_domain(
        self,
        store: FeatureStore,
        base_df: pd.DataFrame,
        domain: str,
    ) -> None:
        # Register a domain-specific adopted feature
        _register_adopted(
            store,
            f"{domain}_test_feat",
            "ratio(volume_30d, volume_90d)",
            domain=domain,
        )
        out, result = inject_adopted_features(base_df, domain=domain, store=store)
        assert f"{domain}_test_feat" in out.columns
        assert result.injected == [f"{domain}_test_feat"]


# ---------------------------------------------------------------------------
# Trainer wiring contract — each domain trainer must call the helper
# ---------------------------------------------------------------------------


class TestTrainerWiringContract:
    """Each trainer must reference inject_adopted_features.

    This is a guardrail against regressions: future refactors that
    accidentally remove the FS hop will fail this test rather than
    silently send the trainer back to the byte-identical-retrain
    asymptote.
    """

    def _read_trainer_source(self, rel_path: str) -> str:
        from pathlib import Path

        path = Path(__file__).resolve().parents[3] / "src" / "sibyl" / rel_path
        if not path.exists():
            pytest.skip(f"trainer not found: {path}")
        return path.read_text()

    def test_crypto_trainer_calls_inject_adopted_features(self) -> None:
        src = self._read_trainer_source("domains/crypto/trainer.py")
        assert "inject_adopted_features" in src, (
            "crypto trainer must call inject_adopted_features to "
            "consume FS-adopted candidates; without this hop, retrains "
            "produce byte-identical accuracy (the 2026-05-01 asymptote)"
        )

    def test_equities_trainer_calls_inject_adopted_features(self) -> None:
        src = self._read_trainer_source("domains/equities/trainer.py")
        assert "inject_adopted_features" in src, (
            "equities trainer must call inject_adopted_features to consume FS-adopted candidates"
        )

    @pytest.mark.parametrize(
        "trainer_path",
        [
            "domains/nfl/trainer.py",
            "domains/mlb/trainer.py",
            "domains/nhl/trainer.py",
            "domains/weather/trainer.py",
            # Note: economics uses a Bayesian/Stan trainer (no XGBoost
            # feature_cols surface to inject into); the DSL formula
            # pattern doesn't apply. Excluded by design.
        ],
    )
    def test_each_domain_trainer_calls_inject_adopted_features(
        self,
        trainer_path: str,
    ) -> None:
        """Path 1D guardrail: every XGBoost-based plugin domain trainer
        must call the helper. Future refactors that drop the call will
        fail this test instead of silently sending a domain back to the
        byte-identical-retrain asymptote."""
        src = self._read_trainer_source(trainer_path)
        helper = (
            "inject_sports_features"
            if "/weather/" not in trainer_path
            else "inject_adopted_features"
        )
        assert helper in src, (
            f"{trainer_path} must call {helper}. "
            "All 7 plugin domains must consume the FS adopted pool "
            "or their retrains will hit the asymptote."
        )
