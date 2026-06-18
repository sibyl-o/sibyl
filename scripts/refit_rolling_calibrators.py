#!/usr/bin/env python3
"""Rebuild per-model rolling recalibrators for the crypto v17 cohort.

Reads the recent settled-outcomes window from ``validator_outcomes.jsonl`` and
writes a fresh ``rolling_calibrator.json`` sidecar per cohort model (see
``sibyl.domains.crypto.rolling_calibration``). Diagnosed 2026-06-18: the static
train-time ``BetaCalibrator`` doesn't track the live base rate, so a weak ranking
signal reads as negative Brier-skill — a rolling recalibrator fixes that.

Shadow-safe: the predictor only APPLIES a sidecar when
``SIBYL_CRYPTO_ROLLING_RECAL=1``; otherwise it records the shadow value for
forward validation. So running this is harmless on its own. Intended weekly cadence
(a systemd timer is a deploy follow-up, not part of this change).

    uv run python scripts/refit_rolling_calibrators.py --window-days 30
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.rolling_calibration import ROLLING_SIDECAR, build_rolling_calibrator
from sibyl.domains.crypto.single_expert_predictor import SINGLE_EXPERT_SPEC
from sibyl.domains.crypto.stacker_gate import COHORT_MEMBERS

logger = logging.getLogger("refit_rolling_calibrators")


def model_dir_for(models_root: Path, model_id: str) -> Path:
    """Resolve a cohort member's model dir (``models_root/<id>/<arch-subdir>``).

    Falls back to ``models_root/<id>`` when the id doesn't match the
    ``crypto_<arch>_<ver>`` convention or the arch isn't a known cohort spec.
    """
    parts = model_id.split("_")
    if len(parts) >= 3 and parts[0] == "crypto":
        arch = "_".join(parts[1:-1])
        spec = SINGLE_EXPERT_SPEC.get(arch)
        if spec is not None:
            return models_root / model_id / spec.subdir
    return models_root / model_id


def refit_one(
    model_id: str,
    *,
    outcomes_path: str | Path,
    window_days: int,
    models_root: str | Path,
) -> dict[str, Any]:
    """Rebuild one model's rolling recalibrator; return a JSON-able status record."""
    md = model_dir_for(Path(models_root), model_id)
    tracker = build_rolling_calibrator(
        model_id, outcomes_path=outcomes_path, window_days=window_days, model_dir=md
    )
    if tracker is None:
        return {"model_id": model_id, "status": "skipped", "reason": "insufficient_or_unreadable"}
    return {
        "model_id": model_id,
        "status": "written",
        "n_updates": tracker.n_updates,
        "ece": round(tracker.ece(), 4),
        "sidecar": str(md / ROLLING_SIDECAR),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rebuild crypto cohort rolling recalibrators.")
    ap.add_argument("--models", default=",".join(COHORT_MEMBERS), help="comma-separated model_ids")
    ap.add_argument("--window-days", type=int, default=30)
    ap.add_argument("--outcomes-path", default="data/validator_outcomes.jsonl")
    ap.add_argument("--models-root", default="models")
    args = ap.parse_args(argv)

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    for model_id in models:
        rec = refit_one(
            model_id,
            outcomes_path=args.outcomes_path,
            window_days=args.window_days,
            models_root=args.models_root,
        )
        print(json.dumps(rec))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
