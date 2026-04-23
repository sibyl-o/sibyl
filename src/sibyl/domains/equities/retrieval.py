"""Retrieval-Augmented Forecasting (RAFT) for Equities v7.

At prediction time for (ticker, as_of), query a FAISS index over historical
(ticker, date) feature vectors and aggregate the K most similar cohorts'
realized 252-day forward returns. The resulting retrieval features —
neighbor mean return, neighbor-return std, hit rate, best/worst cohort —
feed into v7 as an auxiliary feature group.

Paper: Arik et al. "Retrieval Augmented Time Series Forecasting"
(arXiv 2505.04163, NeurIPS-TRL 2025). Reports ~+0.01-0.02 Rank IC on
multivariate panels at single-digit RMSE lift.

Design choices:
- Cosine similarity via L2-normalized vectors and IndexFlatIP — no ANN
  approximation needed at our cardinality (~460 tickers × 2520 trading
  days × 97 features = 1.16M vectors, ~500 MB at float32).
- Separate train-time and inference-time indices. The train-time index
  excludes the query row itself (leak prevention), so the retriever
  caller must pass `exclude_self=True` during feature-matrix build.
- Fwd-return lookup reads from the same EquityDataStore prices cache
  the trainer uses. Missing forward returns (tickers delisted during
  horizon) are skipped — the aggregation is robust to K_effective < K.

Usage:
    index = RaftIndex.build(feature_matrix, fwd_returns_series)
    index.save(Path("models/raft_v1"))
    retriever = RaftRetriever.load(Path("models/raft_v1"))
    feats = retriever.retrieve(query_vector=v, k=50, exclude_key=key)
    # feats is {retrieval_mean_fwd, retrieval_std_fwd, retrieval_hit_rate,
    #           retrieval_best, retrieval_worst, retrieval_n_neighbors}
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class RaftFeatures:
    """Output of a RaftRetriever.retrieve() call."""

    mean_fwd: float
    std_fwd: float
    hit_rate: float  # fraction of neighbors with positive forward return
    best: float
    worst: float
    n_neighbors: int

    def to_dict(self, prefix: str = "retrieval_") -> dict[str, float]:
        return {
            f"{prefix}mean_fwd": self.mean_fwd,
            f"{prefix}std_fwd": self.std_fwd,
            f"{prefix}hit_rate": self.hit_rate,
            f"{prefix}best": self.best,
            f"{prefix}worst": self.worst,
            f"{prefix}n_neighbors": float(self.n_neighbors),
        }


class RaftIndex:
    """FAISS IndexFlatIP over L2-normalized feature vectors.

    Construction-time heavy, read-only at inference. The index stores
    (ticker, date) → forward_return aligned arrays so the retriever can
    aggregate neighbors without a second lookup.
    """

    def __init__(
        self,
        keys: list[tuple[str, str]],
        fwd_returns: np.ndarray,
        feature_names: list[str],
        _index: Any = None,
    ) -> None:
        self.keys = keys
        self.fwd_returns = fwd_returns
        self.feature_names = feature_names
        self._index = _index

    @classmethod
    def build(
        cls,
        features: np.ndarray,
        keys: list[tuple[str, str]],
        fwd_returns: np.ndarray,
        feature_names: list[str],
    ) -> RaftIndex:
        """Build an index from an aligned (features, keys, fwd_returns) set.

        Args:
            features: (N, D) float32 array. Rows with NaN are filtered.
            keys: length-N list of (ticker, as_of_iso) tuples.
            fwd_returns: length-N array of realized 252d forward returns.
            feature_names: length-D list of feature names.
        """
        try:
            import faiss
        except ImportError as e:
            raise ImportError(
                "RAFT requires faiss-cpu. Install with: uv pip install 'faiss-cpu>=1.7'"
            ) from e

        if features.dtype != np.float32:
            features = features.astype(np.float32, copy=False)

        # Drop rows with NaN in features OR missing forward returns.
        valid = np.isfinite(features).all(axis=1) & np.isfinite(fwd_returns)
        features = features[valid]
        fwd_returns = fwd_returns[valid]
        keys = [k for k, v in zip(keys, valid, strict=True) if v]
        logger.info("RaftIndex.build: %d valid rows (of %d)", len(keys), len(valid))

        # L2-normalize for cosine similarity via IndexFlatIP.
        norms = np.linalg.norm(features, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        features = features / norms

        index = faiss.IndexFlatIP(features.shape[1])
        index.add(features)
        return cls(
            keys=list(keys),
            fwd_returns=fwd_returns.astype(np.float32, copy=False),
            feature_names=feature_names,
            _index=index,
        )

    def save(self, path: Path) -> None:
        """Persist to a directory containing index.faiss + metadata.json."""
        import faiss

        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        faiss.write_index(self._index, str(path / "index.faiss"))
        np.save(path / "fwd_returns.npy", self.fwd_returns)
        (path / "metadata.json").write_text(
            json.dumps(
                {
                    "keys": [[k[0], k[1]] for k in self.keys],
                    "feature_names": self.feature_names,
                    "n_vectors": int(self._index.ntotal),
                    "d": int(self._index.d),
                }
            )
        )

    @classmethod
    def load(cls, path: Path) -> RaftIndex:
        import faiss

        path = Path(path)
        meta = json.loads((path / "metadata.json").read_text())
        index = faiss.read_index(str(path / "index.faiss"))
        fwd_returns = np.load(path / "fwd_returns.npy")
        keys = [(k[0], k[1]) for k in meta["keys"]]
        return cls(
            keys=keys,
            fwd_returns=fwd_returns,
            feature_names=meta["feature_names"],
            _index=index,
        )


class RaftRetriever:
    """Inference-time wrapper: given a query vector, returns aggregate
    forward-return statistics over the K nearest historical cohorts."""

    def __init__(self, index: RaftIndex) -> None:
        self._index = index
        self._keys_set = {k: i for i, k in enumerate(index.keys)}

    @classmethod
    def load(cls, path: Path) -> RaftRetriever:
        return cls(RaftIndex.load(path))

    def retrieve(
        self,
        query_vector: np.ndarray,
        k: int = 50,
        exclude_key: tuple[str, str] | None = None,
    ) -> RaftFeatures:
        """Aggregate forward returns of the K nearest-neighbor cohorts.

        Args:
            query_vector: (D,) float32, pre-cleaned (no NaN).
            k: Number of neighbors to aggregate.
            exclude_key: Optional (ticker, as_of_iso) to exclude — used at
                TRAINING time to prevent the query's own row from
                contaminating its retrieval features.

        Returns:
            RaftFeatures with aggregate stats. n_neighbors may be <k if
            some candidates were excluded or had missing forward returns.
        """
        if query_vector.ndim != 1:
            raise ValueError(f"expected 1D vector, got shape {query_vector.shape}")
        if not np.isfinite(query_vector).all():
            # Return a sentinel row — caller fills NaN on the ranker side.
            return RaftFeatures(
                mean_fwd=float("nan"),
                std_fwd=float("nan"),
                hit_rate=float("nan"),
                best=float("nan"),
                worst=float("nan"),
                n_neighbors=0,
            )

        q = query_vector.astype(np.float32, copy=False).reshape(1, -1)
        n = np.linalg.norm(q)
        if n > 0:
            q = q / n

        # Fetch k + 1 to allow excluding the self-row cleanly.
        probe_k = k + (1 if exclude_key is not None else 0)
        # FAISS returns inner products (since normalized, == cosine) and
        # indices into self.keys / self.fwd_returns.
        _scores, idxs = self._index._index.search(q, probe_k)
        idxs = idxs[0].tolist()

        returns: list[float] = []
        for i in idxs:
            if i < 0:
                continue
            if exclude_key is not None and self._index.keys[i] == exclude_key:
                continue
            r = float(self._index.fwd_returns[i])
            if np.isfinite(r):
                returns.append(r)
            if len(returns) >= k:
                break

        if not returns:
            return RaftFeatures(
                mean_fwd=float("nan"),
                std_fwd=float("nan"),
                hit_rate=float("nan"),
                best=float("nan"),
                worst=float("nan"),
                n_neighbors=0,
            )

        arr = np.asarray(returns, dtype=np.float64)
        return RaftFeatures(
            mean_fwd=float(arr.mean()),
            std_fwd=float(arr.std()) if len(arr) > 1 else 0.0,
            hit_rate=float((arr > 0).sum()) / len(arr),
            best=float(arr.max()),
            worst=float(arr.min()),
            n_neighbors=len(arr),
        )
