"""The BINDING pooled run-3 verdict + the replay identity check
(2026-08-15 replay-for-persistence protocol; A5-5.2 sweep §10: "the binding
verdict is pooled at design n").

Usage (gmk, after the replay completes):

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_pool_verdict.py data/research/rsi_run3/replay \
        --verify-against data/research/rsi_run3

Order is frozen: (1) replay identity vs the attempt-3 artifacts,
field-exact; (2) stdout counter cross-check vs the attempt-3 shard
summaries; (3) A5-5.4 acceptance bands — provenance/floors via
``pool_artifacts``, the 98% exposure cap here — read BEFORE any criterion;
(4) ``WorldSuiteResult.verdict`` at the pooled design n: decision ceiling,
mirror ceiling, slope CI, prevalence. Exit 0 = PASS; 2 = FAIL/VOID/refusal.
"""

from __future__ import annotations

import argparse
import pickle
import re
import sys
from dataclasses import dataclass, fields
from pathlib import Path

from sibyl.research.rsi_experiment.nulls import (
    NullCalibrationArtifact,
    WorldSuiteResult,
)
from sibyl.research.rsi_experiment.state import ExperimentConfig

_SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS_DIR))
from rsi_run_canary import pool_artifacts  # noqa: E402  (script-layer sibling)

#: A5-5.4 exposure band CAP, frozen in the 2026-08-13 sweep §9. Deliberately
#: NOT an ExperimentConfig knob: config fields are hash-covered, and adding
#: one would change ``config_hash`` and orphan attempt 3's artifacts at pool
#: time. The floor half lives in ``exposure_floor_failure`` (config-read).
EXPOSURE_CAP = 0.98

_SUMMARY_RE = re.compile(
    r"CANARY-NULL SHARD (?P<shard>\d+): reps=(?P<reps>\d+) "
    r"decision_false_promo=(?P<decision_false_promo>\d+) "
    r"gate_pass_reps=(?P<gate_pass_reps>\d+) mirror_rej=(?P<mirror_rej>\d+)"
)


def parse_shard_summary(text: str) -> dict[str, int]:
    """Parse the durable per-shard stdout summary line into its counters."""
    m = _SUMMARY_RE.search(text)
    if m is None:
        raise RuntimeError("no CANARY-NULL SHARD summary line found")
    return {k: int(v) for k, v in m.groupdict().items()}


def _shard_index_of(path: Path) -> int:
    m = re.search(r"rsi_canary_null_(\d+)\.", path.name)
    if m is None:
        raise RuntimeError(f"{path}: unrecognized shard filename")
    return int(m.group(1))


def _load(path: Path):
    with open(path, "rb") as f:
        return pickle.load(f)


def _artifact_mismatches(a: NullCalibrationArtifact, b: NullCalibrationArtifact) -> list[str]:
    """Field names where two artifacts differ. Floats are EXACT (protocol §4:
    the determinism the design claims is bit-level; tolerance would let a
    silent nondeterminism through under the same name as identity)."""
    return [
        f.name for f in fields(NullCalibrationArtifact) if getattr(a, f.name) != getattr(b, f.name)
    ]


def verify_replay_identity(replay_dir: Path, attempt_dir: Path) -> None:
    """Protocol §4: every replay artifact must equal the corresponding
    attempt-3 artifact field-for-field; shard sets must match exactly.
    Any divergence voids the replay and indicts the determinism premise."""
    pat = "rsi_canary_null_*.artifact.pkl"
    replay = {_shard_index_of(p): p for p in sorted(Path(replay_dir).glob(pat))}
    attempt = {_shard_index_of(p): p for p in sorted(Path(attempt_dir).glob(pat))}
    if set(replay) != set(attempt):
        lopsided = sorted(set(replay).symmetric_difference(attempt))
        names = ", ".join(f"shard {s}" for s in lopsided)
        raise RuntimeError(
            f"shard sets differ — {names} present on one side only "
            f"(replay has {sorted(replay)}, attempt has {sorted(attempt)})"
        )
    for s in sorted(replay):
        bad = _artifact_mismatches(_load(replay[s]), _load(attempt[s]))
        if bad:
            raise RuntimeError(
                f"DIVERGED: shard {s} artifact fields {bad} differ between replay and "
                "attempt 3 — the bit-identical-rerun premise failed; the replay is void "
                "and a fresh fully-persisting run is required (protocol §4)"
            )
    print(f"replay identity VERIFIED: {len(replay)} shards field-exact vs attempt 3")


