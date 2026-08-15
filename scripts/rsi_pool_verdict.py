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
    """Parse the durable per-shard stdout summary line into its counters.

    Exactly ONE summary line is required (#1826 panel, 7/7 legs): the
    crash-rerun lane can append a second summary to a shard's ``.out``, and a
    first-match-wins parse would silently check the aborted one."""
    matches = list(_SUMMARY_RE.finditer(text))
    if len(matches) != 1:
        raise RuntimeError(
            f"expected exactly one CANARY-NULL SHARD summary line, found {len(matches)}"
        )
    return {k: int(v) for k, v in matches[0].groupdict().items()}


_FILENAME_RE = re.compile(r"rsi_canary_null_(\d+)\.(artifact|result)\.pkl")


def _shard_index_of(path: Path) -> int:
    # fullmatch (#1826 panel): 'rsi_canary_null_0.extra.artifact.pkl' must be
    # unrecognized, not silently parsed as shard 0
    m = _FILENAME_RE.fullmatch(path.name)
    if m is None:
        raise RuntimeError(f"{path}: unrecognized shard filename")
    return int(m.group(1))


def _shard_map(paths, what: str) -> dict[int, Path]:
    """{shard: path}, refusing index collisions (#1826 panel, Kimi H2:
    'rsi_canary_null_03' and 'rsi_canary_null_3' both parse to shard 3 —
    a dict comprehension would silently shadow one while a naive loop
    double-counts)."""
    out: dict[int, Path] = {}
    for p in paths:
        s = _shard_index_of(p)
        if s in out:
            raise RuntimeError(f"duplicate {what} files for shard {s}: {out[s].name}, {p.name}")
        out[s] = p
    return out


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
    replay = _shard_map(sorted(Path(replay_dir).glob(pat)), "artifact")
    attempt = _shard_map(sorted(Path(attempt_dir).glob(pat)), "artifact")
    if not replay:
        # an empty comparison must never print VERIFIED (#1826 panel): a
        # typo'd path would otherwise "verify" zero shards
        raise RuntimeError(f"no artifacts found in {replay_dir} — nothing to verify")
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
    result_paths = _shard_map(
        sorted(Path(replay_dir).glob("rsi_canary_null_*.result.pkl")), "result"
    )
    if not result_paths:
        raise RuntimeError(f"no result pickles in {replay_dir} — nothing to cross-check")
    for s, rp in sorted(result_paths.items()):
        out = Path(attempt_out_dir) / f"shard_{s}.out"
        if not out.exists():
            raise RuntimeError(f"shard {s}: no attempt-3 stdout at {out}")
        parsed = parse_shard_summary(out.read_text())
        if parsed["shard"] != s:
            # shard_0.out carrying a shard-7 summary with matching counters
            # must not pass (#1826 panel, OpenAI): the summary's own shard id
            # is part of the identity being checked
            raise RuntimeError(
                f"DIVERGED: shard {s} stdout file says shard {parsed['shard']} — "
                "shard id inside the summary must match the filename"
            )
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
    art_map = _shard_map(sorted(dirpath.glob("rsi_canary_null_*.artifact.pkl")), "artifact")
    art_paths = [str(art_map[s]) for s in sorted(art_map)]
    pooled_art = pool_artifacts(art_paths, cfg, expected_total_reps=expected_total_reps)

    # Per-shard result/artifact pairing is PROVENANCE, so it runs before the
    # band read (#1826 panel, GLM: a generation-mismatched pair must not hide
    # behind an exposure VOID).
    pooled = WorldSuiteResult(world=pooled_art.world, n_replicates=0)
    for s in sorted(art_map):
        rp = dirpath / f"rsi_canary_null_{s}.result.pkl"
        if not rp.exists():
            raise RuntimeError(f"shard {s}: artifact present but no result pickle at {rp}")
        res: WorldSuiteResult = _load(rp)
        standalone: NullCalibrationArtifact = _load(art_map[s])
        if res.artifact is None:
            raise RuntimeError(f"shard {s}: result pickle carries no artifact")
        bad = _artifact_mismatches(res.artifact, standalone)
        if bad:
            raise RuntimeError(
                f"shard {s}: result/artifact mismatch on field(s) {bad} — the two pickles "
                "must travel as one generation; re-run the shard"
            )
        # result-side series/count tie-outs (#1826 panel, OpenAI/Kimi): a
        # result carrying N replicates but N-1 slopes would hand the pooled
        # slope CI the wrong sample while every other check passes
        if len(res.slope_deltas) != res.n_replicates:
            raise RuntimeError(
                f"shard {s}: {len(res.slope_deltas)} slope deltas for "
                f"{res.n_replicates} replicates — re-run the shard"
            )
        if res.n_replicates != standalone.n_replicates:
            raise RuntimeError(
                f"shard {s}: result reps {res.n_replicates} != artifact reps "
                f"{standalone.n_replicates}"
            )
        pooled.n_replicates += res.n_replicates
        pooled.false_promotions += res.false_promotions
        pooled.rule_rejections += res.rule_rejections
        pooled.replicates_with_gate_pass += res.replicates_with_gate_pass
        pooled.promotion_count_reported += res.promotion_count_reported
        pooled.slope_deltas.extend(res.slope_deltas)

    # post-pool invariants tying the result sums back to the pooled artifact
    if pooled.n_replicates != pooled_art.n_replicates:
        raise RuntimeError(
            f"pooled result reps {pooled.n_replicates} != pooled artifact reps "
            f"{pooled_art.n_replicates}"
        )
    if len(pooled.slope_deltas) != pooled.n_replicates:
        raise RuntimeError(
            f"pooled slope series {len(pooled.slope_deltas)} != {pooled.n_replicates} replicates"
        )

    # A5-5.4 band, read before any criterion (after provenance, before verdict)
    assert_exposure_within_band(pooled_art)

    pooled.artifact = pooled_art
    ok, detail = pooled.verdict(is_gate_null=True, config=cfg)
    return PooledReport(ok=ok, detail=detail, result=pooled)


