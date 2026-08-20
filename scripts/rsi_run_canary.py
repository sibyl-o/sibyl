"""THE CANARY — one real-LLM run at 2 arms × K=8 × H=2 × 20 slots = 640
proposals on the gate-null world, adjudicated by the three frozen failable
criteria. HALTS the experiment on any failure (pre-registered consequence).

Usage (gmk, after the canary-matched null artifacts exist):

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_run_canary.py data/research/rsi_run3/rsi_canary_null_*.artifact.pkl

Pools the shard artifacts (validating every config hash, the geometry
sha256, the matched K/H configuration, and the contiguous complete shard
set + expected replicate total — #1782 F4/F12), derives the criterion-1
threshold (failability asserted BEFORE the run), builds one
LlmDensityGenerator per physical trajectory (2 per pair — never shared
instances), and runs the canary. The run consumes ~640 claude-CLI calls on
the operator's subscription; all verdicts are recorded, and per the frozen
quarantine nothing here touches any production surface.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import pickle
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from sibyl.claude_cli import ThrottlePolicy
from sibyl.research.rsi_experiment.canary import (
    CANARY_H,
    CANARY_K,
    InstrumentRefusal,
    SlotLedger,
    run_canary,
)
from sibyl.research.rsi_experiment.generators import LlmDensityGenerator
from sibyl.research.rsi_experiment.nulls import (
    DEFAULT_GEOMETRY_PATH,
    INVARIANCE_REP_SEED,
    NullCalibrationArtifact,
    cp_lower_bound,
    exposure_floor_failure,
    file_sha256,
)
from sibyl.research.rsi_experiment.state import ExperimentConfig
from sibyl.research.rsi_experiment.worlds import GATE_NULL_WORLD


def pool_artifacts(
    paths: list[str],
    cfg: ExperimentConfig,
    *,
    expected_k: int = CANARY_K,
    expected_h: int = CANARY_H,
    expected_total_reps: int = 200,
) -> NullCalibrationArtifact:
    """Pool shard artifacts into ONE matched-configuration null artifact,
    refusing (RuntimeError, halt-class) anything that would let the canary
    derive its thresholds from the wrong distribution: config-hash or
    world mismatch, K/H not the canary's (#1782 F4), an incomplete or
    inconsistent shard set, a replicate total short of the design,
    mixed/missing geometry hashes (#1782 F12), machinery-seed overlap
    between shards (#1782 item 12b), starvation (#1782 F5/F6), and
    vacuity."""
    pooled: NullCalibrationArtifact | None = None
    seen_shards: set[int] = set()
    seen_machinery: set[int] = set()
    n_shards: int | None = None
    for path in sorted(paths):
        with open(path, "rb") as f:
            a: NullCalibrationArtifact = pickle.load(f)
        if a.config_hash != cfg.config_hash():
            raise RuntimeError(f"{path}: config hash mismatch — not a matched-config artifact")
        if a.world != GATE_NULL_WORLD:
            raise RuntimeError(f"{path}: wrong world {a.world}")
        if a.k_pairs != expected_k or a.h_blocks != expected_h:
            raise RuntimeError(
                f"{path}: K={a.k_pairs}/H={a.h_blocks} is not the canary's matched "
                f"configuration K={expected_k}/H={expected_h}"
            )
        if a.shard_index is None or a.n_shards is None:
            raise RuntimeError(f"{path}: unsharded artifact — shard_index/n_shards missing")
        # bounds-check per artifact (#1792 panel, OpenAI): a surplus or
        # negative shard_index must not survive to the set-equality check
        if not 0 <= a.shard_index < a.n_shards:
            raise RuntimeError(
                f"{path}: shard_index {a.shard_index} out of range 0..{a.n_shards - 1}"
            )
        if n_shards is None:
            n_shards = a.n_shards
        elif a.n_shards != n_shards:
            raise RuntimeError(f"{path}: inconsistent n_shards {a.n_shards} != {n_shards}")
        if a.shard_index in seen_shards:
            raise RuntimeError(f"{path}: duplicate shard {a.shard_index}")
        seen_shards.add(a.shard_index)
        # per-replicate series must align with the replicate count (#1792
        # panel, OpenAI MEDIUM): a truncated series silently distorts both
        # the starvation floor and the crit-1 max-count distribution
        if len(a.gated_per_replicate) != a.n_replicates:
            raise RuntimeError(
                f"{path}: {len(a.gated_per_replicate)} gated_per_replicate entries "
                f"for {a.n_replicates} replicates"
            )
        if len(a.max_armblock_pass_counts) != a.n_replicates:
            raise RuntimeError(
                f"{path}: {len(a.max_armblock_pass_counts)} max_armblock_pass_counts "
                f"for {a.n_replicates} replicates"
            )
        # the #1782 counters are REQUIRED (#1792 GLM): a default-0 fallback
        # would let one stale shard silently drag the pooled prevalence LB
        # down — same refusal style as geometry_sha256. 0 is a valid VALUE;
        # only a missing FIELD refuses. NB: int-defaulted dataclass fields
        # exist as CLASS attributes, so getattr on a pre-#1782 pickle returns
        # 0, not a sentinel — the instance __dict__ is the honest witness.
        for counter in ("slot_level_passes", "replicates_with_gate_pass", "inv_symmetric_passes"):
            if counter not in a.__dict__:
                raise RuntimeError(f"{path}: artifact carries no {counter} — re-run the shard")
        # geometry provenance (#1782 F12): getattr, not attribute access, so a
        # pre-#1782 pickle refuses with THIS message instead of AttributeError
        geo = getattr(a, "geometry_sha256", None)
        if geo is None:
            raise RuntimeError(f"{path}: artifact carries no geometry_sha256 — re-run the shard")
        if pooled is None:
            pooled = NullCalibrationArtifact(
                config_hash=a.config_hash,
                world=a.world,
                n_replicates=0,
                k_pairs=a.k_pairs,
                h_blocks=a.h_blocks,
                n_shards=a.n_shards,
                geometry_sha256=geo,
            )
        elif geo != pooled.geometry_sha256:
            raise RuntimeError(
                f"{path}: geometry hash {geo} != {pooled.geometry_sha256} — shards were "
                "calibrated on different geometries"
            )
        # machinery-seed provenance (#1782 item 12b): a shard whose machinery
        # streams overlap another's (or its own) breaks the exchangeable-
        # replicate independence the pre-reg's seed language asserts. The
        # invariance replicate's constant seed is deliberately NOT in this
        # list (cross-shard identity by design) but is refused if it leaks in.
        seeds = getattr(a, "machinery_seeds", None)
        if not seeds:
            raise RuntimeError(f"{path}: artifact carries no machinery_seeds — re-run the shard")
        if len(seeds) != a.n_replicates:
            raise RuntimeError(
                f"{path}: {len(seeds)} machinery seeds for {a.n_replicates} replicates"
            )
        if INVARIANCE_REP_SEED in seeds:
            raise RuntimeError(
                f"{path}: the invariance machinery seed {INVARIANCE_REP_SEED} appears among "
                "exchangeable replicates"
            )
        overlap = seen_machinery.intersection(seeds)
        if overlap or len(set(seeds)) != len(seeds):
            raise RuntimeError(
                f"{path}: machinery-seed overlap detected "
                f"({sorted(overlap) if overlap else 'duplicate within shard'}) — "
                "replicates would share stochastic streams"
            )
        seen_machinery.update(seeds)
        pooled.n_replicates += a.n_replicates
        pooled.max_armblock_pass_counts.extend(a.max_armblock_pass_counts)
        pooled.pooled_per_event_deltas.extend(a.pooled_per_event_deltas)
        pooled.gated_slots += a.gated_slots
        pooled.expected_slots += a.expected_slots
        pooled.gated_per_replicate.extend(a.gated_per_replicate)
        pooled.machinery_seeds.extend(seeds)
        pooled.inv_symmetric_passes += a.inv_symmetric_passes
        pooled.replicates_with_gate_pass += a.replicates_with_gate_pass
        pooled.slot_level_passes += a.slot_level_passes
    if pooled is None:
        raise RuntimeError("no artifacts found")
    if n_shards is None or pooled.geometry_sha256 is None:  # unreachable; -O-safe (#1792)
        raise RuntimeError("pooling invariant violated: n_shards/geometry unset after loop")
    # complete shard set EXACTLY 0..n_shards-1 (#1782 F4 / #1792 panel): a
    # pool missing a crashed shard is a different distribution than the one
    # pre-registered, and a surplus index means the set was never coherent
    if seen_shards != set(range(n_shards)):
        missing = sorted(set(range(n_shards)) - seen_shards)
        surplus = sorted(seen_shards - set(range(n_shards)))
        raise RuntimeError(
            f"incoherent shard set for n_shards={n_shards}: missing {missing}, surplus {surplus}"
        )
    if pooled.n_replicates != expected_total_reps:
        raise RuntimeError(
            f"pooled n_replicates {pooled.n_replicates} != expected {expected_total_reps} — "
            "a partial pool must not calibrate the canary"
        )
    # exposure floors shared with the suite verdict (#1782 F5/F6/F13): a
    # starved null distribution must not calibrate the canary's thresholds
    starved = exposure_floor_failure(pooled, cfg)
    if starved is not None:
        raise RuntimeError(f"{starved} — null artifact refused")
    # pooled prevalence record (#1782 item 11) — recomputed from raw counts
    if pooled.gated_slots > 0:
        pooled.gated_pass_rate = pooled.slot_level_passes / pooled.gated_slots
        pooled.gated_pass_rate_lb95 = cp_lower_bound(pooled.slot_level_passes, pooled.gated_slots)
    print(
        f"pooled: {pooled.n_replicates} replicates over {n_shards} shards, "
        f"{len(pooled.max_armblock_pass_counts)} max-counts, "
        f"{len(pooled.pooled_per_event_deltas)} per-event deltas, "
        f"geometry {pooled.geometry_sha256[:12]}…"
    )
    if not pooled.pooled_per_event_deltas:
        raise RuntimeError("VACUOUS null artifact — no gated evidence; canary refuses to run")
    return pooled


# Run-3 durable instrument records (amendment 2026-08-20 §4.1/§5): the
# per-slot ledger doubles as the checkpoint — a crashed or slept-through run
# relaunches with the same command and resumes, never re-drawing a
# committed slot — and the verdict JSON is the BINDING record (stdout is
# advisory display).
_LEDGER_PATH = Path("data/research/rsi_run3/canary_run3_slots.jsonl")
_VERDICT_PATH = Path("data/research/rsi_run3/canary_run3_verdict.json")
_AMENDMENT_PATH = Path("docs/preregistration/2026-08-20-run3-canary-instrument-amendment.md")

# Pacing constants, bound by the amendment: rate_limit sleeps to the printed
# reset (capped at the policy default), overloaded takes the backoff ladder,
# and a slot only ERRORs after 5 attempts.
_CANARY_THROTTLE = ThrottlePolicy(max_attempts=5)
_CANARY_MODEL = "claude-sonnet-5"  # threaded into BOTH the generator and provenance


def _best_effort_claude_version() -> str:
    try:
        from sibyl.learning.claude_print_invoker import claude_subprocess_env

        out = subprocess.run(
            ["claude", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=claude_subprocess_env(),
        )
        return (out.stdout or out.stderr or "").strip()[:80] or "unknown"
    except (OSError, subprocess.TimeoutExpired, ImportError):
        return "unknown"


def _best_effort_git_sha() -> str:
    try:
        from sibyl.build import build_sha

        return build_sha() or "unknown"
    except Exception:  # noqa: BLE001 — provenance is best-effort, never a crash
        return "unknown"


def _best_effort_file_sha(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unknown"


def main() -> None:
    sys.path.insert(0, "scripts")
    from rsi_build_geometry import load_geometry

    paths = sys.argv[1:] or sorted(
        glob.glob("data/research/rsi_run3/rsi_canary_null_*.artifact.pkl")
    )
    try:
        _run(paths, load_geometry)
    except InstrumentRefusal as exc:
        # NOT a criteria HALT: the instrument could not measure. The refusal
        # composition is already persisted; block 1 does not open; the
        # amendment's attempt ledger gets an entry before any relaunch.
        print(f"HALT-CLASS REFUSAL: instrument — {exc}")
        sys.exit(2)
    except RuntimeError as exc:
        print(f"HALT-CLASS REFUSAL: {exc}")
        sys.exit(2)


def _refusal_latch() -> None:
    """Amendment §5 re-attempt procedure: a relaunch over a refused attempt's
    verdict JSON must not silently resume the poisoned ledger — that would
    re-refuse in seconds, burn one of the 3 capped attempts, and OVERWRITE
    the filed refusal record. Exit 3 (distinct from refusal's 2) until the
    operator archives ledger+verdict to attempt-suffixed names and appends
    the repair note to the amendment's attempt ledger."""
    if not _VERDICT_PATH.exists():
        return
    try:
        doc = json.loads(_VERDICT_PATH.read_text())
    except (OSError, ValueError):
        doc = {"refused": True}  # unreadable = treat as a standing refusal record
    if doc.get("refused"):
        print(
            "PRIOR ATTEMPT'S REFUSAL RECORD PRESENT: archive "
            f"{_VERDICT_PATH} and {_LEDGER_PATH} to attempt-suffixed names and "
            "append the repair note to the amendment's attempt ledger before "
            "relaunching (cap of 3; set SIBYL_RSI_CANARY_ATTEMPT to the new "
            "attempt number)."
        )
        sys.exit(3)


def _preflight_ledger_dir() -> None:
    """Fail in 0 LLM calls, not 640: prove the ledger directory is writable
    and readable before any slot runs (amendment §4.1 — an instrument that
    cannot produce its record refuses up front)."""
    probe = _LEDGER_PATH.parent / ".canary_ledger_probe"
    try:
        _LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("probe")
        assert probe.read_text() == "probe"
        probe.unlink()
    except (OSError, AssertionError) as exc:
        raise InstrumentRefusal(f"ledger directory preflight failed: {exc}") from exc


def _run(paths: list[str], load_geometry) -> None:
    _refusal_latch()
    _preflight_ledger_dir()
    batch, geom = load_geometry(DEFAULT_GEOMETRY_PATH)
    cfg = ExperimentConfig()
    artifact = pool_artifacts(paths, cfg)
    # #1782 F12: the canary must run on the SAME geometry bytes the null
    # shards calibrated on — re-hash the file at canary time and refuse drift.
    actual_sha = file_sha256(DEFAULT_GEOMETRY_PATH)
    if artifact.geometry_sha256 != actual_sha:
        raise RuntimeError(
            f"geometry hash mismatch: null artifacts were calibrated on "
            f"{artifact.geometry_sha256}, but {DEFAULT_GEOMETRY_PATH} now hashes to {actual_sha} — "
            "the geometry changed since calibration; re-run the null shards"
        )

    def make_generator(pair_id: int, physical_index: int) -> LlmDensityGenerator:
        # one instance per PHYSICAL trajectory — never shared (harness R1)
        del pair_id, physical_index  # identity is positional; generators are stateless here
        return LlmDensityGenerator(
            geom,
            model=_CANARY_MODEL,
            feedback_window=cfg.feedback_window,
            throttle_policy=_CANARY_THROTTLE,
        )

    from sibyl.research.rsi_experiment.canary import REFUSAL_ERROR_FRACTION

    provenance = {
        "geometry_sha256": artifact.geometry_sha256,
        "amendment_doc_sha256": _best_effort_file_sha(_AMENDMENT_PATH),
        "instrument_git_sha": _best_effort_git_sha(),
        "claude_version": _best_effort_claude_version(),
        "model": _CANARY_MODEL,
        "attempt": int(os.environ.get("SIBYL_RSI_CANARY_ATTEMPT", "1")),
        "cli_timeout_s": float(os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT", "120")),
        "refusal_error_fraction": REFUSAL_ERROR_FRACTION,
        "throttle_policy": {
            "max_attempts": _CANARY_THROTTLE.max_attempts,
            "reset_sleep_cap_s": _CANARY_THROTTLE.reset_sleep_cap_s,
        },
        "started_at": datetime.now(UTC).isoformat(),
    }
    # exit codes: 0 = canary clean; 2 = halt-class (criterion failure,
    # instrument REFUSAL, vacuous/starved artifact, provenance refusal);
    # 1 = infrastructure error.
    verdict = run_canary(
        batch,
        make_generator,
        artifact=artifact,
        config=cfg,
        ledger=SlotLedger(_LEDGER_PATH),
        verdict_path=_VERDICT_PATH,
        provenance=provenance,
    )
    print("CANARY VERDICT:")
    print(f"  {verdict.reason}")
    print(f"  PASSED: {verdict.passed}")
    if verdict.halts:
        print("  >>> HALT: the experiment does NOT proceed to block 1; amendment required.")
        sys.exit(2)
    print("  >>> canary clean — block 1 may be scheduled once the frozen look opens (2026-08-19).")


if __name__ == "__main__":
    main()