def crosscheck_stdout_counters(replay_dir: Path, attempt_out_dir: Path) -> None:
    """Protocol §5: attempt 3's durable stdout counters must equal the
    replay's persisted result counters — part of the identity argument."""
    for rp in sorted(Path(replay_dir).glob("rsi_canary_null_*.result.pkl")):
        s = _shard_index_of(rp)
        out = Path(attempt_out_dir) / f"shard_{s}.out"
        if not out.exists():
            raise RuntimeError(f"shard {s}: no attempt-3 stdout at {out}")
        parsed = parse_shard_summary(out.read_text())
        res: WorldSuiteResult = _load(rp)
        expected = {
            "reps": res.n_replicates,
            "decision_false_promo": res.false_promotions,
            "gate_pass_reps": res.replicates_with_gate_pass,
            "mirror_rej": res.rule_rejections,
        }
        for key, want in expected.items():
            if parsed[key] != want:
                raise RuntimeError(
                    f"DIVERGED: shard {s} {key} — attempt-3 stdout says {parsed[key]}, "
                    f"replay result carries {want}"
                )
    print("stdout counter cross-check VERIFIED")


@dataclass
class PooledReport:
    ok: bool
    detail: str
    result: WorldSuiteResult


def pooled_verdict(
    dirpath: Path, cfg: ExperimentConfig, *, expected_total_reps: int = 200
) -> PooledReport:
    """The binding verdict at design n, from a directory of shard pickles.

    ``pool_artifacts`` supplies every provenance refusal (config hash, world,
    K/H, contiguous complete shard set, exact replicate total, geometry,
    machinery seeds, starvation floors, vacuity). The A5-5.4 exposure CAP is
    read here, BEFORE any criterion. Then the pooled ``WorldSuiteResult``
    carries the summed counters + concatenated slope series into
    ``verdict(is_gate_null=True)``.
    """
    dirpath = Path(dirpath)
    art_paths = sorted(str(p) for p in dirpath.glob("rsi_canary_null_*.artifact.pkl"))
    pooled_art = pool_artifacts(art_paths, cfg, expected_total_reps=expected_total_reps)

    # A5-5.4 band, read before any criterion: a ≥98%-gated run means the
    # eligibility layer stopped rejecting anything — VOID, not FAIL.
    frac = pooled_art.gated_slots / pooled_art.expected_slots if pooled_art.expected_slots else 0.0
    if frac > EXPOSURE_CAP:
        raise RuntimeError(
            f"VOID (A5-5.4): pooled gated exposure {frac:.1%} exceeds the 98% cap — "
            "eligibility bypass; no criterion is read"
        )

    pooled = WorldSuiteResult(world=pooled_art.world, n_replicates=0)
    for ap in art_paths:
        s = _shard_index_of(Path(ap))
        rp = dirpath / f"rsi_canary_null_{s}.result.pkl"
        if not rp.exists():
            raise RuntimeError(f"shard {s}: artifact present but no result pickle at {rp}")
        res: WorldSuiteResult = _load(rp)
        standalone: NullCalibrationArtifact = _load(Path(ap))
        if res.artifact is None:
            raise RuntimeError(f"shard {s}: result pickle carries no artifact")
        bad = _artifact_mismatches(res.artifact, standalone)
        if bad:
            raise RuntimeError(
                f"shard {s}: result/artifact mismatch on field(s) {bad} — the two pickles "
                "must travel as one generation; re-run the shard"
            )
        pooled.n_replicates += res.n_replicates
        pooled.false_promotions += res.false_promotions
        pooled.rule_rejections += res.rule_rejections
        pooled.replicates_with_gate_pass += res.replicates_with_gate_pass
        pooled.promotion_count_reported += res.promotion_count_reported
        pooled.slope_deltas.extend(res.slope_deltas)
    pooled.artifact = pooled_art
    ok, detail = pooled.verdict(is_gate_null=True, config=cfg)
    return PooledReport(ok=ok, detail=detail, result=pooled)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("replay_dir", type=Path)
    ap.add_argument(
        "--verify-against",
        type=Path,
        default=None,
        help="attempt-3 artifact dir; also read for shard_*.out counter cross-check",
    )
    ap.add_argument("--expected-total-reps", type=int, default=200)
    args = ap.parse_args()
    try:
        if args.verify_against is not None:
            verify_replay_identity(args.replay_dir, args.verify_against)
            crosscheck_stdout_counters(args.replay_dir, args.verify_against)
        report = pooled_verdict(
            args.replay_dir, ExperimentConfig(), expected_total_reps=args.expected_total_reps
        )
    except RuntimeError as exc:
        print(f"HALT-CLASS REFUSAL: {exc}")
        sys.exit(2)
    print("BINDING POOLED VERDICT (run 3, design n):")
    print(f"  {report.detail}")
    print(f"  PASSED: {report.ok}")
    if not report.ok:
        print("  >>> the null suite FAILED a frozen criterion; amendment/redesign required.")
        sys.exit(2)
    print("  >>> null suite clean — proceed to crit-1/crit-3 derivation + the canary.")


if __name__ == "__main__":
    main()
