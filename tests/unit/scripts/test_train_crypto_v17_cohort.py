"""Tests for scripts/train_crypto_v17_cohort.py — v17 Phase 1b.

Cover the CLI plumbing layer (arg parsing, dispatch order, idempotency,
dry-run, JSON summary). Heavy sample-generation + trainer machinery is
mocked — those layers have their own tests.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.models.registry import ModelEntry, ModelRegistry


def _load_module():
    """Import scripts/train_crypto_v17_cohort.py without packaging it."""
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "train_crypto_v17_cohort",
        repo_root / "scripts" / "train_crypto_v17_cohort.py",
    )
    assert spec and spec.loader, "could not locate train_crypto_v17_cohort.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def driver():
    return _load_module()


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json")


@pytest.fixture
def sample_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "as_of": pd.date_range("2026-01-01", periods=4, freq="h", tz="UTC"),
            "label": [0, 1, 0, 1],
            "feat_a": [0.0, 0.1, 0.2, 0.3],
        }
    )


def _patch_train_and_register(driver, monkeypatch):
    """Replace driver.train_and_register so tests don't hit real trainers."""
    calls: list[dict] = []

    def fake(*, architecture, model_id, registry, **kw):
        entry = ModelEntry(
            model_id=model_id,
            domain="crypto",
            version=17,
            path=f"models/{model_id}",
            status="experimental",
            trained_at="2026-05-17T00:00:00+00:00",
            registered_at="2026-05-17T00:00:00+00:00",
            n_features=1,
            features=["feat_a"],
            hyperparams=kw.get("train_kwargs") or {},
        )
        registry.register(entry)
        calls.append({"architecture": architecture, "model_id": model_id, **kw})
        return entry

    monkeypatch.setattr(driver, "train_and_register", fake)
    return calls


class TestRunCohort:
    def test_dispatches_one_call_per_arch(self, driver, sample_df, registry, tmp_path, monkeypatch):
        calls = _patch_train_and_register(driver, monkeypatch)
        results = driver.run_cohort(
            architectures=["tft", "mamba", "wavenet"],
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path,
            registry=registry,
            train_kwargs={},
            overwrite=False,
            cohort_version="v17",
            dry_run=False,
        )
        assert [c["architecture"] for c in calls] == ["tft", "mamba", "wavenet"]
        assert all(r["status"] == "trained" for r in results)

    def test_dry_run_does_not_train(self, driver, sample_df, registry, tmp_path, monkeypatch):
        calls = _patch_train_and_register(driver, monkeypatch)
        results = driver.run_cohort(
            architectures=["tft", "mamba"],
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path,
            registry=registry,
            train_kwargs={},
            overwrite=False,
            cohort_version="v17",
            dry_run=True,
        )
        assert calls == []
        assert all(r["status"] == "would-train" for r in results)

    def test_skips_already_registered(self, driver, sample_df, registry, tmp_path, monkeypatch):
        # Pre-register one arch
        registry.register(
            ModelEntry(
                model_id="crypto_tft_v17",
                domain="crypto",
                version=17,
                path="models/crypto_tft_v17",
                status="experimental",
                trained_at="2026-05-01T00:00:00+00:00",
                registered_at="2026-05-01T00:00:00+00:00",
                n_features=1,
            )
        )
        calls = _patch_train_and_register(driver, monkeypatch)
        results = driver.run_cohort(
            architectures=["tft", "mamba"],
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path,
            registry=registry,
            train_kwargs={},
            overwrite=False,
            cohort_version="v17",
            dry_run=False,
        )
        # Only mamba was trained.
        assert [c["architecture"] for c in calls] == ["mamba"]
        statuses = {r["architecture"]: r["status"] for r in results}
        assert statuses == {"tft": "already-trained", "mamba": "trained"}

    def test_overwrite_forces_retrain(self, driver, sample_df, registry, tmp_path, monkeypatch):
        registry.register(
            ModelEntry(
                model_id="crypto_tft_v17",
                domain="crypto",
                version=17,
                path="models/crypto_tft_v17",
                status="experimental",
                trained_at="2026-05-01T00:00:00+00:00",
                registered_at="2026-05-01T00:00:00+00:00",
                n_features=1,
            )
        )
        calls = _patch_train_and_register(driver, monkeypatch)
        driver.run_cohort(
            architectures=["tft"],
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path,
            registry=registry,
            train_kwargs={},
            overwrite=True,
            cohort_version="v17",
            dry_run=False,
        )
        assert len(calls) == 1
        assert calls[0]["overwrite"] is True

    def test_train_kwargs_passed_through(self, driver, sample_df, registry, tmp_path, monkeypatch):
        calls = _patch_train_and_register(driver, monkeypatch)
        driver.run_cohort(
            architectures=["tft"],
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path,
            registry=registry,
            train_kwargs={"n_epochs": 99, "lookback": 7},
            overwrite=False,
            cohort_version="v17",
            dry_run=False,
        )
        assert calls[0]["train_kwargs"] == {"n_epochs": 99, "lookback": 7}

    def test_cohort_version_override(self, driver, sample_df, registry, tmp_path, monkeypatch):
        calls = _patch_train_and_register(driver, monkeypatch)
        driver.run_cohort(
            architectures=["tft"],
            sample_df=sample_df,
            feature_cols=["feat_a"],
            output_root=tmp_path,
            registry=registry,
            train_kwargs={},
            overwrite=False,
            cohort_version="v18",
            dry_run=False,
        )
        assert calls[0]["model_id"] == "crypto_tft_v18"


