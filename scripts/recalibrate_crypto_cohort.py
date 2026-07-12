"""Phase-1 offline PROOF: does isotonic recalibration flip the v17 cohort's
Brier-skill positive on held-out live outcomes?

The signal-viability diagnostic (`scripts/diagnose_crypto_cohort_signal.py`)
found the v17 cohort has real rank signal (3/5 members rank-IC-significant) but
negative Brier-skill — a CALIBRATION problem. This script proves the fix
offline, honestly:

  per member, sorted by settle time:
    fit an IsotonicCalibrator on the first ``split_frac`` (train),
    apply it to the held-out remainder,
    compare Brier-skill BEFORE vs AFTER on the held-out set (block-bootstrap CI).

Because isotonic is a monotone transform, rank-IC is (near-)preserved; because
the cohort's rank-IC is positive, the held-out Brier-skill is expected to rise
and clear zero. No production model or serve path is touched; fitted calibrators
are optionally written to ``models/<model_id>/isotonic_recal.json`` for the
Phase-2 serve-path wiring.

Usage:
  uv run python scripts/recalibrate_crypto_cohort.py \
      --outcomes data/validator_outcomes.jsonl --save-calibrators
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.diagnostics import signal_viability as sv
from sibyl.domains.crypto.stacker_gate import COHORT_MEMBERS
from sibyl.learning.isotonic_calibration import IsotonicCalibrator

# Reuse the diagnostic's log loader (bool/finite/range filtered, ADR-021 clean).
# `scripts/` is not an importable package, so load the sibling module by path —
# works both when this file is run directly and when imported in tests.
_diag_spec = importlib.util.spec_from_file_location(
    "_diag_recal", Path(__file__).with_name("diagnose_crypto_cohort_signal.py")
)
assert _diag_spec is not None and _diag_spec.loader is not None
_diag = importlib.util.module_from_spec(_diag_spec)
_diag_spec.loader.exec_module(_diag)
load_outcomes = _diag.load_outcomes


def _settle_key(row: dict[str, Any]) -> str:
    return str(row.get("settled_at") or "")


def _temporal_split(
    rows: list[dict[str, Any]], *, split_frac: float
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Time-ordered split — fit on the earlier fraction, evaluate on the later.

    A temporal (not random) split is the honest test: it measures whether a
    calibrator fit on the past generalises forward, exactly as a deployed
    recalibrator must.
    """
    ordered = sorted(rows, key=_settle_key)
    n_train = int(len(ordered) * split_frac)
    return ordered[:n_train], ordered[n_train:]


def _pairs(rows: list[dict[str, Any]]) -> tuple[list[float], list[int]]:
    p = [float(r["signal_predicted_prob"]) for r in rows if r.get("actual_outcome_yes") is not None]
    y = [int(r["actual_outcome_yes"]) for r in rows if r.get("actual_outcome_yes") is not None]
    return p, y


def recalibrate_member(
    rows: list[dict[str, Any]], *, split_frac: float, block: int, n_boot: int, seed: int
) -> dict[str, Any]:
    """Fit isotonic on the train split, re-measure Brier-skill on held-out."""
    train, held = _temporal_split(rows, split_frac=split_frac)
    ptr, ytr = _pairs(train)
    phe, yhe = _pairs(held)
    if len(ptr) < max(2, block) or len(phe) < max(2, block):
        return {"insufficient": True, "n_train": len(ptr), "n_eval": len(phe)}

    cal = IsotonicCalibrator()
    cal.fit(ptr, ytr)
    recal = cal.transform_many(phe)

    before = sv.brier_skill(phe, yhe)
    after = sv.brier_skill(recal, yhe)
    after_lo, after_hi = sv.block_bootstrap_ci(
        recal, yhe, block=block, n_boot=n_boot, seed=seed, stat=sv.brier_skill
    )
    return {
        "insufficient": False,
        "n_train": len(ptr),
        "n_eval": len(phe),
        "brier_skill_before": before,
        "brier_skill_after": after,
        "brier_skill_after_ci": [after_lo, after_hi],
        "rank_ic_before": sv.rank_ic(phe, yhe),
        "rank_ic_after": sv.rank_ic(recal, yhe),
        "flip_positive": after > 0 and (after_lo is not None and after_lo > 0),
        "calibrator": cal,
    }


def recalibrate_cohort(
    outcomes: list[dict[str, Any]],
    *,
    members: list[str],
    split_frac: float,
    block: int,
    n_boot: int,
    seed: int,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for m in members:
        rows = [r for r in outcomes if r["model_id"] == m]
        out[m] = recalibrate_member(
            rows, split_frac=split_frac, block=block, n_boot=n_boot, seed=seed
        )
    return out


def _render(result: dict[str, dict[str, Any]]) -> str:
    lines = [
        "# Crypto v17 recalibration proof (isotonic, held-out)",
        "",
        "| member | n_eval | Brier-skill before | Brier-skill after | after 95% CI"
        " | rank-IC before→after | flips +? |",
        "|---|---|---|---|---|---|---|",
    ]
    for m, r in result.items():
        if r.get("insufficient"):
            lines.append(f"| {m} | {r.get('n_eval', 0)} | — | — | — | — | insufficient |")
            continue
        ci = r["brier_skill_after_ci"]
        lines.append(
            f"| {m} | {r['n_eval']} | {r['brier_skill_before']:+.4f} | "
            f"{r['brier_skill_after']:+.4f} | [{ci[0]:.4f}, {ci[1]:.4f}] | "
            f"{r['rank_ic_before']:+.3f}→{r['rank_ic_after']:+.3f} | {r['flip_positive']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outcomes", default="data/validator_outcomes.jsonl")
    ap.add_argument("--out", default="data/research/crypto_v17_recalibration_proof")
    ap.add_argument("--split-frac", type=float, default=0.7)
    ap.add_argument("--block", type=int, default=50)
    ap.add_argument("--n-boot", type=int, default=200)
    ap.add_argument("--seed", type=int, default=17)
    ap.add_argument("--save-calibrators", action="store_true")
    ap.add_argument("--models-root", default="models")
    args = ap.parse_args()

    rows = load_outcomes(args.outcomes)
    result = recalibrate_cohort(
        rows,
        members=list(COHORT_MEMBERS),
        split_frac=args.split_frac,
        block=args.block,
        n_boot=args.n_boot,
        seed=args.seed,
    )

    if args.save_calibrators:
        for m, r in result.items():
            cal = r.get("calibrator")
            if cal is not None:
                d = Path(args.models_root) / m
                d.mkdir(parents=True, exist_ok=True)
                cal.save(d / "isotonic_recal.json")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # strip the un-serialisable calibrator object from the JSON dump
    dump = {m: {k: v for k, v in r.items() if k != "calibrator"} for m, r in result.items()}
    out.with_suffix(".json").write_text(json.dumps(dump, indent=2, default=str))
    out.with_suffix(".md").write_text(_render(result))
    n_flip = sum(1 for r in result.values() if r.get("flip_positive"))
    print(
        f"members flipping Brier-skill positive: {n_flip}/{len(result)} -> {out.with_suffix('.md')}"
    )


if __name__ == "__main__":
    main()
