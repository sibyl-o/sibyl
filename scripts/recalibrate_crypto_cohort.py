"""Phase-1 offline PROOF: does isotonic recalibration flip the v17 cohort's
Brier-skill positive on held-out live outcomes?

The signal-viability diagnostic (`scripts/diagnose_crypto_cohort_signal.py`)
found the v17 cohort has real rank signal (3/5 members rank-IC-significant) but
negative Brier-skill — a CALIBRATION problem. This script proves the fix
offline, honestly:

  per member, POINT-IN-TIME by ``decided_at`` (see _decision_time_split — a
  ``settled_at`` split is confounded because contracts settle 1d/7d/30d after
  the decision):
    fit an IsotonicCalibrator on the earlier decisions (outcomes known by the
      cutoff), apply it to the later-decided held-out,
    report the ABSOLUTE Brier-skill CI (does the recalibrated model beat
      climatology?) AND the PAIRED lift CI (does recalibration help at all?),
    plus the held-out rank-IC (the monotone-invariant ranking signal).

No production model or serve path is touched; fitted calibrators are optionally
written to ``models/<model_id>/isotonic_recal.json`` for the Phase-2 serve-path
wiring.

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


def _key(row: dict[str, Any], field: str) -> str:
    return str(row.get(field) or "")


def horizon_days(row: dict[str, Any]) -> int | None:
    """Contract tenor in whole days = settled_at − decided_at.

    This is the days-to-expiry at decision time — the real horizon the model
    faced. Returns None when either timestamp is missing/unparseable.
    """
    from datetime import datetime

    d, s = row.get("decided_at"), row.get("settled_at")
    if not d or not s:
        return None
    try:
        return int((datetime.fromisoformat(str(s)) - datetime.fromisoformat(str(d))).days)
    except (ValueError, TypeError):
        return None


def horizon_bucket(row: dict[str, Any]) -> str:
    """Coarse tenor bucket. The v17 label grid mixes 1d/7d/30d expiries scanned
    at varying lead times, so realized tenors cluster ~0-1 / 3-8 / 14-15 days —
    bucket into short / medium / long to test whether signal is horizon-specific.
    """
    d = horizon_days(row)
    if d is None:
        return "unknown"
    if d <= 2:
        return "short(≤2d)"
    if d <= 8:
        return "medium(3-8d)"
    return "long(≥9d)"


def _decision_time_split(
    rows: list[dict[str, Any]], *, split_frac: float
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """POINT-IN-TIME split on DECISION time, not settlement time.

    Crypto contracts settle 1d/7d/30d AFTER the decision, so ``settled_at``
    ordering != decision ordering — a settled_at split interleaves decision
    regimes across horizons and makes the held-out set a horizon-skewed,
    regime-concentrated subset (panel finding, 2026-07-12). This split instead
    orders by ``decided_at`` and, crucially, respects OUTCOME LATENCY:

      cutoff        = the decided_at at the split_frac-th decision.
      train         = decisions BEFORE the cutoff whose outcome is already known
                      by the cutoff (settled_at <= cutoff). The "gap" — decided
                      before but settled after the cutoff — is DROPPED, because a
                      deployed recalibrator at ``cutoff`` cannot use an outcome it
                      does not yet have.
      held-out      = decisions made AT/AFTER the cutoff (a clean forward window).
    """
    ordered = sorted(rows, key=lambda r: _key(r, "decided_at"))
    cutoff_i = int(len(ordered) * split_frac)
    if cutoff_i <= 0 or cutoff_i >= len(ordered):
        return [], []
    cutoff = _key(ordered[cutoff_i], "decided_at")
    train = [
        r for r in ordered if _key(r, "decided_at") < cutoff and _key(r, "settled_at") <= cutoff
    ]
    held = [r for r in ordered if _key(r, "decided_at") >= cutoff]
    return train, held


def _pairs(rows: list[dict[str, Any]]) -> tuple[list[float], list[int]]:
    p = [float(r["signal_predicted_prob"]) for r in rows if r.get("actual_outcome_yes") is not None]
    y = [int(r["actual_outcome_yes"]) for r in rows if r.get("actual_outcome_yes") is not None]
    return p, y


def _paired_diff_ci(
    recal: list[float],
    raw: list[float],
    y: list[int],
    *,
    block: int,
    n_boot: int,
    seed: int,
) -> tuple[float, float]:
    """95% CI of the PAIRED Brier-skill lift (after − before) on the SAME held-out
    set, resampling contiguous blocks. Answers "does recalibration help?" —
    distinct from "is the recalibrated model better than climatology" (the
    absolute CI). Isotonic can help (positive lift) even when the model stays
    sub-climatology (negative absolute skill)."""
    import numpy as np

    rc = np.asarray(recal, dtype=np.float64)
    rw = np.asarray(raw, dtype=np.float64)
    yy = np.asarray(y, dtype=np.int64)
    n = rc.size
    if n == 0 or block <= 0 or block > n:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    max_start = n - block
    vals: list[float] = []
    for _ in range(n_boot):
        starts = rng.integers(0, max_start + 1, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + block) for s in starts])[:n]
        d = sv.brier_skill(rc[idx].tolist(), yy[idx].tolist()) - sv.brier_skill(
            rw[idx].tolist(), yy[idx].tolist()
        )
        if not np.isnan(d):
            vals.append(d)
    if len(vals) < max(1, n_boot // 2):
        return (float("nan"), float("nan"))
    lo, hi = np.percentile(vals, [2.5, 97.5])
    return (float(lo), float(hi))


def recalibrate_member(
    rows: list[dict[str, Any]], *, split_frac: float, block: int, n_boot: int, seed: int
) -> dict[str, Any]:
    """Fit isotonic on the decision-time train split, re-measure on held-out."""
    train, held = _decision_time_split(rows, split_frac=split_frac)
    ptr, ytr = _pairs(train)
    phe, yhe = _pairs(held)
    if len(ptr) < max(2, block) or len(phe) < max(2, block):
        return {"insufficient": True, "n_train": len(ptr), "n_eval": len(phe)}
    if len(set(ptr)) < 10:
        # Degenerate predictor (e.g. mamba: 86% of probs are exactly 0.000).
        # Isotonic has almost no distinct x-values to fit, so it overfits the
        # train and blows up on held-out (mamba-medium Brier-skill −0.58). Flag
        # rather than produce a garbage calibrator.
        return {
            "degenerate": True,
            "n_train": len(ptr),
            "n_eval": len(phe),
            "n_unique_train_probs": len(set(ptr)),
        }

    cal = IsotonicCalibrator()
    cal.fit(ptr, ytr)
    recal = cal.transform_many(phe)

    before = sv.brier_skill(phe, yhe)
    after = sv.brier_skill(recal, yhe)
    after_lo, after_hi = sv.block_bootstrap_ci(
        recal, yhe, block=block, n_boot=n_boot, seed=seed, stat=sv.brier_skill
    )
    diff_lo, diff_hi = _paired_diff_ci(recal, phe, yhe, block=block, n_boot=n_boot, seed=seed)
    return {
        "insufficient": False,
        "n_train": len(ptr),
        "n_eval": len(phe),
        "brier_skill_before": before,
        "brier_skill_after": after,
        "brier_skill_after_ci": [after_lo, after_hi],
        "brier_skill_lift_ci": [diff_lo, diff_hi],
        # rank-IC is a monotone-invariant ranking measure; report it on the RAW
        # held-out probs (the recalibrated value only differs by clip-induced ties
        # and is not a meaningful recalibration effect).
        "rank_ic": sv.rank_ic(phe, yhe),
        # does recalibration help (paired lift CI clears 0)?
        "recal_helps": diff_lo is not None and not (diff_lo != diff_lo) and diff_lo > 0,
        # is the recalibrated model absolutely skilled (clears climatology)?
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


def recalibrate_by_horizon(
    outcomes: list[dict[str, Any]],
    *,
    members: list[str],
    split_frac: float,
    block: int,
    n_boot: int,
    seed: int,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per (member, horizon-bucket) recalibration re-measure.

    Tests whether the v17 signal is HORIZON-SPECIFIC: if a short-tenor slice has
    materially stronger rank-IC that clears the Brier bar after its own isotonic
    calibrator, a per-horizon model/calibrator is worth building; if every bucket
    is uniformly weak, per-horizon separation doesn't rescue it.
    """
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for m in members:
        rows = [r for r in outcomes if r["model_id"] == m]
        by_bucket: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_bucket.setdefault(horizon_bucket(r), []).append(r)
        out[m] = {
            b: recalibrate_member(br, split_frac=split_frac, block=block, n_boot=n_boot, seed=seed)
            for b, br in sorted(by_bucket.items())
        }
    return out