class TestArgParse:
    def test_default_architectures_is_all_five(self, driver):
        parser = driver._build_parser()
        args = parser.parse_args([])
        # CLI doesn't populate the default — that happens in main(). But
        # the choices list MUST cover all 5.
        choices = parser._actions[[a.dest for a in parser._actions].index("arch")].choices
        assert set(choices) == {"tft", "mamba", "itransformer", "kan", "wavenet"}
        # No --arch flag → args.arch is None (driver fills default in main).
        assert args.arch is None

    def test_repeated_arch_flags(self, driver):
        args = driver._build_parser().parse_args(["--arch", "tft", "--arch", "mamba"])
        assert args.arch == ["tft", "mamba"]

    def test_invalid_arch_rejected(self, driver):
        with pytest.raises(SystemExit):
            driver._build_parser().parse_args(["--arch", "not_a_real_arch"])

    def test_train_kwarg_overrides(self, driver):
        args = driver._build_parser().parse_args(
            ["--n-epochs", "42", "--lookback", "60", "--batch-size", "16"]
        )
        kwargs = driver._build_train_kwargs(args)
        assert kwargs == {"n_epochs": 42, "lookback": 60, "batch_size": 16}

    def test_train_kwargs_empty_when_unset(self, driver):
        args = driver._build_parser().parse_args([])
        assert driver._build_train_kwargs(args) == {}


class TestMain:
    def test_dry_run_skips_sample_load(self, driver, registry, tmp_path, monkeypatch):
        # Patch out _build_samples — dry-run should NOT call it.
        mock_build = MagicMock(side_effect=RuntimeError("should not be called"))
        monkeypatch.setattr(driver, "_build_samples", mock_build)

        # Use a tmp registry path so main() doesn't touch the real one.
        rc = driver.main(
            [
                "--dry-run",
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path),
            ]
        )
        assert rc == 0
        mock_build.assert_not_called()


# ── --max-samples (task #51) ────────────────────────────────────────