def assert_exposure_within_band(artifact: NullCalibrationArtifact) -> None:
    """A5-5.4 exposure band, upper end. The kernel doc froze a CLOSED band —
    'pooled gated exposure within [25%, 98%]' — so exactly 98.0% is INSIDE
    and the VOID fires strictly above (the sweep §9 prose '≥98% indicates a
    bypass' is the looser restatement; the band text governs). The floor half
    is enforced by ``exposure_floor_failure`` inside ``pool_artifacts``.
    A non-positive ``expected_slots`` refuses rather than passing as 0.0
    (#1826 panel: fail-open on a degenerate input)."""
    if artifact.expected_slots <= 0:
        raise RuntimeError(
            f"degenerate pooled artifact: expected_slots={artifact.expected_slots} — "
            "cannot evaluate the exposure band"
        )
    frac = artifact.gated_slots / artifact.expected_slots
    if frac > EXPOSURE_CAP:
        raise RuntimeError(
            f"VOID (A5-5.4): pooled gated exposure {frac:.4%} is outside the closed "
            f"[25%, 98%] band (strictly above the 98% cap) — eligibility bypass; "
            "no criterion is read"
        )


#: the run-3 design total. Deliberately NOT operator-configurable on the CLI
#: (#1826 panel, OpenAI H5): a binding verdict at any other n is not the
#: pre-registered object. Tests parameterize via pooled_verdict()'s kwarg.
RUN3_EXPECTED_REPS = 200


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("replay_dir", type=Path)
    ap.add_argument(
        "--verify-against",
        type=Path,
        required=True,
        help="attempt-3 artifact dir (also read for shard_*.out counter cross-check). "
        "REQUIRED: the frozen order's steps 1-2 are not skippable — a binding "
        "verdict without the identity check is unreachable by construction "
        "(#1826 panel, 6/7 legs).",
    )
    args = ap.parse_args()
    try:
        verify_replay_identity(args.replay_dir, args.verify_against)
        crosscheck_stdout_counters(args.replay_dir, args.verify_against)
        report = pooled_verdict(
            args.replay_dir, ExperimentConfig(), expected_total_reps=RUN3_EXPECTED_REPS
        )
    except Exception as exc:  # noqa: BLE001 — exit-code contract: anything unclean is a 2
        print(f"HALT-CLASS REFUSAL: {type(exc).__name__}: {exc}")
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
