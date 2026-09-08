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


# ── #2154: the --max-samples tail slice ran on an ASSET-MAJOR frame ──


class _OrderingStore:
    """Minimal CryptoDataStore double: N hourly bars per asset, no extras.

    ``query_engine = None`` selects ``generate_samples``' pandas path, so the
    frame under test is built by the REAL accumulation loop rather than by the
    test. That matters: the defect IS the row ordering, so a hand-built frame
    would assert nothing.
    """

    def __init__(self, *, n_bars: int) -> None:
        self._n = n_bars
        self.query_engine = None

    def load(self, asset: str, interval: str):
        import numpy as np

        base = 60000.0 if asset == "BTC" else 3000.0
        close = np.linspace(base, base * 1.05, self._n)
        return pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=self._n, freq="h", tz="UTC"),
                "open": close,
                "high": close * 1.001,
                "low": close * 0.999,
                "close": close,
                "volume": np.linspace(1000.0, 1500.0, self._n),
            }
        )

    # Supplementary loaders generate_samples calls; all empty.
    def load_macro(self, *a, **kw):
        return pd.DataFrame()

    def load_fear_greed(self):
        return pd.DataFrame()

    def load_stablecoin_supply(self):
        return pd.DataFrame()

    def load_tvl(self):
        return pd.DataFrame()

    def load_funding_rates(self, *a, **kw):
        return pd.DataFrame()

    def load_open_interest(self, *a, **kw):
        return pd.DataFrame()

    def load_iv(self, *a, **kw):
        return pd.DataFrame()

    def load_onchain(self, *a, **kw):
        return pd.DataFrame()


class _OrderingExtractor:
    """Cheap stand-in for CryptoFeatureExtractor.

    Only the three members ``generate_samples`` actually touches. The real
    214-feature extractor needs >720 warmup bars and ~20s for 140 bars, which
    would make this a minutes-long test while contributing nothing: the row
    ORDER — the thing under test — is produced by generate_samples' loop, not
    by the extractor.
    """

    def core_feature_names(self) -> list[str]:
        return ["feat_a"]

    def feature_names(self) -> list[str]:
        return ["feat_a"]

    def extract(self, prices, meta, as_of, **kw) -> dict:
        return {"feat_a": float(prices.iloc[-1]["close"]), "vol_30d": 0.65}

    def _contract_features(self, spot, meta, as_of, implied_vol, shared_vol) -> dict:
        return {"moneyness": float(spot) / max(float(meta.extra["strike"]), 1.0)}


def _real_two_asset_frame(n_bars: int = 140) -> pd.DataFrame:
    """Build a two-asset frame through the REAL generate_samples."""
    from sibyl.domains.crypto.training.sample_generation import generate_samples

    return generate_samples(
        store=_OrderingStore(n_bars=n_bars),
        extractor=_OrderingExtractor(),
        interval="1h",
        assets=["BTC", "ETH"],
        strike_pcts=[1.0],
        expiry_days=[1],
    )