class TestMaxSamples:
    """Cap rows after generate_samples to avoid OOM on the full grid."""

    def test_default_is_none(self, driver):
        args = driver._build_parser().parse_args([])
        assert args.max_samples is None

    def test_flag_parses(self, driver):
        args = driver._build_parser().parse_args(["--max-samples", "150000"])
        assert args.max_samples == 150000

    def test_caps_sample_df_when_set(self, driver, registry, tmp_path, monkeypatch):
        """When --max-samples < len(sample_df), keep the tail."""
        import pandas as pd

        # 100-row fixture sample frame.
        big_df = pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=100, freq="h", tz="UTC"),
                "label": [i % 2 for i in range(100)],
                "feat_a": list(range(100)),
            }
        )

        # Stub _build_samples → return the big frame.
        monkeypatch.setattr(driver, "_build_samples", lambda **kw: (big_df, ["feat_a"]))

        # Capture what run_cohort actually receives.
        captured = {}

        def fake_run_cohort(*, sample_df, **kw):
            captured["n_rows"] = len(sample_df)
            captured["first_row_idx"] = int(sample_df.index[0])
            captured["last_row_idx"] = int(sample_df.index[-1])
            return []

        monkeypatch.setattr(driver, "run_cohort", fake_run_cohort)

        rc = driver.main(
            [
                "--max-samples",
                "20",
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path),
            ]
        )
        assert rc == 0
        assert captured["n_rows"] == 20
        # Tail-keep: should be the LAST 20 rows of the original frame
        # (indices 80-99 in the original, reset to 0-19 after slice).
        assert captured["first_row_idx"] == 0
        assert captured["last_row_idx"] == 19

    def test_noop_when_cap_larger_than_data(self, driver, registry, tmp_path, monkeypatch):
        """--max-samples larger than len(sample_df) is a no-op."""
        import pandas as pd

        small_df = pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=5, freq="h", tz="UTC"),
                "label": [0, 1, 0, 1, 0],
                "feat_a": [0, 1, 2, 3, 4],
            }
        )
        monkeypatch.setattr(driver, "_build_samples", lambda **kw: (small_df, ["feat_a"]))
        captured = {}

        def fake_run_cohort(*, sample_df, **kw):
            captured["n_rows"] = len(sample_df)
            return []

        monkeypatch.setattr(driver, "run_cohort", fake_run_cohort)

        rc = driver.main(
            [
                "--max-samples",
                "100",
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path),
            ]
        )
        assert rc == 0
        assert captured["n_rows"] == 5  # unchanged


# ── --samples-cache + --samples-only (post-OOM hardening) ───────────