def _render_horizon(result: dict[str, dict[str, dict[str, Any]]]) -> str:
    lines = [
        "# Crypto v17 per-horizon recalibration (isotonic, decision-time held-out)",
        "",
        "Does the signal concentrate in a tenor bucket that clears the Brier bar?",
        "",
        "| member | horizon | n_eval | rank-IC (held) | Brier-skill after | after 95% CI"
        " | recal helps | abs skill+ |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for m, buckets in result.items():
        for b, r in buckets.items():
            if r.get("insufficient") or r.get("degenerate"):
                why = "degenerate" if r.get("degenerate") else "insufficient"
                lines.append(f"| {m} | {b} | {r.get('n_eval', 0)} | — | — | — | — | {why} |")
                continue
            ci = r["brier_skill_after_ci"]
            lines.append(
                f"| {m} | {b} | {r['n_eval']} | {r['rank_ic']:+.3f} | "
                f"{r['brier_skill_after']:+.4f} | [{ci[0]:.4f}, {ci[1]:.4f}] | "
                f"{r['recal_helps']} | {r['flip_positive']} |"
            )
    return "\n".join(lines) + "\n"


def _render(result: dict[str, dict[str, Any]]) -> str:
    lines = [
        "# Crypto v17 recalibration proof (isotonic, decision-time held-out)",
        "",
        "Split on `decided_at` with outcome-latency (train = outcome known by the"
        " cutoff). `recal helps` = paired Brier-skill lift CI clears 0;"
        " `abs skill+` = recalibrated model beats climatology (CI clears 0).",
        "",
        "| member | n_eval | Brier-skill before | after | after 95% CI"
        " | lift 95% CI | recal helps | abs skill+ | rank-IC (held) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m, r in result.items():
        if r.get("insufficient") or r.get("degenerate"):
            why = "degenerate" if r.get("degenerate") else "insufficient"
            lines.append(f"| {m} | {r.get('n_eval', 0)} | — | — | — | — | — | — | {why} |")
            continue
        ci = r["brier_skill_after_ci"]
        lc = r["brier_skill_lift_ci"]
        lines.append(
            f"| {m} | {r['n_eval']} | {r['brier_skill_before']:+.4f} | "
            f"{r['brier_skill_after']:+.4f} | [{ci[0]:.4f}, {ci[1]:.4f}] | "
            f"[{lc[0]:.4f}, {lc[1]:.4f}] | {r['recal_helps']} | {r['flip_positive']} | "
            f"{r['rank_ic']:+.3f} |"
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
    ap.add_argument(
        "--per-horizon",
        action="store_true",
        help="break the re-measure down by contract tenor bucket (short/medium/long)",
    )
    args = ap.parse_args()

    rows = load_outcomes(args.outcomes)

    if args.per_horizon:
        hz = recalibrate_by_horizon(
            rows,
            members=list(COHORT_MEMBERS),
            split_frac=args.split_frac,
            block=args.block,
            n_boot=args.n_boot,
            seed=args.seed,
        )
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        dump = {
            m: {b: {k: v for k, v in r.items() if k != "calibrator"} for b, r in buckets.items()}
            for m, buckets in hz.items()
        }
        out.with_suffix(".json").write_text(json.dumps(dump, indent=2, default=str))
        out.with_suffix(".md").write_text(_render_horizon(hz))
        n_cells = sum(
            1 for buckets in hz.values() for r in buckets.values() if r.get("flip_positive")
        )
        print(
            f"per-horizon (member,bucket) cells clearing climatology: {n_cells} "
            f"-> {out.with_suffix('.md')}"
        )
        return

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
    n_helps = sum(1 for r in result.values() if r.get("recal_helps"))
    n_flip = sum(1 for r in result.values() if r.get("flip_positive"))
    print(
        f"recalibration helps (paired lift CI>0): {n_helps}/{len(result)}; "
        f"members clearing climatology (abs skill CI>0): {n_flip}/{len(result)} "
        f"-> {out.with_suffix('.md')}"
    )


if __name__ == "__main__":
    main()