class TestTrimOrdering:
    """#2154: `sample_df.iloc[-max_samples:]` is only "the newest rows" if the
    frame is time-ordered. `generate_samples` accumulates `all_rows` inside
    `for asset in assets:` and sorts only WITHIN an asset, so it returns
    [BTC in time order..., ETH in time order...]. The tail therefore kept the
    LAST ASSET; at the production MAX_SAMPLES=40000 that discarded BTC almost
    entirely, and `cohort_training._split_train_cal`'s "temporal" 80/20 split
    was splitting on asset. The driver now sorts by `as_of` first.
    """

    def test_generate_samples_really_is_asset_major(self):
        """Pin the precondition this regression depends on.

        If `generate_samples` is ever fixed at source, this fails and tells the
        next reader why the driver-side sort became redundant — rather than
        letting the guard below silently stop testing anything.
        """
        frame = _real_two_asset_frame()
        assert not frame.empty, "fixture produced no rows"
        assert set(frame["asset"]) == {"BTC", "ETH"}
        assert not frame["as_of"].is_monotonic_increasing, (
            "generate_samples now returns a time-ordered frame; the driver-side "
            "sort in train_crypto_v17_cohort.py may be redundant (#2154)"
        )
        # Asset-major: every BTC row precedes every ETH row.
        assets = frame["asset"].tolist()
        assert assets == sorted(assets, key=lambda a: 0 if a == "BTC" else 1)

    def _run_main_capturing(self, driver, monkeypatch, tmp_path, frame, argv_extra):
        monkeypatch.setattr(driver, "_build_samples", lambda **kw: (frame, ["feat_a"]))
        captured: dict = {}

        def fake_run_cohort(*, sample_df, **kw):
            captured["df"] = sample_df.copy()
            return []

        monkeypatch.setattr(driver, "run_cohort", fake_run_cohort)
        rc = driver.main(
            [
                *argv_extra,
                "--registry-path",
                str(tmp_path / "registry.json"),
                "--output-root",
                str(tmp_path),
            ]
        )
        assert rc == 0
        return captured["df"]

    def test_trim_keeps_both_assets(self, driver, tmp_path, monkeypatch):
        """THE regression: a trim smaller than the last asset's row count must
        still yield a cross-sectional panel, not one asset."""
        frame = _real_two_asset_frame()
        per_asset = int(frame["asset"].value_counts().min())
        # Cap strictly below one asset's contribution — the exact condition
        # under which the old tail slice degenerated to a single asset.
        max_samples = per_asset - 10
        assert max_samples > 0

        out = self._run_main_capturing(
            driver, monkeypatch, tmp_path, frame, ["--max-samples", str(max_samples)]
        )

        assert len(out) == max_samples
        assert set(out["asset"]) == {"BTC", "ETH"}, (
            f"trim kept only {set(out['asset'])} — the tail slice is running on an "
            "asset-major frame again (#2154)"
        )

    def test_trim_keeps_the_actually_newest_rows(self, driver, tmp_path, monkeypatch):
        """ "(kept newest)" must be true of `as_of`, not of position."""
        frame = _real_two_asset_frame()
        per_asset = int(frame["asset"].value_counts().min())
        max_samples = per_asset - 10

        out = self._run_main_capturing(
            driver, monkeypatch, tmp_path, frame, ["--max-samples", str(max_samples)]
        )

        newest = frame["as_of"].sort_values().iloc[-max_samples:].tolist()
        assert out["as_of"].tolist() == newest
        assert out["as_of"].max() == frame["as_of"].max()

    def test_frame_is_time_ordered_even_when_the_trim_does_not_fire(
        self, driver, tmp_path, monkeypatch
    ):
        """The second #2154 consequence: `_split_train_cal` documents a
        time-sorted precondition, so the ordering must be repaired whether or
        not `--max-samples` trims. Without this, a no-trim run still trains on
        one asset and calibrates on the other."""
        frame = _real_two_asset_frame()

        out = self._run_main_capturing(driver, monkeypatch, tmp_path, frame, [])

        assert len(out) == len(frame)
        assert out["as_of"].is_monotonic_increasing, (
            "frame handed to run_cohort is not time-ordered; the E12 80/20 "
            "'temporal' split will split on asset (#2154)"
        )

    def test_frame_without_as_of_is_refused(self, driver, tmp_path, monkeypatch):
        """Fail loud rather than trim an unorderable frame. A silent skip here
        would reinstate exactly the defect (a positional tail sold as
        chronological)."""
        frame = pd.DataFrame({"label": [0, 1], "feat_a": [0.1, 0.2]})
        monkeypatch.setattr(driver, "_build_samples", lambda **kw: (frame, ["feat_a"]))
        monkeypatch.setattr(driver, "run_cohort", lambda **kw: [])
        with pytest.raises(RuntimeError, match="no 'as_of' column"):
            driver.main(
                [
                    "--registry-path",
                    str(tmp_path / "registry.json"),
                    "--output-root",
                    str(tmp_path),
                ]
            )
