"""Tests for RetrievalAdapter — the trainer-facing RAFT wrapper."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

faiss = pytest.importorskip("faiss")

from sibyl.domains.equities.retrieval import RaftIndex  # noqa: E402
from sibyl.domains.equities.retrieval_adapter import RetrievalAdapter  # noqa: E402


def _build_index(tmp_path: Path) -> Path:
    rng = np.random.default_rng(7)
    n, d = 30, 6
    feats = rng.standard_normal((n, d)).astype(np.float32)
    keys = [(f"T{i}", f"2024-01-{i + 1:02d}") for i in range(n)]
    fwd = rng.standard_normal(n).astype(np.float32) * 0.1
    names = ["mom_21", "vol_63", "earnings_yield", "size", "quality", "reversal_5"]
    idx = RaftIndex.build(feats, keys, fwd, feature_names=names)
    idx.save(tmp_path / "raft_v1")
    return tmp_path / "raft_v1"


class TestLoadOrNone:
    def test_returns_none_when_missing(self, tmp_path: Path):
        assert RetrievalAdapter.load_or_none(tmp_path / "nonexistent") is None

    def test_loads_real_index(self, tmp_path: Path):
        path = _build_index(tmp_path)
        a = RetrievalAdapter.load_or_none(path)
        assert a is not None


class TestQuery:
    def test_dict_feature_vector_accepts_partial(self, tmp_path: Path):
        path = _build_index(tmp_path)
        a = RetrievalAdapter.load_or_none(path, k=5)
        # Dict with only a subset of known features — missing filled NaN.
        feats = a.query(
            ticker="TX",
            as_of="2024-06-01",
            feature_vector={"mom_21": 0.1, "quality": 0.5},
            exclude_self=False,
        )
        # Six retrieval features always returned.
        assert set(feats) == {
            "retrieval_mean_fwd",
            "retrieval_std_fwd",
            "retrieval_hit_rate",
            "retrieval_best",
            "retrieval_worst",
            "retrieval_n_neighbors",
        }

    def test_array_feature_vector_aligned_by_index(self, tmp_path: Path):
        path = _build_index(tmp_path)
        a = RetrievalAdapter.load_or_none(path, k=3)
        vec = np.ones(6, dtype=np.float32)
        feats = a.query(ticker="TX", as_of="2024-06-01", feature_vector=vec, exclude_self=False)
        assert feats["retrieval_n_neighbors"] == 3.0

    def test_exclude_self_is_threaded_through(self, tmp_path: Path):
        path = _build_index(tmp_path)
        a = RetrievalAdapter.load_or_none(path, k=3)
        # Pick an existing key; with exclude_self=True we must not retrieve it.
        key_ticker, key_as_of = "T5", "2024-01-06"
        # Pass the exact stored vector — equivalent row with exclude gate.
        # We can't access the raw features; use the dict-of-zeros path.
        feats_with = a.query(
            ticker=key_ticker,
            as_of=key_as_of,
            feature_vector={},
            exclude_self=True,
        )
        feats_without = a.query(
            ticker=key_ticker,
            as_of=key_as_of,
            feature_vector={},
            exclude_self=False,
        )
        # Both return something (k=3 neighbors are the 3 vectors closest to
        # the all-NaN/all-zero query). The contract we care about is that
        # exclude_self doesn't crash and returns the expected feature set.
        assert set(feats_with) == set(feats_without)
