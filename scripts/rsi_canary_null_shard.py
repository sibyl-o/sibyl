"""One shard of the CANARY-MATCHED null run: incumbent-generated world at the
canary's exact configuration (K=8, H=2, slots=20) — the distribution the
canary's criterion-1 threshold derives from.

Why this exists separately from the pipeline-null suite: crit-1's threshold
must come from the null distribution of the MAX ARM-BLOCK PASS COUNT at
MATCHED configuration (frozen A4/R2), and the provenance check refuses a
config-hash mismatch. The pipeline suite calibrates the machinery at its own
replicate scale; THIS run calibrates the canary's decision quantities.

Usage (gmk):  .venv/bin/python scripts/rsi_canary_null_shard.py <shard> <nshards> [reps_total]
Requires the geometry at nulls.DEFAULT_GEOMETRY_PATH (scripts/rsi_build_geometry.py).
"""

from __future__ import annotations

import os
import pickle
import sys
from pathlib import Path

from sibyl.research.rsi_experiment.canary import CANARY_H, CANARY_K
from sibyl.research.rsi_experiment.nulls import (
    DEFAULT_GEOMETRY_PATH,
    file_sha256,
    run_world_suite,
)
from sibyl.research.rsi_experiment.state import ExperimentConfig
from sibyl.research.rsi_experiment.worlds import GATE_NULL_WORLD

#: Durable artifact home (A5-2): night 2 lived on tmpfs one reboot from loss.
ARTIFACT_DIR = Path("data/research/rsi_run3")


def resolve_out_dir() -> Path:
    """Output directory for this shard's pickles.

    ``RSI_RUN3_OUT_DIR`` overrides for the replay-for-persistence protocol
    (2026-08-15): a replay writes to its own directory so attempt-3 files are
    never overwritten. The GEOMETRY path is deliberately NOT overridden —
    a replay must run on the original run's geometry bytes.
    """
    override = os.environ.get("RSI_RUN3_OUT_DIR")
    # empty string means UNSET (Path("") is cwd); .resolve() so a relative
    # override cannot land pickles wherever the invoker happened to cd
    return Path(override).resolve() if override else ARTIFACT_DIR


def assert_expected_geometry(geometry_sha: str) -> None:
    """Fail EARLY when the launcher pinned a geometry expectation.

    The replay driver verifies the geometry file it can see, but this process
    is the one that actually loads ``DEFAULT_GEOMETRY_PATH`` — if the two ever
    diverge (an OUT_DIR override pointing the shell at a different tree), the
    identity check would catch it 21 hours too late (#1826 panel)."""
    expected = os.environ.get("RSI_RUN3_EXPECT_GEOMETRY_SHA")
    if expected and geometry_sha != expected:
        raise RuntimeError(
            f"geometry hash mismatch: loaded {geometry_sha[:12]}… but the launcher "
            f"pinned {expected[:12]}… — refusing to burn compute on the wrong geometry"
        )


def persist_outputs(res, *, shard: int, nshards: int, geometry_sha: str, out_dir: Path) -> None:
    """Persist BOTH shard outputs: the canary artifact (unchanged contract)
    and the full ``WorldSuiteResult`` — the pooled slope-CI's input, which
    pre-protocol drivers let die with the process (2026-08-15 protocol §2).
    The artifact is stamped before either pickle so the result's embedded
    artifact and the standalone artifact are the same object state."""
    if res.artifact is None:
        # a resultless artifact pickle would poison pool-time provenance with
        # a None payload — refuse here, at the writer (#1826 panel)
        raise RuntimeError("shard result carries no artifact — refusing to persist")
    res.artifact.shard_index = shard
    res.artifact.n_shards = nshards
    res.artifact.geometry_sha256 = geometry_sha
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / f"rsi_canary_null_{shard}.artifact.pkl", "wb") as f:
        pickle.dump(res.artifact, f)
    with open(out_dir / f"rsi_canary_null_{shard}.result.pkl", "wb") as f:
        pickle.dump(res, f)


def main() -> None:
    sys.path.insert(0, "scripts")
    from rsi_build_geometry import load_geometry

    shard = int(sys.argv[1])
    nshards = int(sys.argv[2])
    reps_total = int(sys.argv[3]) if len(sys.argv) > 3 else 200
    base, extra = divmod(reps_total, nshards)
    reps = base + (1 if shard < extra else 0)  # no silent remainder drop
    batch, geom = load_geometry(DEFAULT_GEOMETRY_PATH)
    geometry_sha = file_sha256(DEFAULT_GEOMETRY_PATH)  # provenance stamp (#1782 F12)
    assert_expected_geometry(geometry_sha)  # launcher pin, fail-early (#1826)
    cfg = ExperimentConfig()  # slots_per_block=20 — the canary's own config
    res = run_world_suite(
        batch,
        geom,
        GATE_NULL_WORLD,
        config=cfg,
        n_replicates=reps,
        k_pairs=CANARY_K,  # matched: 8 (preflight: floor 2^-8=0.0039 <= 0.024)
        h_blocks=CANARY_H,  # matched: 2
        base_seed=7_000_000 + 1000 * shard,
        progress=True,
    )
    ok, detail = res.verdict(is_gate_null=True, config=cfg)
    print(
        f"CANARY-NULL SHARD {shard}: reps={res.n_replicates} "
        f"decision_false_promo={res.false_promotions} "
        f"gate_pass_reps={res.replicates_with_gate_pass} mirror_rej={res.rule_rejections}"
    )
    # ADVISORY ONLY (#1792 panel): the 4/200-scaled bars floor to small
    # integers at shard n, so a healthy null false-FAILs here at a material
    # rate — the BINDING verdict is the pooled one at the design n.
    print(f"  verdict at shard scale (ADVISORY — pooled verdict is binding): {detail}")
    persist_outputs(
        res, shard=shard, nshards=nshards, geometry_sha=geometry_sha, out_dir=resolve_out_dir()
    )
    print("artifact saved", flush=True)


if __name__ == "__main__":
    main()