class TestSamplesCache:
    """Cache the labeled sample frame so per-arch processes share one
    generate_samples run.

    Closes the OOM aftermath of 2026-05-21: single-invocation training
    accumulated memory across arches (30 GB mem + 42.9 GB swap = 73 GB
    working set, OOM-killed mid-KAN-calibration). Per-arch processes
    release memory cleanly between archs, but only if sample-gen
    doesn't run 5×7h.
    """

    def test_default_is_none(self, driver):
        args = driver._build_parser().parse_args([])
        assert args.samples_cache is None
        assert args.samples_only is False

    def test_flags_parse(self, driver):
        args = driver._build_parser().parse_args(
            ["--samples-cache", "/tmp/x.parquet", "--samples-only"]
        )
        assert args.samples_cache == "/tmp/x.parquet"
        assert args.samples_only is True

    def test_cache_hit_skips_generate(self, driver, registry, tmp_path, monkeypatch):
        """Parquet exists → generate_samples is NOT called."""
        import pandas as pd

        # Prime the cache with a fake DF that has at least the
        # extractor's first-declared feature as a column.
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor(interval="1h")
        feat = list(ext.feature_names())[:3]
        cache = tmp_path / "samples.parquet"
        df = pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=50, freq="h", tz="UTC"),
                "label": [i % 2 for i in range(50)],
                **{f: list(range(50)) for f in feat},
            }
        )
        df.to_parquet(cache, compression="snappy", index=False)

        # _build_samples should NOT be called on a cache hit.
        sentinel = MagicMock(side_effect=RuntimeError("should not run generate_samples"))
        monkeypatch.setattr(driver, "_build_samples", sentinel)
        captured = {}

        def fake_run_cohort(*, sample_df, feature_cols, **kw):
            captured["n_rows"] = len(sample_df)
            captured["n_features"] = len(feature_cols)
            return []

        monkeypatch.setattr(driver, "run_cohort", fake_run_cohort)

        rc = driver.main(
            [
                "--samples-cache",
                str(cache),
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        sentinel.assert_not_called()
        assert captured["n_rows"] == 50
        # All 3 fake feature cols should be picked up.
        assert captured["n_features"] == 3

    def test_cache_miss_writes_cache(self, driver, registry, tmp_path, monkeypatch):
        """No file at cache path → generate_samples runs + writes the parquet."""
        import pandas as pd

        cache = tmp_path / "samples.parquet"
        assert not cache.exists()

        # Stub _build_samples → returns a DataFrame.
        df = pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=20, freq="h", tz="UTC"),
                "label": [i % 2 for i in range(20)],
                "feat_a": list(range(20)),
            }
        )
        monkeypatch.setattr(driver, "_build_samples", lambda **kw: (df, ["feat_a"]))
        monkeypatch.setattr(driver, "run_cohort", lambda **kw: [])

        rc = driver.main(
            [
                "--samples-cache",
                str(cache),
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        assert cache.is_file(), "cache should be written after generation"
        # Round-trip the parquet.
        loaded = pd.read_parquet(cache)
        assert len(loaded) == 20
        assert "feat_a" in loaded.columns

    def test_samples_only_exits_without_training(self, driver, registry, tmp_path, monkeypatch):
        """--samples-only skips run_cohort entirely."""
        import pandas as pd

        df = pd.DataFrame(
            {
                "as_of": pd.date_range("2026-01-01", periods=10, freq="h", tz="UTC"),
                "label": [0, 1] * 5,
                "feat_a": list(range(10)),
            }
        )
        monkeypatch.setattr(driver, "_build_samples", lambda **kw: (df, ["feat_a"]))
        sentinel = MagicMock(side_effect=RuntimeError("should not run_cohort"))
        monkeypatch.setattr(driver, "run_cohort", sentinel)

        cache = tmp_path / "samples.parquet"
        rc = driver.main(
            [
                "--samples-cache",
                str(cache),
                "--samples-only",
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        sentinel.assert_not_called()
        assert cache.is_file()


class TestAvailabilityFilter:
    """The NaN-floor fix: drop dead/sparse features so the DL nets train on
    real signal instead of nan_to_num'd constant-zero noise (which makes them
    emit near-0.5 → coin-flip Brier IC ~0.75)."""

    def _panel(self) -> pd.DataFrame:
        # 10 rows: feat_full 100% populated, feat_dead all-NaN, feat_sparse 20%.

        return pd.DataFrame(
            {
                "feat_full": [float(i) for i in range(10)],
                "feat_dead": [float("nan")] * 10,
                "feat_sparse": [1.0, 2.0] + [float("nan")] * 8,  # 20% available
            }
        )

    def test_drops_dead_and_sparse_below_threshold(self, driver):
        cols = ["feat_full", "feat_dead", "feat_sparse"]
        kept = driver._apply_availability_filter(self._panel(), cols, 50.0)
        assert kept == ["feat_full"]  # only the >=50% feature survives

    def test_threshold_zero_keeps_everything(self, driver):
        cols = ["feat_full", "feat_dead", "feat_sparse"]
        kept = driver._apply_availability_filter(self._panel(), cols, 0.0)
        assert kept == cols  # disabled → no filtering

    def test_lower_threshold_keeps_sparse(self, driver):
        cols = ["feat_full", "feat_dead", "feat_sparse"]
        kept = driver._apply_availability_filter(self._panel(), cols, 15.0)
        # feat_sparse is 20% available → survives a 15% cut; feat_dead (0%) doesn't.
        assert set(kept) == {"feat_full", "feat_sparse"}

    def test_all_dropped_raises(self, driver):

        panel = pd.DataFrame({"a": [float("nan")] * 5, "b": [float("nan")] * 5})
        with pytest.raises(RuntimeError, match="dropped ALL features"):
            driver._apply_availability_filter(panel, ["a", "b"], 50.0)

    def test_cli_flag_default_is_50(self, driver):
        args = driver._build_parser().parse_args([])
        assert args.min_availability_pct == 50.0

    def test_cli_flag_override(self, driver):
        args = driver._build_parser().parse_args(["--min-availability-pct", "0"])
        assert args.min_availability_pct == 0.0
