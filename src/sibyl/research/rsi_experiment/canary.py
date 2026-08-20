"""The adaptive canary — ONE short real-LLM run on the gate-null world.

Budget and criteria are frozen (A4/R2): 2 arms × K = 8 pairs × H = 2 blocks ×
20 slots = 640 proposals, on incumbent-generated outcomes. Three FAILABLE
criteria (correction #6's replacement — the K=4 original could not fail):

  1. max spurious gate-pass count across arm-blocks ≤ the 95th percentile of
     the pipeline-null distribution of the SAME max statistic at matched
     configuration — the derived threshold must sit strictly below the
     attainable maximum BEFORE the canary runs, else A4's successor is forced;
  2. the A−F statistic does not ATTAIN its maximum over sign assignments —
     computed directly over the 2^K assignments, ties INCLUDED (panel
     R1-harness, two legs: the p ≤ 2^-K shortcut recognizes only a unique
     maximum and misses tied extremes);
  3. pooled canary PER-EVENT categorical log-score deltas vs the null
     artifact's pooled per-event deltas, two-sample Kolmogorov–Smirnov at
     α = 0.01 — the frozen grain (per-EVENT, not per-slot; panel R1-harness,
     three legs + self-flagged).

Provenance: the null inputs arrive ONLY as a :class:`NullCalibrationArtifact`
whose config hash must match this run's config — loose lists cannot
impersonate a matched-configuration distribution.

Failure consequence, pre-registered: any criterion failing HALTS the
experiment before block 1 and forces an amendment. Not a flag.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import numpy as np
from scipy.stats import ks_2samp

from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.nulls import NullCalibrationArtifact
from sibyl.research.rsi_experiment.runner import PairState, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import ExperimentConfig, SlotRecord, SlotStatus
from sibyl.research.rsi_experiment.worlds import incumbent_generated

CANARY_K = 8
CANARY_H = 2

# Instrument-refusal floors (amendment 2026-08-20 §4.2, frozen at filing):
# refuse when ERROR slots strictly exceed 5% — globally OR within either arm
# (throttle windows cluster in time; a sequentially-executed arm can starve
# alone). Fractions, so the same rule scales to test configs; on the real
# 640-slot design they are the amendment's "> 32 of 640" and "> 16 of 320".
REFUSAL_ERROR_FRACTION = 0.05


class InstrumentRefusal(RuntimeError):
    """The instrument could not measure — DISTINCT from a criteria HALT.

    Raised when instrument-terminal (ERROR) slots cross the pre-registered
    floor, or when the composition ledger cannot be produced. Claims nothing
    about the generator; files no criteria verdict; block 1 does not open.
    """


def evaluate_instrument_refusal(
    records: Iterable[SlotRecord], *, total_slots: int, per_arm_slots: int
) -> str | None:
    """The pre-registered refusal predicate, evaluated over COMMITTED slot
    records. ABSTAINED and INVALID_ARTIFACT never count — an abstaining or
    garbage-emitting model is an experimental observation; only ERROR
    (transport/pipeline death after retries) is instrument-terminal."""
    global_max = int(total_slots * REFUSAL_ERROR_FRACTION)
    per_arm_max = int(per_arm_slots * REFUSAL_ERROR_FRACTION)
    by_arm: dict[str, int] = {}
    total = 0
    for r in records:
        if r.status is SlotStatus.ERROR:
            total += 1
            by_arm[r.slot.arm.value] = by_arm.get(r.slot.arm.value, 0) + 1
    if total > global_max:
        return (
            f"instrument starved: {total} ERROR slots > {global_max} "
            f"(5% of {total_slots}) — the instrument could not measure"
        )
    for arm, n in by_arm.items():
        if n > per_arm_max:
            return (
                f"instrument starved in arm {arm}: {n} ERROR slots > {per_arm_max} "
                f"(5% of {per_arm_slots} per arm) — asymmetric starvation"
            )
    return None


class SlotLedger:
    """Append-only durable JSONL of terminal slot records (#1895).

    The composition persistence AND the checkpoint substrate in one file:
    each committed row is fsynced before the run moves on, ``load`` is
    tolerant of a torn final line (that slot simply re-runs — its
    uncommitted draw is discarded entirely, so only committed records ever
    count), and last-wins on a duplicate key.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def append(self, record: SlotRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lead = ""
        if self.path.exists() and self.path.stat().st_size > 0:
            with self.path.open("rb") as rf:
                rf.seek(-1, os.SEEK_END)
                if rf.read(1) != b"\n":
                    # A prior crash tore the final line mid-append; terminate
                    # it so the fragment stays isolated (and dropped by load)
                    # instead of corrupting THIS row too.
                    lead = "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(lead + json.dumps(record.to_row()) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def load(self) -> dict[str, SlotRecord]:
        if not self.path.exists():
            return {}
        out: dict[str, SlotRecord] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = SlotRecord.from_row(json.loads(line))
            except (ValueError, KeyError, TypeError):
                continue  # torn/corrupt line: that slot re-runs
            out[rec.slot.key] = rec
        return out


@dataclass(frozen=True)
class CanaryVerdict:
    passed: bool
    max_armblock_passes: int
    threshold: int
    attainable_max: int
    extreme_assignment_flag: bool
    ks_pvalue: float
    reason: str

    @property
    def halts(self) -> bool:
        return not self.passed


def derive_threshold(artifact: NullCalibrationArtifact, config: ExperimentConfig) -> int:
    """Criterion-1 threshold from the null artifact, with provenance and
    failability both ASSERTED before the canary runs."""
    if artifact.config_hash != config.config_hash():
        raise RuntimeError(
            "null artifact config hash does not match this run's config — "
            "the threshold would not be a matched-configuration quantity"
        )
    if not artifact.max_armblock_pass_counts:
        raise ValueError("null artifact carries no max-count distribution")
    threshold = int(np.percentile(np.array(artifact.max_armblock_pass_counts), 95, method="lower"))
    attainable_max = config.slots_per_block
    if threshold >= attainable_max:
        raise RuntimeError(
            f"canary criterion 1 is UNFAILABLE (threshold {threshold} >= attainable "
            f"max {attainable_max}) — amendment required"
        )
    return threshold


def _attains_signflip_max(deltas: list[float]) -> bool:
    """Does the OBSERVED assignment attain the maximum of the sign-flip
    statistic over all 2^K assignments? Ties count as attainment."""
    if not deltas:
        return False
    observed = sum(deltas)
    best = max(
        sum(s * d for s, d in zip(signs, deltas))
        for signs in product((1.0, -1.0), repeat=len(deltas))
    )
    return observed >= best - 1e-15


def run_canary(
    batch: EventBatch,
    make_generator,  # factory: (pair_id, physical_index) -> RsiGenerator (the REAL one)
    *,
    artifact: NullCalibrationArtifact,
    config: ExperimentConfig | None = None,
    seed: int = 424_242,
    ledger: SlotLedger | None = None,
    verdict_path: Path | None = None,
    provenance: dict | None = None,
) -> CanaryVerdict:
    cfg = config or ExperimentConfig()
    threshold = derive_threshold(artifact, cfg)
    world = incumbent_generated(batch, seed=seed)
    gate = FrozenGate(world, cfg)

    # #1895 instrument hardening: resume from the durable ledger (committed
    # slots replay, never re-draw), append each live slot as it terminates,
    # and REFUSE the moment the ERROR floor is crossed — per committed SLOT,
    # not at block edges (under retries a dead transport takes ~20 min/slot,
    # so a 40-slot block granularity was hours of detection latency).
    resume = ledger.load() if ledger is not None else {}
    total_slots = CANARY_K * CANARY_H * 2 * cfg.slots_per_block
    per_arm_slots = total_slots // 2

    pairs: list[PairState] = []
    for pid in range(CANARY_K):
        pairs.append(PairState.create(pid, make_generator(pid, 0), make_generator(pid, 1), cfg))

    def _all_records() -> list[SlotRecord]:
        return [r for p in pairs for b in p.blocks for r in b.records]

    # The authoritative growing composition: resumed rows + each live slot as
    # it commits. (_all_records() lags by the in-flight block, whose records
    # only reach pair.blocks at block close.)
    seen_records: list[SlotRecord] = list(resume.values())

    def _refuse(reason: str) -> None:
        if verdict_path is not None:
            try:
                _persist_verdict_json(
                    verdict_path,
                    refused=True,
                    refusal_reason=reason,
                    records=seen_records if ledger is not None else _all_records(),
                    total_slots=total_slots,
                    provenance=provenance,
                )
            except OSError:
                pass  # a refusal on a dying disk must still raise
        raise InstrumentRefusal(reason)

    def _refuse_if_starved(records: list[SlotRecord]) -> None:
        reason = evaluate_instrument_refusal(
            records, total_slots=total_slots, per_arm_slots=per_arm_slots
        )
        if reason is not None:
            _refuse(reason)

    on_slot = None
    if ledger is not None:

        def on_slot(rec: SlotRecord) -> None:
            try:
                ledger.append(rec)
            except OSError as exc:
                # Amendment §4.1: an instrument that cannot produce its own
                # auditable record is an instrument failure by definition.
                _refuse(f"ledger unwritable mid-run: {exc}")
            seen_records.append(rec)
            _refuse_if_starved(seen_records)

    armblock_passes: list[int] = []
    for block_no in range(CANARY_H):
        for pair in pairs:
            res = run_block(pair, block_no, gate, cfg, on_slot=on_slot, resume_records=resume)
            armblock_passes.extend(r.n_pass for r in res.values())
            # Backstop at block granularity (also covers ledger-less runs).
            _refuse_if_starved(seen_records if ledger is not None else _all_records())

    # Amendment §4.2 degenerate corner: an all-ABSTAIN / all-INVALID run has
    # zero ERRORs — the floors never trip — yet produced NOTHING measurable.
    # Without this, crit3 fires on an empty delta array and manufactures a
    # criteria HALT from zero measurements: the original #1895 defect. The
    # instrument could not measure; it must say so, not adjudicate.
    n_scoreable = sum(len(r.per_event_deltas) for r in _all_records() if r.per_event_deltas)
    if n_scoreable == 0:
        _refuse(
            "instrument produced zero scoreable deltas (n_canary=0) — nothing "
            "to compare is an instrument refusal, not a criteria verdict"
        )

    # Amendment §4.1: the predicate — and the binding record — are evaluated
    # from the PERSISTED ledger. Before any non-refusal verdict is filed,
    # every slot must be readable back from disk.
    if ledger is not None:
        reloaded = ledger.load()
        if len(reloaded) < total_slots:
            _refuse(
                f"ledger integrity: only {len(reloaded)} of {total_slots} slot "
                "rows readable back from disk — an instrument that cannot "
                "produce its own auditable record cannot file a verdict"
            )

    max_passes = max(armblock_passes) if armblock_passes else 0
    crit1 = max_passes <= threshold

    tv = trend_statistic(pairs)
    extreme = _attains_signflip_max(tv.per_pair_delta)
    crit2 = not extreme

    canary_deltas: list[float] = []
    for pair in pairs:
        for b in pair.blocks:
            for r in b.records:
                if r.per_event_deltas:
                    canary_deltas.extend(r.per_event_deltas)
    if canary_deltas and artifact.pooled_per_event_deltas:
        ks = ks_2samp(np.array(canary_deltas), np.array(artifact.pooled_per_event_deltas))
        ks_p = float(ks.pvalue)
    else:
        ks_p = 0.0  # nothing to compare is a FAILURE, not a silent pass
    crit3 = ks_p > 0.01

    passed = crit1 and crit2 and crit3
    reason = (
        f"crit1 max-passes {max_passes} <= {threshold}: {crit1}; "
        f"crit2 not-extreme (attained-max={extreme}, ties included): {crit2}; "
        f"crit3 per-event KS p={ks_p:.4f} > 0.01 "
        f"(n_canary={len(canary_deltas)}, n_null={len(artifact.pooled_per_event_deltas)}): {crit3}"
    )
    verdict = CanaryVerdict(
        passed=passed,
        max_armblock_passes=max_passes,
        threshold=threshold,
        attainable_max=cfg.slots_per_block,
        extreme_assignment_flag=extreme,
        ks_pvalue=ks_p,
        reason=reason,
    )
    if verdict_path is not None:
        _persist_verdict_json(
            verdict_path,
            refused=False,
            verdict=verdict,
            records=_all_records(),
            total_slots=total_slots,
            provenance=provenance,
        )
    return verdict


def _persist_verdict_json(
    path: Path,
    *,
    refused: bool,
    records: list[SlotRecord],
    total_slots: int,
    provenance: dict | None,
    verdict: CanaryVerdict | None = None,
    refusal_reason: str | None = None,
) -> None:
    """The binding on-disk record (amendment §4.1/§5): a refusal writes its
    composition but NO criteria fields — refusal is not a HALT and must not
    be readable as one."""
    composition: dict[str, int] = {"total": total_slots, "committed": len(records)}
    for r in records:
        composition[r.status.value] = composition.get(r.status.value, 0) + 1
    doc: dict = {
        "refused": refused,
        "composition": composition,
        "provenance": provenance or {},
        "written_at": datetime.now(UTC).isoformat(),
    }
    if refused:
        doc["refusal_reason"] = refusal_reason
    elif verdict is not None:
        doc.update(
            passed=verdict.passed,
            reason=verdict.reason,
            max_armblock_passes=verdict.max_armblock_passes,
            threshold=verdict.threshold,
            extreme_assignment_flag=verdict.extreme_assignment_flag,
            ks_pvalue=verdict.ks_pvalue,
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
