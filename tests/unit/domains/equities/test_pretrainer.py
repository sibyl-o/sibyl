"""Tests for EquityMAEPretrainer (Stage 3g).

Covers the data-assembly layer (sequence reshape, NaN handling,
short-history skip) without requiring torch — tests for the actual
training loop are gated on torch availability and skipped otherwise.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.pretrainer import (
    EquityMAEPretrainer,
    EquityPretrainConfig,
)


def _has_torch() -> bool:
    try:
        import torch  # noqa: F401

        return True
    except ImportError:
        return False


def _make_equity_df(
    *,
    n_tickers: int = 3,
    n_days: int = 50,
    n_features: int = 4,
    nan_pct: float = 0.0,
) -> pd.DataFrame:
    """Build a (ticker, date) MultiIndex feature DataFrame for tests."""
    rng = np.random.default_rng(42)
    rows = []
    base_date = datetime(2026, 1, 1, tzinfo=UTC)
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    for tk_idx in range(n_tickers):
        ticker = f"T{tk_idx:02d}"
        for d in range(n_days):
            row: dict = {"ticker": ticker, "date": base_date + timedelta(days=d)}
            for fc in feature_cols:
                v = rng.standard_normal()
                if rng.random() < nan_pct:
                    v = np.nan
                row[fc] = v
            rows.append(row)
    df = pd.DataFrame(rows)
    df = df.set_index(["ticker", "date"])
    return df


# ---------------------------------------------------------------------------
# Sequence assembly (no torch required)
# ---------------------------------------------------------------------------


class TestSequenceAssembly:
    def test_basic_sliding_windows(self):
        df = _make_equity_df(n_tickers=2, n_days=40, n_features=3)
        cfg = EquityPretrainConfig(lookback=10, min_history_rows=11)
        pretrainer = EquityMAEPretrainer(config=cfg)
        seqs = pretrainer._build_sequences(df, ["feat_0", "feat_1", "feat_2"])
        # Per ticker: (40 - 10 + 1) = 31 windows. Two tickers → 62.
        assert seqs.shape == (62, 10, 3)
        assert seqs.dtype == np.float32

    def test_skips_tickers_with_short_history(self):
        # Build mixed: 2 tickers w/ 50 days, 1 ticker w/ only 5 days
        rng = np.random.default_rng(0)
        rows = []
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for ticker, n in [("AAA", 50), ("BBB", 50), ("CCC", 5)]:
            for d in range(n):
                rows.append(
                    {
                        "ticker": ticker,
                        "date": base + timedelta(days=d),
                        "f": rng.standard_normal(),
                    }
                )
        df = pd.DataFrame(rows).set_index(["ticker", "date"])

        cfg = EquityPretrainConfig(lookback=20, min_history_rows=21)
        seqs = EquityMAEPretrainer(config=cfg)._build_sequences(df, ["f"])
        # Only AAA + BBB contribute. (50-20+1)*2 = 62 windows.
        assert seqs.shape == (62, 20, 1)

    def test_nan_filled_to_zero(self):
        # All values NaN → assembly fills with 0.0
        df = _make_equity_df(n_tickers=1, n_days=30, n_features=2, nan_pct=1.0)
        cfg = EquityPretrainConfig(lookback=10, min_history_rows=11)
        seqs = EquityMAEPretrainer(config=cfg)._build_sequences(df, ["feat_0", "feat_1"])
        assert seqs.shape[0] > 0
        assert np.all(seqs == 0.0)

    def test_max_tickers_cap(self):
        df = _make_equity_df(n_tickers=10, n_days=40, n_features=2)
        cfg = EquityPretrainConfig(lookback=10, min_history_rows=11, max_tickers=3)
        seqs = EquityMAEPretrainer(config=cfg)._build_sequences(df, ["feat_0", "feat_1"])
        # 3 tickers × 31 windows = 93
        assert seqs.shape[0] == 93

    def test_missing_features_warned_but_proceed(self, caplog):
        df = _make_equity_df(n_tickers=1, n_days=30, n_features=2)
        cfg = EquityPretrainConfig(lookback=10, min_history_rows=11)
        # Request a feature not in df + some that are
        seqs = EquityMAEPretrainer(config=cfg)._build_sequences(
            df,
            ["feat_0", "ghost_feature", "feat_1"],
        )
        assert seqs.shape[2] == 2  # only feat_0 + feat_1 found

    def test_no_features_present_raises(self):
        df = _make_equity_df(n_tickers=1, n_days=30, n_features=2)
        cfg = EquityPretrainConfig(lookback=10, min_history_rows=11)
        with pytest.raises(ValueError, match="none of the requested feature_cols"):
            EquityMAEPretrainer(config=cfg)._build_sequences(df, ["nope1", "nope2"])

    def test_non_multiindex_raises(self):
        df = pd.DataFrame({"f": [1.0, 2.0, 3.0]})
        cfg = EquityPretrainConfig(lookback=2, min_history_rows=3)
        with pytest.raises(ValueError, match="MultiIndex"):
            EquityMAEPretrainer(config=cfg)._build_sequences(df, ["f"])

    def test_empty_df_returns_empty_sequences(self):
        df = pd.DataFrame(columns=["f"]).set_index(
            pd.MultiIndex.from_tuples([], names=["ticker", "date"])
        )
        cfg = EquityPretrainConfig(lookback=10, min_history_rows=11)
        seqs = EquityMAEPretrainer(config=cfg)._build_sequences(df, ["f"])
        assert seqs.shape == (0, 10, 1)


# ---------------------------------------------------------------------------
# Pretrain (requires torch)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _has_torch(), reason="torch not installed")
class TestPretrainTorch:
    def test_pretrain_writes_encoder_artifact(self, tmp_path: Path):
        df = _make_equity_df(n_tickers=4, n_days=60, n_features=4)
        cfg = EquityPretrainConfig(
            lookback=12,
            patch_size=4,  # divides lookback evenly
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
            n_epochs=1,
            batch_size=8,
            min_history_rows=13,
        )
        pretrainer = EquityMAEPretrainer(config=cfg)
        encoder_path = pretrainer.pretrain(
            df=df,
            feature_cols=["feat_0", "feat_1", "feat_2", "feat_3"],
            output_dir=tmp_path,
        )
        assert encoder_path.exists()
        assert encoder_path.name == "equities_pretrained_encoder.pt"
        # Companion metadata
        meta_path = tmp_path / "equities_pretrained_encoder.meta.json"
        assert meta_path.exists()
        import json

        meta = json.loads(meta_path.read_text())
        assert meta["n_features"] == 4
        assert meta["lookback"] == 12
        assert meta["n_samples"] > 0

    def test_pretrain_atomic_writes_no_orphan_tmp(self, tmp_path: Path):
        """CKPT-FU-2: both the .pt and the .meta.json land via atomic writes,
        leaving only the two final files -- no tmp siblings."""
        df = _make_equity_df(n_tickers=4, n_days=60, n_features=4)
        cfg = EquityPretrainConfig(
            lookback=12,
            patch_size=4,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
            n_epochs=1,
            batch_size=8,
            min_history_rows=13,
        )
        pretrainer = EquityMAEPretrainer(config=cfg)
        pretrainer.pretrain(
            df=df,
            feature_cols=["feat_0", "feat_1", "feat_2", "feat_3"],
            output_dir=tmp_path,
        )
        assert {p.name for p in tmp_path.iterdir()} == {
            "equities_pretrained_encoder.pt",
            "equities_pretrained_encoder.meta.json",
        }

    def test_pretrain_raises_on_empty_sequences(self, tmp_path: Path):
        # All tickers too short
        df = _make_equity_df(n_tickers=2, n_days=5, n_features=2)
        cfg = EquityPretrainConfig(
            lookback=10,
            patch_size=2,
            min_history_rows=11,
        )
        pretrainer = EquityMAEPretrainer(config=cfg)
        with pytest.raises(ValueError, match="no training sequences"):
            pretrainer.pretrain(
                df=df,
                feature_cols=["feat_0", "feat_1"],
                output_dir=tmp_path,
            )


@pytest.mark.skipif(_has_torch(), reason="testing import-error path")
class TestPretrainNoTorch:
    def test_pretrain_raises_importerror_without_torch(self, tmp_path: Path):
        df = _make_equity_df(n_tickers=2, n_days=40, n_features=2)
        pretrainer = EquityMAEPretrainer()
        with pytest.raises(ImportError, match="PyTorch"):
            pretrainer.pretrain(
                df=df,
                feature_cols=["feat_0", "feat_1"],
                output_dir=tmp_path,
            )
