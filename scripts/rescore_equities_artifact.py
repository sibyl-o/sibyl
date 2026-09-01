#!/usr/bin/env python3
"""Re-score an EXISTING equities LambdaRank artifact on the shared-calendar basis.

This is the checked-in form of the procedure that produced v7's ADR-028 rebaseline
(rank IC 0.0474 / IR 1.331 on 2026-08-04). Until now that procedure lived only in a
`/tmp/rescore_v7.py` on gmk — wiped on the 2026-08-14 reboot — and in a Mac-side
transcript, so no future artifact could be re-scored by a procedure anyone could read.
The 2026-05-31 shadow could not be re-scored for a different reason (its artifact is
gone), which is the VS-10 finding this script's existence answers: the NEXT time a
registered number needs re-basing, the tool exists.

WHAT IT DOES
    1. Builds the feature matrix with the CURRENT trainer (shared calendar, union of
       ticker dates, every 5th trading day — `EquitiesModelTrainer._build_feature_matrix`),
       optionally clipped at --data-end-date so the window is reproducible.
    2. Takes the trailing `--test-months` × 30 calendar days as the test window — the
       trainer's own `_walk_forward_split` rule — so the number is on the trainer's
       basis, not a bespoke one.
    3. Reindexes the matrix to the ARTIFACT's `feature_names.json` (a name the current
       extractor no longer emits becomes NaN and is COUNTED as missing), loads
       `model.json` as a LightGBM Booster, predicts, and runs `compute_rank_ic`.
    4. Writes a JSON with the aggregate metrics, the per-period IC series and the basis
       stamp, so the result carries its own provenance.

WHAT IT IS NOT
    Not a promotion input. A re-scored artifact's number is for REPORTING (what the
    deployed weights achieve on the honest basis); the promotion bar is the recipe
    retrained on that basis (ADR-028: 0.0563 / IR 1.88), never an artifact's own score.

Usage:
    python scripts/rescore_equities_artifact.py --model-dir models/equities_v7 \\
        --data-end-date 2026-08-28 --out reports/rescore_equities_v7.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger("rescore_equities_artifact")


def select_test_window(dates: Any, test_months: int) -> np.ndarray:
    """Boolean mask for the trailing ``test_months × 30`` calendar days.

    Mirrors ``EquitiesModelTrainer._walk_forward_split``:
    ``test_start = max_date - Timedelta(days=test_months * 30)`` and ``date >= test_start``.
    Works for tz-naive and tz-aware date labels alike (the trainer's index is UTC).
    """
    idx = pd.DatetimeIndex(pd.to_datetime(list(dates)))
    if len(idx) == 0:
        return np.zeros(0, dtype=bool)
    cutoff = idx.max() - pd.Timedelta(days=int(test_months) * 30)
    return np.asarray(idx >= cutoff, dtype=bool)


def align_features(X: pd.DataFrame, names: list[str]) -> tuple[pd.DataFrame, list[str]]:
    """Reindex ``X`` to the artifact's feature order; report the names it lacks.

    ±inf → NaN so LightGBM treats them as missing rather than as extreme values.
    A missing name is COUNTED, never silently zero-filled: the caller must publish
    ``missing_from_current_matrix`` next to the score.
    """
    missing = [n for n in names if n not in X.columns]
    aligned = X.reindex(columns=list(names)).replace([np.inf, -np.inf], np.nan)
    return aligned, missing


def rescore(
    model_dir: str | Path,
    *,
    data_dir: str = "data/equities",
    data_end_date: str | None = None,
    test_months: int = 12,
    horizon_days: int = 252,
) -> dict[str, Any]:
    """Heavy path: build the matrix, score the artifact, return the report dict."""
    import lightgbm as lgb

    from sibyl.domains.equities.cross_sectional import compute_rank_ic
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.trainer import (
        SAMPLING_BASIS,
        EquitiesModelTrainer,
        EquitiesTrainerConfig,
    )

    root = Path(model_dir)
    names: list[str] = json.loads((root / "feature_names.json").read_text())
    cfg = EquitiesTrainerConfig(
        data_dir=str(data_dir),
        data_end_date=data_end_date,
        target_horizon_days=int(horizon_days),
        model_type="lambdarank",
        test_months=int(test_months),
    )
    trainer = EquitiesModelTrainer(cfg)
    feature_df, target = trainer._build_feature_matrix(
        EquityDataStore(cfg.data_dir), EquityUniverse()
    )
    if data_end_date:
        dates_all = feature_df.index.get_level_values("date")
        cutoff = pd.Timestamp(data_end_date)
        if getattr(dates_all, "tz", None) is not None and cutoff.tzinfo is None:
            cutoff = cutoff.tz_localize(dates_all.tz)
        keep = dates_all <= cutoff
        feature_df, target = feature_df[keep], target[keep]

    dates = feature_df.index.get_level_values("date")
    mask = select_test_window(dates, test_months)
    X_test, y_test = feature_df[mask], target[mask]
    X_aligned, missing = align_features(X_test, names)

    booster = lgb.Booster(model_file=str(root / "model.json"))
    pred = booster.predict(X_aligned.values)
    res = compute_rank_ic(pred, y_test.values, X_test.index.get_level_values("date").values)
    names_per_period = round(len(y_test) / res.n_periods, 1) if res.n_periods else None
    return {
        "model_dir": str(root),
        "basis": SAMPLING_BASIS,
        "data_dir": str(data_dir),
        "data_end_date": data_end_date,
        "test_months": int(test_months),
        "horizon_days": int(horizon_days),
        "n_features_artifact": len(names),
        "missing_from_current_matrix": missing,
        "metrics": {
            "rank_ic": res.rank_ic,
            "rank_ic_std": res.rank_ic_std,
            "rank_ic_ir": res.rank_ic_ir,
            "n_periods": res.n_periods,
            "n_test": int(len(y_test)),
            "names_per_period": names_per_period,
            "hit_rate": res.hit_rate,
            "long_short_return": res.long_short_return,
            "monotonicity": res.monotonicity,
        },
        "per_period": {
            "period_keys": list(res.period_keys),
            "ics": list(res.ics),
            "n_per_period": list(res.n_per_period),
        },
        "scored_at": datetime.now(UTC).isoformat(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--data-dir", default="data/equities")
    parser.add_argument(
        "--data-end-date", default=None, help="ISO date; clip the panel for reproducibility"
    )
    parser.add_argument("--test-months", type=int, default=12)
    parser.add_argument("--horizon-days", type=int, default=252)
    parser.add_argument("--out", default=None, help="JSON report path (default: stdout only)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    report = rescore(
        args.model_dir,
        data_dir=args.data_dir,
        data_end_date=args.data_end_date,
        test_months=args.test_months,
        horizon_days=args.horizon_days,
    )
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    m = report["metrics"]
    print(
        f"{args.model_dir}: rank_ic {m['rank_ic']:+.4f} IR {m['rank_ic_ir']:+.4f} "
        f"n_periods {m['n_periods']} names/period {m['names_per_period']} "
        f"missing_features {len(report['missing_from_current_matrix'])} basis {report['basis']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
