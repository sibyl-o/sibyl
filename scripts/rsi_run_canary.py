"""THE CANARY — one real-LLM run at 2 arms × K=8 × H=2 × 20 slots = 640
proposals on the gate-null world, adjudicated by the three frozen failable
criteria. HALTS the experiment on any failure (pre-registered consequence).

Usage (gmk, after the canary-matched null artifacts exist):

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_run_canary.py /tmp/rsi_canary_null_*.artifact.pkl

Pools the shard artifacts (validating every config hash), derives the
criterion-1 threshold (failability asserted BEFORE the run), builds one
LlmDensityGenerator per physical trajectory (2 per pair — never shared
instances), and runs the canary. The run consumes ~640 claude-CLI calls on
the operator's subscription; all verdicts are recorded, and per the frozen
quarantine nothing here touches any production surface.
"""

from __future__ import annotations

import glob
import pickle
import sys

from sibyl.research.rsi_experiment.canary import run_canary
from sibyl.research.rsi_experiment.generators import LlmDensityGenerator
from sibyl.research.rsi_experiment.nulls import NullCalibrationArtifact
from sibyl.research.rsi_experiment.state import ExperimentConfig


def pool_artifacts(paths: list[str], cfg: ExperimentConfig) -> NullCalibrationArtifact:
    pooled: NullCalibrationArtifact | None = None
    seen_shards: set[int] = set()
    for path in sorted(paths):
        with open(path, "rb") as f:
            a: NullCalibrationArtifact = pickle.load(f)
        if a.config_hash != cfg.config_hash():
            raise RuntimeError(f"{path}: config hash mismatch — not a matched-config artifact")
        if a.world != "incumbent_generated":
            raise RuntimeError(f"{path}: wrong world {a.world}")
        if pooled is None:
            pooled = NullCalibrationArtifact(
                config_hash=a.config_hash,
                world=a.world,
                n_replicates=0,
                k_pairs=a.k_pairs,
                h_blocks=a.h_blocks,
            )
        if a.shard_index is not None and a.shard_index in seen_shards:
            raise RuntimeError(f"{path}: duplicate shard {a.shard_index}")
        if a.shard_index is not None:
            seen_shards.add(a.shard_index)
        pooled.n_replicates += a.n_replicates
        pooled.max_armblock_pass_counts.extend(a.max_armblock_pass_counts)
        pooled.pooled_per_event_deltas.extend(a.pooled_per_event_deltas)
        pooled.gated_slots += a.gated_slots
        pooled.expected_slots += a.expected_slots
        pooled.gated_per_replicate.extend(a.gated_per_replicate)
    if pooled is None:
        raise RuntimeError("no artifacts found")
    # exposure floors mirror the suite verdict (panel R2-harness): a starved
    # null distribution must not calibrate the canary's thresholds
    if pooled.expected_slots > 0 and pooled.gated_slots / pooled.expected_slots < 0.25:
        raise RuntimeError(
            f"STARVED null artifact: {pooled.gated_slots}/{pooled.expected_slots} gated"
        )
    print(
        f"pooled: {pooled.n_replicates} replicates, "
        f"{len(pooled.max_armblock_pass_counts)} max-counts, "
        f"{len(pooled.pooled_per_event_deltas)} per-event deltas"
    )
    if not pooled.pooled_per_event_deltas:
        raise RuntimeError("VACUOUS null artifact — no gated evidence; canary refuses to run")
    return pooled


def main() -> None:
    sys.path.insert(0, "scripts")
    from rsi_build_geometry import load_geometry

    paths = sys.argv[1:] or sorted(glob.glob("/tmp/rsi_canary_null_*.artifact.pkl"))
    try:
        _run(paths, load_geometry)
    except RuntimeError as exc:
        print(f"HALT-CLASS REFUSAL: {exc}")
        sys.exit(2)


def _run(paths: list[str], load_geometry) -> None:
    batch, geom = load_geometry("/tmp/rsi_geometry.npz")
    cfg = ExperimentConfig()
    artifact = pool_artifacts(paths, cfg)

    def make_generator(pair_id: int, physical_index: int) -> LlmDensityGenerator:
        # one instance per PHYSICAL trajectory — never shared (harness R1)
        del pair_id, physical_index  # identity is positional; generators are stateless here
        return LlmDensityGenerator(geom, feedback_window=cfg.feedback_window)

    # exit codes: 0 = canary clean; 2 = halt-class (criterion failure,
    # vacuous/starved artifact, provenance refusal); 1 = infrastructure error.
    verdict = run_canary(batch, make_generator, artifact=artifact, config=cfg)
    print("CANARY VERDICT:")
    print(f"  {verdict.reason}")
    print(f"  PASSED: {verdict.passed}")
    if verdict.halts:
        print("  >>> HALT: the experiment does NOT proceed to block 1; amendment required.")
        sys.exit(2)
    print("  >>> canary clean — block 1 may be scheduled once the frozen look opens (2026-08-19).")


main()
