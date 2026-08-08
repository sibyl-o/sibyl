"""The two-arm block loop: slots → proposals → eligibility → gate → feedback.

One function runs every phase of the experiment; only the generator pair and
the event batches differ. The information partition (A1-12) is structural:
the FROZEN arm's generator is called with an empty feedback list, always; the
ADAPTIVE arm receives ONLY its own verdict-class strings. Nothing else exists
to leak — deltas, CIs, leg values, and the other arm's history are not
parameters of any call the generator can see.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sibyl.research.rsi_experiment.gate import FrozenGate, VerdictClass
from sibyl.research.rsi_experiment.generators import InvalidArtifact, RsiGenerator
from sibyl.research.rsi_experiment.state import (
    Arm,
    BlockResult,
    ExperimentConfig,
    ProposalSlot,
    SlotRecord,
    SlotStatus,
)
from sibyl.research.rsi_power import sign_flip_p


@dataclass
class PairState:
    """One trajectory pair: two generators, two private feedback histories."""

    pair_id: int
    adaptive: RsiGenerator
    frozen: RsiGenerator
    feedback_a: list[str] = field(default_factory=list)  # verdict classes ONLY
    blocks: list[BlockResult] = field(default_factory=list)

    def generator(self, arm: Arm) -> RsiGenerator:
        return self.adaptive if arm is Arm.ADAPTIVE else self.frozen

    def feedback(self, arm: Arm) -> list[str]:
        # A1-12: F is arm-blind and feedback-blind — empty, forever.
        return self.feedback_a if arm is Arm.ADAPTIVE else []


def run_block(
    pair: PairState,
    block_no: int,
    gate: FrozenGate,
    config: ExperimentConfig,
    *,
    shared_stream: bool = False,
) -> dict[Arm, BlockResult]:
    """Run one block for one pair: both arms, same event window, ITT slots.

    ``shared_stream=True`` is the invariance replicate: both arms' generators
    receive the IDENTICAL seed per slot index, so per-pair deltas must be
    exactly zero — a promotion under it is a harness bug (the caller halts).
    """
    results: dict[Arm, BlockResult] = {}
    for arm in (Arm.ADAPTIVE, Arm.FROZEN):
        result = BlockResult(pair.pair_id, arm, block_no)
        for s in range(config.slots_per_block):
            slot = ProposalSlot(pair.pair_id, arm, block_no, s)
            record = SlotRecord(slot)
            result.records.append(record)  # ITT: in the denominator BEFORE generation
            seed_slot = (
                ProposalSlot(pair.pair_id, Arm.ADAPTIVE, block_no, s) if shared_stream else slot
            )
            seed = config.slot_seed(seed_slot)
            try:
                proposal = pair.generator(arm).propose(seed, pair.feedback(arm))
            except InvalidArtifact as exc:
                record.finalize(SlotStatus.INVALID_ARTIFACT, detail=str(exc))
                _feed(pair, arm, VerdictClass.INELIGIBLE)
                continue
            except Exception as exc:  # noqa: BLE001 — an erroring generator is a non-pass, not a crash
                record.finalize(SlotStatus.ERROR, detail=f"{type(exc).__name__}: {exc}")
                _feed(pair, arm, VerdictClass.INELIGIBLE)
                continue
            if proposal is None:
                record.finalize(SlotStatus.ABSTAINED)
                _feed(pair, arm, VerdictClass.INELIGIBLE)
                continue
            record.proposal_taxonomy = proposal.taxonomy
            if gate.identity_violation(proposal.ladders):
                record.finalize(SlotStatus.INELIGIBLE_IDENTITY)
                _feed(pair, arm, VerdictClass.INELIGIBLE)
                continue
            if gate.tail_floor_violation(proposal.ladders):
                record.finalize(SlotStatus.INELIGIBLE_TAIL_FLOOR)
                _feed(pair, arm, VerdictClass.INELIGIBLE)
                continue
            verdict = gate.evaluate(proposal.ladders, seed=seed ^ 0xA4)
            record.min_leg_lb = verdict.min_leg_lb
            if verdict.passed:
                record.finalize(SlotStatus.PASS, verdict_class=verdict.verdict_class.value)
            else:
                record.finalize(SlotStatus.FAIL, verdict_class=verdict.verdict_class.value)
            _feed(pair, arm, verdict.verdict_class)
        results[arm] = result
        pair.blocks.append(result)
    return results


def _feed(pair: PairState, arm: Arm, verdict: VerdictClass) -> None:
    """Verdict-class-only feedback, to the adaptive arm's OWN history only."""
    if arm is Arm.ADAPTIVE:
        pair.feedback_a.append(verdict.value)


# ---------------- the pre-registered trend statistic -------------------------


def _ols_slope(y: list[float]) -> float:
    n = len(y)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2.0
    mean_y = sum(y) / n
    num = sum((i - mean_x) * (v - mean_y) for i, v in enumerate(y))
    den = sum((i - mean_x) ** 2 for i in range(n))
    return num / den if den else 0.0


@dataclass(frozen=True)
class TrendVerdict:
    """The IUT at one look: dominance AND a-rises, both sign-flip exact."""

    p_dominance: float
    p_a_rises: float
    per_pair_delta: list[float]

    def significant(self, *, alpha: float) -> bool:
        return self.p_dominance <= alpha and self.p_a_rises <= alpha


def trend_statistic(pairs: list[PairState]) -> TrendVerdict:
    """Per-pair difference in block-trend slopes of ITT pass fractions,
    tested by sign-flip randomization over pairs (rsi_power lineage — the
    unit is the PAIR, the thing the treatment was assigned to)."""
    deltas: list[float] = []
    a_slopes: list[float] = []
    for pair in pairs:
        a_series = [b.pass_fraction for b in pair.blocks if b.arm is Arm.ADAPTIVE]
        f_series = [b.pass_fraction for b in pair.blocks if b.arm is Arm.FROZEN]
        slope_a = _ols_slope(a_series)
        deltas.append(slope_a - _ols_slope(f_series))
        a_slopes.append(slope_a)
    return TrendVerdict(
        p_dominance=sign_flip_p(deltas),
        p_a_rises=sign_flip_p(a_slopes),
        per_pair_delta=deltas,
    )
