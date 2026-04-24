"""Trainer + serving adapter for the RAFT retrieval overlay.

Phase 3 of the RAFT integration plan (docs/plans/raft-integration.md).
Wraps ``RaftRetriever`` in a convenience shape the trainer loop can call
per (ticker, as_of) without knowing about FAISS internals.

Usage from trainer::

    adapter = RetrievalAdapter.load_or_none(cfg.retrieval_index_path)
    if adapter is not None:
        retrieval_feats = adapter.query(
            ticker=ticker, as_of=dt, feature_vector=v, exclude_self=True,
        )
        features.update(retrieval_feats)  # merge into extract() output

If the index doesn't exist, ``load_or_none`` returns None and the trainer
skips the overlay cleanly — failure mode is "no retrieval features", not
"crash during training".
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.domains.equities.retrieval import RaftRetriever

logger = logging.getLogger(__name__)


class RetrievalAdapter:
    """Thin wrapper: load an index once, query per row."""

    def __init__(self, retriever: RaftRetriever, k: int = 50) -> None:
        self._retriever = retriever
        self._k = k
        self._feature_name_index: dict[str, int] = {
            name: i for i, name in enumerate(retriever._index.feature_names)
        }

    @classmethod
    def load_or_none(
        cls, index_path: str | Path, k: int = 50
    ) -> RetrievalAdapter | None:
        """Try to load the index; return None if missing/corrupt.

        Non-raising so the trainer can opt in via config flag without
        hard-failing when the operator hasn't built the index yet.
        """
        p = Path(index_path)
        if not (p / "index.faiss").exists():
            logger.info("RAFT index not found at %s — retrieval disabled", p)
            return None
        try:
            retriever = RaftRetriever.load(p)
        except Exception as exc:  # noqa: BLE001 — degrade cleanly
            logger.warning("RAFT index load failed at %s: %s — retrieval disabled",
                           p, exc)
            return None
        return cls(retriever=retriever, k=k)

    def query(
        self,
        *,
        ticker: str,
        as_of: Any,
        feature_vector: dict[str, float] | np.ndarray,
        exclude_self: bool = True,
    ) -> dict[str, float]:
        """Return the 6 retrieval features for this row.

        Args:
            ticker: Equity ticker.
            as_of: ISO string or datetime. Converted to str for key match.
            feature_vector: Either a dict{name: value} or an aligned float
                array (must match the index's ``feature_names`` order).
            exclude_self: Drop the exact (ticker, as_of_iso) row from the
                neighbor set — set True during training to prevent a row
                from "retrieving" itself.
        """
        if isinstance(feature_vector, dict):
            vec = np.full(
                len(self._feature_name_index), np.nan, dtype=np.float32
            )
            for name, idx in self._feature_name_index.items():
                if name in feature_vector:
                    v = feature_vector[name]
                    if v is not None and np.isfinite(v):
                        vec[idx] = float(v)
        else:
            vec = np.asarray(feature_vector, dtype=np.float32)

        key = None
        if exclude_self:
            as_of_iso = str(as_of) if not hasattr(as_of, "isoformat") else as_of.isoformat()
            key = (ticker, as_of_iso)
        return self._retriever.retrieve(
            query_vector=vec, k=self._k, exclude_key=key
        ).to_dict(prefix="retrieval_")
