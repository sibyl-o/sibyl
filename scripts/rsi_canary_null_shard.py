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
    if res.artifact is not None:
        res.artifact.shard_index = shard
        res.artifact.n_shards = nshards
        res.artifact.geometry_sha256 = geometry_sha
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    with open(ARTIFACT_DIR / f"rsi_canary_null_{shard}.artifact.pkl", "wb") as f:
        pickle.dump(res.artifact, f)
    print("artifact saved", flush=True)


if __name__ == "__main__":
    main()
