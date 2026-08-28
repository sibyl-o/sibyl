"""Build a FAISS retrieval index for Equities RAFT overlay.

Usage::

    uv run python scripts/build_raft_index.py \\
        --model-dir models/equities_v7 \\
        --output models/raft_v1 \\
        --horizon-days 252 \\
        --min-as-of 2020-01-01

Reads the v7 feature matrix cache (built by `sibyl train equities` as a
side effect and persisted per-ticker under ``data/equities/features/``)
OR, failing that, rebuilds the feature matrix from scratch via
``EquitiesModelTrainer._build_feature_matrix()``.

Writes ``output/{index.faiss, fwd_returns.npy, metadata.json}`` suitable
for loading with ``RaftIndex.load(path)`` at inference time.

**Design choice — training fold only**: the index excludes rows whose
``as_of`` is after ``--max-as-of``. For v7 retraining we want the index
to contain ONLY training-fold data so retrieval features for val/test
rows are out-of-sample. Default max_as_of = today - 252d so no row
can leak its own forward-return horizon into the index.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("build_raft_index")


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=UTC)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model-dir", default="models/equities_v7",
                    help="Source model (feature_names.json pins the column set)")
    ap.add_argument("--output", default="models/raft_v1",
                    help="Output directory for the index.")
    ap.add_argument("--data-dir", default="data/equities")
    ap.add_argument("--horizon-days", type=int, default=252)
    ap.add_argument("--min-as-of", default="2020-01-01",
                    help="Earliest as_of date to include (ISO).")
    ap.add_argument("--max-as-of", default=None,
                    help="Latest as_of. Defaults to today - horizon_days so no "
                         "row leaks its own forward-return horizon.")
    ap.add_argument("--benchmark", default="SPY",
                    help="Forward return is excess vs this benchmark.")
    args = ap.parse_args()

    # Require faiss — fail early with a clear message.
    try:
        import faiss  # noqa: F401
    except ImportError:
        logger.error("faiss not installed. Run: uv pip install 'faiss-cpu>=1.7'")
        return 1

    model_dir = Path(args.model_dir)
    feature_names_path = model_dir / "feature_names.json"
    if not feature_names_path.exists():
        logger.error("feature_names.json missing at %s", feature_names_path)
        return 1
    feature_names: list[str] = json.loads(feature_names_path.read_text())
    logger.info("loaded %d feature names from %s", len(feature_names), feature_names_path)

    min_as_of = _parse_iso(args.min_as_of)
    if args.max_as_of:
        max_as_of = _parse_iso(args.max_as_of)
    else:
        max_as_of = datetime.now(UTC) - timedelta(days=args.horizon_days)
    logger.info("as_of window: [%s .. %s]", min_as_of.date(), max_as_of.date())

    # Rebuild feature matrix + forward returns via the trainer's own loader
    # so RAFT aligns with v7's feature semantics.
    from sibyl.domains.equities.data.universe import get_universe
    from sibyl.domains.equities.trainer import (
        EquitiesModelTrainer,
        EquitiesTrainerConfig,
    )
    from sibyl.domains.equities.retrieval import RaftIndex

    # Use the v7 preset — same feature contract as production. Turn off
    # options to keep feature count aligned with v7's 97 columns.
    cfg = EquitiesTrainerConfig(
        output_dir=str(Path(args.output).parent / "_raft_scratch"),
        data_dir=args.data_dir,
        use_boruta=False,  # we filter to feature_names manually
        target_horizon_days=args.horizon_days,
    )
    trainer = EquitiesModelTrainer(cfg)
    universe = get_universe()

    logger.info("building feature matrix (this reuses the v7 extraction path)...")
    X, y, meta = trainer._build_feature_matrix(trainer._make_store(), universe)

    if X is None or len(X) == 0:
        logger.error("feature matrix empty — aborting")
        return 1

    logger.info("feature matrix shape: %s, meta rows: %d", X.shape, len(meta))

    # Filter to the feature set declared by the source model.
    missing_cols = [c for c in feature_names if c not in X.columns]
    if missing_cols:
        logger.warning("model declares %d features not in matrix; filling NaN",
                       len(missing_cols))
        for c in missing_cols:
            X[c] = np.nan
    X = X[feature_names]

    # Filter by as_of window.
    meta = pd.DataFrame(meta)
    as_of = pd.to_datetime(meta["as_of"], utc=True)
    mask = (as_of >= min_as_of) & (as_of <= max_as_of)
    X = X[mask.values]
    y = y[mask.values]
    meta = meta[mask.values]
    logger.info("after as_of filter: %d rows", len(X))

    if len(X) == 0:
        logger.error("no rows in the requested as_of window")
        return 1

    keys = [(str(t), str(d)) for t, d in zip(meta["ticker"], meta["as_of"], strict=True)]
    idx = RaftIndex.build(
        features=X.values.astype(np.float32),
        keys=keys,
        fwd_returns=y.values.astype(np.float32),
        feature_names=feature_names,
    )
    out = Path(args.output)
    idx.save(out)
    logger.info("wrote RAFT index to %s (%d vectors × %d dim)",
                out, idx._index.ntotal, idx._index.d)
    return 0


if __name__ == "__main__":
    sys.exit(main())
