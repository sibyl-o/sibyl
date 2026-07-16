"""Weekly v17 signal watch — re-measure the crypto cohort as history accrues.

The 2026-07-12 signal-viability arc (#1314-#1318) ended DATA-GATED: itransformer
shows a real, tenor-controlled cross-sectional signal on medium(3-8d) contracts,
but the shadow log held only ~12 days of decisions, so nothing settled before a
latency-honest cutoff (`train=0`) and neither recalibration nor forward
stability could be validated. This watch closes the loop: each week it re-runs
the three merged diagnostics against the grown `validator_outcomes.jsonl` and
prints ONE machine-greppable verdict line that flips to READY exactly when the
latency-honest medium-horizon train set stops being empty.

Observe-only (ADR-021 discipline): writes research artifacts, never touches a
model, calibrator sidecar, or the serve path. Deployed as
`sibyl-v17-signal-watch.{service,timer}` (Mon 06:30 UTC).

Runs, in order (each exactly as its CLI runs by hand — artifacts identical):
  1. scripts/diagnose_crypto_cohort_signal.py   -> crypto_v17_signal_diagnosis.{json,md}
  2. scripts/recalibrate_crypto_cohort.py        -> crypto_v17_recalibration_proof.{json,md}
  3. scripts/recalibrate_crypto_cohort.py --per-horizon -> crypto_v17_per_horizon.{json,md}

Then parses the JSON artifacts and prints:
  V17_SIGNAL_WATCH: status=ACCUMULATING|READY verdict=<diagnosis> ...

READY = a medium-bucket (member, cell) is measurable (neither insufficient nor
degenerate) under the latency-honest decision-time split AND its held-out
n_eval >= MIN_EVAL_FOR_READY — i.e. enough contracts have both decided AND
settled before a cutoff to fit an honest calibrator with a non-noise CI. That
is the pre-registered trigger to re-open the itransformer-medium hypothesis
(multi-fold rolling IC + CIs), NOT an auto-promotion of anything.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
OUT_DIR = "data/research"
# READY needs a cell that is not merely measurable but characterizable: with
# block=50 in the child harness, 200 held-out rows = 4 bootstrap blocks — the
# floor below which a "measurable" cell is statistical noise, not a lifted gate.
MIN_EVAL_FOR_READY = 200


def _run(script: str, *args: str, python: str) -> int:
    cmd = [python, str(REPO / "scripts" / script), *args]
    print(f"v17-watch: running {' '.join(cmd[1:])}", flush=True)
    return subprocess.run(cmd, cwd=REPO, check=False).returncode


# Pre-registered dead-era exclusion (operator-approved 2026-07-16): the v17
# cohort SERVING stream was dead from ~mid-June to 2026-07-15 — extractor-width
# drift (223 live features vs the models' frozen 106) made EVERY predict()
# raise, and the except->0.5 stub telescoped the event ladder to exact-0.0
# betweens / 0.5 tails for all five models (fixed by #1363, deployed
# 2026-07-15). Rows decided before this floor are fabricated constants, not
# forecasts; counting them toward the n_eval>=200 READY gate would be
# gate-integrity contamination. Floor = first fully-clean serve date.
ERA_FLOOR_DEFAULT = "2026-07-16"


def filter_window(
    src: Path,
    dst: Path,
    *,
    window_days: int,
    now: datetime | None = None,
    era_floor: str | None = None,
) -> int:
    """Stream-copy rows whose decided_at falls in the trailing window.

    The validator log grows ~20MB/day forever; the three child tools each load
    it fully into memory, so an unbounded file is an OOM/timeout time-bomb
    (panel finding). One line-by-line pass here (O(1) memory) bounds all three
    parses. ISO-8601 timestamps compare lexicographically, so no per-row
    datetime parsing is needed. Rows without a parseable decided_at are KEPT
    (defensive — the children apply their own filters; the KNOWN dead-era rows
    all carry decided_at, so this cannot reintroduce them — a future stub
    emitting undated rows would rely on the children as backstop).
    ``era_floor`` (ISO date or timestamp) hard-floors the window regardless of
    ``window_days`` — see ERA_FLOOR_DEFAULT. A non-ISO floor raises: garbage
    sorts after every real timestamp, which would silently empty the window
    and freeze the gate at a false NOT-READY.
    """
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=window_days)).isoformat()
    if era_floor:
        try:
            datetime.fromisoformat(era_floor)
        except ValueError:
            raise SystemExit(f"--era-floor must be ISO-8601, got: {era_floor!r}") from None
        cutoff = max(cutoff, era_floor)
    n = 0
    with src.open() as fin, dst.open("w") as fout:
        for line in fin:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                decided = json.loads(stripped).get("decided_at")
            except json.JSONDecodeError:
                continue
            if decided is None or str(decided) >= cutoff:
                fout.write(line if line.endswith("\n") else line + "\n")
                n += 1
    return n


def readiness(per_horizon: dict[str, Any], diagnosis: dict[str, Any]) -> dict[str, Any]:
    """Pure readiness verdict from the two JSON artifacts.

    READY when a medium-bucket cell is measurable (latency-honest train set
    exists) AND its held-out n_eval clears MIN_EVAL_FOR_READY — a single
    tiny-but-fittable cell must not lift the gate (panel finding). All
    measurable cells are surfaced so the journal line is actionable without
    opening the artifacts.
    """
    measurable: list[tuple[str, int, float | None]] = []
    for member, buckets in per_horizon.items():
        for bucket, cell in buckets.items():
            if not bucket.startswith("medium("):
                continue
            if cell.get("insufficient") or cell.get("degenerate"):
                continue
            skill = cell.get("brier_skill_after")
            measurable.append((member, int(cell.get("n_eval", 0)), skill))
    measurable.sort(key=lambda t: -(t[2] if t[2] is not None else float("-inf")))
    ready = any(n >= MIN_EVAL_FOR_READY for _, n, _ in measurable)
    return {
        "status": "READY" if ready else "ACCUMULATING",
        "verdict": diagnosis.get("verdict"),
        "n_members": diagnosis.get("n_members"),
        "medium_measurable": [
            {"member": m, "n_eval": n, "brier_skill_after": s} for m, n, s in measurable
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outcomes", default="data/validator_outcomes.jsonl")
    ap.add_argument("--n-boot", type=int, default=500)
    ap.add_argument("--block", type=int, default=50)
    ap.add_argument(
        "--window-days",
        type=int,
        default=90,
        help="trailing decided_at window streamed to the child tools "
        "(bounds memory/runtime as the log grows; 90d >> the 15-20 expiry "
        "cycles the readiness gate needs)",
    )
    ap.add_argument(
        "--era-floor",
        default=ERA_FLOOR_DEFAULT,
        help="hard decided_at floor excluding the pre-#1363 dead-stream era "
        "(pre-registered exclusion, operator-approved 2026-07-16); pass '' "
        "to disable for forensic re-runs",
    )
    args = ap.parse_args()

    outcomes = REPO / args.outcomes
    if not outcomes.exists():
        print(f"V17_SIGNAL_WATCH: status=ERROR reason=missing_outcomes path={outcomes}")
        return 2

    # Windowed copy on DISK (data/, not tmpfs — gmk's /tmp is RAM-backed).
    windowed = REPO / OUT_DIR / ".v17_watch_window.jsonl"
    windowed.parent.mkdir(parents=True, exist_ok=True)
    n_rows = filter_window(
        outcomes, windowed, window_days=args.window_days, era_floor=args.era_floor or None
    )
    print(
        f"v17-watch: windowed {n_rows} rows (last {args.window_days}d, "
        f"era_floor={args.era_floor or 'off'}) -> {windowed.name}"
    )

    py = sys.executable
    common = [
        "--outcomes",
        str(windowed),
        "--n-boot",
        str(args.n_boot),
        "--block",
        str(args.block),
    ]
    try:
        rcs = {
            "diagnosis": _run(
                "diagnose_crypto_cohort_signal.py",
                *common,
                "--out",
                f"{OUT_DIR}/crypto_v17_signal_diagnosis",
                python=py,
            ),
            "recalibration": _run(
                "recalibrate_crypto_cohort.py",
                *common,
                "--out",
                f"{OUT_DIR}/crypto_v17_recalibration_proof",
                python=py,
            ),
            "per_horizon": _run(
                "recalibrate_crypto_cohort.py",
                "--per-horizon",
                *common,
                "--out",
                f"{OUT_DIR}/crypto_v17_per_horizon",
                python=py,
            ),
        }
    finally:
        windowed.unlink(missing_ok=True)
    failed = {k: v for k, v in rcs.items() if v != 0}
    if failed:
        print(f"V17_SIGNAL_WATCH: status=ERROR reason=tool_failed rcs={failed}")
        return 1

    per_horizon = json.loads((REPO / OUT_DIR / "crypto_v17_per_horizon.json").read_text())
    diagnosis = json.loads((REPO / OUT_DIR / "crypto_v17_signal_diagnosis.json").read_text())
    r = readiness(per_horizon, diagnosis)
    best = r["medium_measurable"][0] if r["medium_measurable"] else None
    best_str = (
        f" best_medium={best['member']}:n={best['n_eval']}:bs={best['brier_skill_after']}"
        if best
        else " medium_train=EMPTY"
    )
    print(
        f"V17_SIGNAL_WATCH: status={r['status']} verdict={r['verdict']}"
        f" medium_measurable={len(r['medium_measurable'])}{best_str}"
    )
    if r["status"] == "READY":
        print(
            "V17_SIGNAL_WATCH: READY — latency-honest medium-horizon train set exists."
            " Next (pre-registered, NOT automatic): multi-fold rolling-IC + CI"
            " characterization of the itransformer-medium hypothesis before any build."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
