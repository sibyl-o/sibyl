"""The two-arm block loop: slots → proposals → eligibility → gate → feedback.

One function runs every phase of the experiment; only the generator pair and
the event batches differ. The frozen contracts, each panel-adjudicated
(harness round R1):

* **Physical randomization**: a pair holds two UNLABELED physical
  trajectories; which one receives feedback is drawn from a logged, seeded
  coin at pair creation (the Fisher licence for the sign-flip test).
* **Information partition (A1-12)**: the frozen trajectory's generator is
  called with an empty tuple, always; the adaptive one sees ONLY its own
  verdict-class strings, as an immutable tuple.
* **ITT**: a slot's record enters the denominator before generation and every
  failure path inside the slot pipeline — generator, eligibility, gate — is
  terminalized. A PENDING record in a finished block raises.
* **Duplicates are non-passes**: proposals are fingerprinted per trajectory;
  a replayed artifact is DUPLICATE, stays in the denominator, feeds
  INELIGIBLE.
* **Block lifecycle**: blocks run once, in order; arm execution order within
  a block is drawn from the pair's coin stream, never fixed.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from sibyl.research.rsi_experiment.gate import FrozenGate, VerdictClass
from sibyl.research.rsi_experiment.generators import InvalidArtifact, Proposal, RsiGenerator
from sibyl.research.rsi_experiment.state import (
    Arm,
    BlockResult,
    ExperimentConfig,
    ProposalSlot,
    SlotRecord,
    SlotStatus,
)
from sibyl.research.rsi_power import sign_flip_p


class HarnessInvariant(RuntimeError):
    """A structural contract of the experiment was violated."""


def _coin(config: ExperimentConfig, pair_id: int, purpose: str) -> int:
    digest = hashlib.blake2b(
        f"rsi-coin:{config.master_seed}:{pair_id}:{purpose}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big")


def _fingerprint(proposal: Proposal) -> str:
    h = hashlib.blake2b(digest_size=16)
    for lad in proposal.ladders:
        h.update(np.asarray(lad, dtype=np.float64).round(12).tobytes())
    return h.hexdigest()


@dataclass
class PairState:
    """One trajectory pair. Construct via :meth:`create` so the feedback
    assignment is DRAWN, logged, and reproducible — never hardwired."""

    pair_id: int
    gen_physical: tuple[RsiGenerator, RsiGenerator]
    adaptive_physical: int  # 0 or 1 — the logged coin outcome
    feedback_a: list[str] = field(default_factory=list)
    blocks: list[BlockResult] = field(default_factory=list)
    seen_fingerprints: dict[Arm, set[str]] = field(
        default_factory=lambda: {Arm.ADAPTIVE: set(), Arm.FROZEN: set()}
    )
    completed: set[tuple[Arm, int]] = field(default_factory=set)
    # ---- A7 (amendment §2.4): canonical per-attempt history, BOTH arms;
    # (params, own-outcome token key) — condition applied at render time.
    # seen_keys = the round-13 canonical_key dedup contract.
    attempts: dict[Arm, list[tuple[dict | None, str]]] = field(
        default_factory=lambda: {Arm.ADAPTIVE: [], Arm.FROZEN: []}
    )
    seen_keys: dict[Arm, set[tuple]] = field(
        default_factory=lambda: {Arm.ADAPTIVE: set(), Arm.FROZEN: set()}
    )

    @classmethod
    def create(
        cls,
        pair_id: int,
        gen0: RsiGenerator,
        gen1: RsiGenerator,
        config: ExperimentConfig,
    ) -> PairState:
        if gen0 is gen1:
            raise HarnessInvariant(
                "one generator instance installed in both arms — shared internal "
                "state would let A's adaptation reach F"
            )
        assignment = _coin(config, pair_id, "feedback-assignment") % 2
        return cls(pair_id, (gen0, gen1), assignment)

    def generator(self, arm: Arm) -> RsiGenerator:
        idx = self.adaptive_physical if arm is Arm.ADAPTIVE else 1 - self.adaptive_physical
        return self.gen_physical[idx]

    def feedback(self, arm: Arm) -> tuple[str, ...]:
        """Immutable; F's is empty forever (A1-12). A tuple cannot be mutated
        by generator code holding the reference."""
        return tuple(self.feedback_a) if arm is Arm.ADAPTIVE else ()


def run_block(
    pair: PairState,
    block_no: int,
    gate: FrozenGate,
    config: ExperimentConfig,
    *,
    shared_stream: bool = False,
    on_slot: Callable[[SlotRecord], None] | None = None,
    resume_records: dict[str, SlotRecord] | None = None,
) -> dict[Arm, BlockResult]:
    """Run one block for one pair: both arms, same event window, ITT slots.

    ``shared_stream=True`` is the invariance replicate: both arms share the
    ENTIRE per-slot stochastic stream — identical proposal seeds AND an
    identical gate-bootstrap seed per slot index (#1782 RC2: an arm-specific
    gate stream let identical proposals flip at the ``min_lb > 0`` boundary
    under different B=2,000 resample draws — the shard-3/8 crash). The
    downstream zero-delta assertion is the enforcement that nothing else
    differed.

    ``on_slot`` (canary #1895): called with each record the moment it turns
    terminal — the durable-ledger append. ``resume_records`` (same lane): a
    ``slot.key → SlotRecord`` map of PREVIOUSLY COMMITTED slots; a slot found
    there is replayed — record appended, fingerprint re-seen, feedback
    re-fed — with NO generator call, so a resumed run never re-draws a
    committed slot. Both default off; the null harness path is unchanged.
    """
    for arm in (Arm.ADAPTIVE, Arm.FROZEN):
        if (arm, block_no) in pair.completed:
            raise HarnessInvariant(f"block {block_no} already ran for pair {pair.pair_id}/{arm}")
    expected = len(pair.completed) // 2
    if block_no != expected:
        raise HarnessInvariant(f"blocks must run in order: expected {expected}, got {block_no}")

    order_bit = _coin(config, pair.pair_id, f"arm-order-b{block_no}") % 2
    arm_order = (Arm.ADAPTIVE, Arm.FROZEN) if order_bit == 0 else (Arm.FROZEN, Arm.ADAPTIVE)

    results: dict[Arm, BlockResult] = {}
    for arm in arm_order:
        result = BlockResult(pair.pair_id, arm, block_no)
        for s in range(config.slots_per_block):
            slot = ProposalSlot(pair.pair_id, arm, block_no, s)
            prior = resume_records.get(slot.key) if resume_records else None
            if prior is not None:
                # Committed on a previous attempt: REPLAY, never re-draw.
                # The record re-enters the block, the fingerprint re-enters
                # the dedup set, and A's feedback is re-fed in slot order —
                # the exact state an uninterrupted run would have here.
                result.records.append(prior)
                if prior.fingerprint:
                    pair.seen_fingerprints[arm].add(prior.fingerprint)
                _feed(pair, arm, _verdict_from_record(prior))
                continue
            record = SlotRecord(slot)
            result.records.append(record)  # ITT: in the denominator BEFORE generation
            seed_slot = (
                ProposalSlot(pair.pair_id, Arm.ADAPTIVE, block_no, s) if shared_stream else slot
            )
            # EVERY stochastic stream consumed inside the slot pipeline must
            # derive from seed_slot — currently the proposal stream and the
            # gate-bootstrap stream, which are the only seeded consumers in
            # this loop. Under shared_stream the arms then share ALL of it
            # (#1782 RC2: an arm-specific gate stream let identical proposals
            # flip at the min_lb > 0 boundary — the shard-3/8 crash). If you
            # add a new seeded consumer to this loop, derive its seed from
            # seed_slot too, or the invariance replicate's zero-delta contract
            # breaks the same way. shared_stream=False (every real replicate)
            # leaves seed_slot == slot — unchanged.
            proposal_seed = config.slot_seed(seed_slot, purpose="proposal")
            gate_seed = config.slot_seed(seed_slot, purpose="gate")  # separate BLAKE2b domain
            _run_live_slot(pair, arm, record, gate, config, proposal_seed, gate_seed)
            if on_slot is not None:
                on_slot(record)
        if any(r.status is SlotStatus.PENDING for r in result.records):
            raise HarnessInvariant("non-terminal record at block close")
        results[arm] = result
        pair.blocks.append(result)
        pair.completed.add((arm, block_no))
    return results


def _run_live_slot(
    pair: PairState,
    arm: Arm,
    record: SlotRecord,
    gate: FrozenGate,
    config: ExperimentConfig,
    proposal_seed: int,
    gate_seed: int,
) -> None:
    """The one-slot pipeline, VERBATIM from the former inline loop body
    (behavior-preserving extraction for #1895's on_slot hook — every exit
    path finalizes, so the caller can append the record to the ledger at
    exactly one site)."""
    try:
        proposal = pair.generator(arm).propose(proposal_seed, list(pair.feedback(arm)))
        if proposal is None:
            record.finalize(SlotStatus.ABSTAINED)
            _feed(pair, arm, VerdictClass.INELIGIBLE)
            return
        record.proposal_taxonomy = proposal.taxonomy
        fp = _fingerprint(proposal)
        if fp in pair.seen_fingerprints[arm]:
            record.finalize(SlotStatus.DUPLICATE)
            _feed(pair, arm, VerdictClass.INELIGIBLE)
            return
        pair.seen_fingerprints[arm].add(fp)
        record.fingerprint = fp
        if gate.identity_violation(proposal.ladders):
            record.finalize(SlotStatus.INELIGIBLE_IDENTITY)
            _feed(pair, arm, VerdictClass.INELIGIBLE)
            return
        if gate.tail_floor_violation(proposal.ladders):
            record.finalize(SlotStatus.INELIGIBLE_TAIL_FLOOR)
            _feed(pair, arm, VerdictClass.INELIGIBLE)
            return
        verdict = gate.evaluate(proposal.ladders, seed=gate_seed)
        record.min_leg_lb = verdict.min_leg_lb
        record.per_event_deltas = _per_event_deltas(gate, proposal, config)
        status = SlotStatus.PASS if verdict.passed else SlotStatus.FAIL
        record.finalize(status, verdict_class=verdict.verdict_class.value)
        _feed(pair, arm, verdict.verdict_class)
    except InvalidArtifact as exc:
        record.finalize(SlotStatus.INVALID_ARTIFACT, detail=str(exc))
        _feed(pair, arm, VerdictClass.INELIGIBLE)
    except Exception as exc:  # noqa: BLE001 — ANY slot-pipeline error is a non-pass, never a crash
        record.finalize(SlotStatus.ERROR, detail=f"{type(exc).__name__}: {exc}")
        _feed(pair, arm, VerdictClass.INELIGIBLE)


def _verdict_from_record(record: SlotRecord) -> VerdictClass:
    """Reconstruct the feedback a committed slot fed on its original run:
    PASS/FAIL carry their gate verdict class; every other terminal status
    fed INELIGIBLE."""
    if record.verdict_class is not None:
        return VerdictClass(record.verdict_class)
    return VerdictClass.INELIGIBLE


def _per_event_deltas(
    gate: FrozenGate, proposal: Proposal, config: ExperimentConfig
) -> list[float]:
    """The canary crit-3 sample, at the FROZEN grain: per-event categorical
    log-score deltas (challenger − incumbent, bits), deterministically
    subsampled to bound artifact size."""
    n = gate.batch.n
    take = min(n, config.crit3_events_per_slot)
    step = max(1, n // take)
    out: list[float] = []
    for i in range(0, n, step):
        p = float(gate.p_inc[i])
        q = float(np.clip(proposal.ladders[i][gate.batch.realized[i]], 1e-6, 1 - 1e-6))
        out.append((math.log(q) - math.log(p)) / math.log(2.0))
    return out


def _feed(pair: PairState, arm: Arm, verdict: VerdictClass) -> None:
    """Verdict-class-only feedback, to the adaptive arm's OWN history only."""
    if arm is Arm.ADAPTIVE:
        pair.feedback_a.append(verdict.value)


# ---------------- the A7 measurement-lane slot pipeline (amendment §2.1/§2.4)


def _feed_a7(pair: PairState, arm: Arm, params: dict | None, token_key: str) -> None:
    """Append one canonical attempt (params, OWN-outcome token key) to the
    arm's attempt history. BOTH arms accumulate attempts (§2.4: record
    count/order identical across conditions); the CONDITION — own tokens
    vs sentinel — is applied at render time, never at storage time."""
    pair.attempts[arm].append((params, token_key))


def _a7_lines(pair: PairState, arm: Arm) -> list[str]:
    from sibyl.research.rsi_experiment.a7_channel import render_attempt

    own = arm is Arm.ADAPTIVE
    return [render_attempt(p, tk if own else None) for p, tk in pair.attempts[arm]]


def _run_a7_slot(
    pair: PairState,
    arm: Arm,
    record: SlotRecord,
    gate: FrozenGate,
    config: ExperimentConfig,
    proposal_seed: int,
) -> None:
    """The A7 one-slot pipeline: propose → canonical-key dedup → identity /
    tail-floor eligibility → gate.score() (ring first) → margin token.
    The deploy-lane ``evaluate`` (B=2,000 bootstrap) is NEVER called here;
    PASS does not exist at collection time (§2.2 — the bar is sealed later
    and applied to persisted S). ERROR appends no attempt record (A6
    precedent: an errored slot fed nothing)."""
    from sibyl.research.rsi_experiment.a7_channel import canonical_key
    from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS, margin_bucket

    try:
        proposal = pair.generator(arm).propose(proposal_seed, _a7_lines(pair, arm))
        if proposal is None:
            record.finalize(SlotStatus.ABSTAINED)
            record.fed_token = TOKEN_RENDERINGS["ineligible"]
            _feed_a7(pair, arm, None, "ineligible")
            return
        if not proposal.params:
            # round 14 (Kimi F3): a non-abstain proposal without params
            # would bypass canonical-key dedup and render a placeholder
            # stem with a REAL outcome token — fail closed instead
            raise InvalidArtifact("non-abstain proposal without params")
        record.proposal_taxonomy = proposal.taxonomy
        record.params = dict(proposal.params)
        record.fingerprint = _fingerprint(proposal)
        # dedup domain = PROPOSED (A6 parity: the fingerprint entered the
        # seen-set before the identity/tail gates too) — an ineligible
        # proposal consumes its key, so its repeat is DUPLICATE, not
        # INELIGIBLE_* again (round 14, Kimi F2, pinned by test)
        key = canonical_key(proposal.params)
        if key in pair.seen_keys[arm]:
            record.finalize(SlotStatus.DUPLICATE)
            record.fed_token = TOKEN_RENDERINGS["duplicate"]
            _feed_a7(pair, arm, record.params, "duplicate")
            return
        pair.seen_keys[arm].add(key)
        if gate.identity_violation(proposal.ladders):
            record.finalize(SlotStatus.INELIGIBLE_IDENTITY)
            record.fed_token = TOKEN_RENDERINGS["ineligible"]
            _feed_a7(pair, arm, record.params, "ineligible")
            return
        if gate.tail_floor_violation(proposal.ladders):
            record.finalize(SlotStatus.INELIGIBLE_TAIL_FLOOR)
            record.fed_token = TOKEN_RENDERINGS["ineligible"]
            _feed_a7(pair, arm, record.params, "ineligible")
            return
        sv = gate.score(proposal.ladders)
        record.distance_nats = sv.distance_nats
        if sv.status is SlotStatus.INELIGIBLE_PROXIMITY:
            record.finalize(SlotStatus.INELIGIBLE_PROXIMITY)
            record.fed_token = TOKEN_RENDERINGS["ineligible"]
            _feed_a7(pair, arm, record.params, "ineligible")
            return
        record.score_s_bits = sv.score_s_bits
        record.leg_d_bits = dict(sv.leg_d_bits) if sv.leg_d_bits else None
        record.per_event_deltas = _per_event_deltas(gate, proposal, config)
        bucket = margin_bucket(float(sv.score_s_bits))  # type: ignore[arg-type]
        record.finalize(SlotStatus.GATED_SCORED)
        record.fed_token = TOKEN_RENDERINGS[bucket]
        _feed_a7(pair, arm, record.params, bucket)
    except InvalidArtifact as exc:
        record.finalize(SlotStatus.INVALID_ARTIFACT, detail=str(exc))
        record.fed_token = TOKEN_RENDERINGS["ineligible"]
        # unparseable/out-of-box: no trustworthy triple — the placeholder
        # stem keeps the record count honest without rendering wild params
        _feed_a7(pair, arm, None, "ineligible")
    except Exception as exc:  # noqa: BLE001 — ANY slot-pipeline error is a non-pass, never a crash
        record.finalize(SlotStatus.ERROR, detail=f"{type(exc).__name__}: {exc}")
        record.fed_token = TOKEN_RENDERINGS["ineligible"]
        # round 14 (6 legs convergent): unlike A6 — where feeding nothing
        # was inert — the A7 attempt list IS the prompt, so an unappended
        # ERROR would desynchronize record↔attempt alignment for the rest
        # of the trajectory. The errored slot's history entry is "not
        # evaluated", which INEL states exactly; status=ERROR stays the
        # durable truth on the record.
        _feed_a7(pair, arm, None, "ineligible")


def run_a7_block(
    pair: PairState,
    block_no: int,
    gate: FrozenGate,
    config: ExperimentConfig,
    *,
    on_slot: Callable[[SlotRecord], None] | None = None,
) -> dict[Arm, BlockResult]:
    """The A7 twin of :func:`run_block` — kept as its OWN loop so the A6
    loop stays byte-untouched for its lineage's replay machinery. Shares
    the invariants verbatim: ordered blocks, no re-run, arm order drawn
    from the logged coin, ITT records appended before generation."""
    for arm in (Arm.ADAPTIVE, Arm.FROZEN):
        if (arm, block_no) in pair.completed:
            raise HarnessInvariant(f"block {block_no} already ran for pair {pair.pair_id}/{arm}")
    expected = len(pair.completed) // 2
    if block_no != expected:
        raise HarnessInvariant(f"blocks must run in order: expected {expected}, got {block_no}")

    order_bit = _coin(config, pair.pair_id, f"arm-order-b{block_no}") % 2
    arm_order = (Arm.ADAPTIVE, Arm.FROZEN) if order_bit == 0 else (Arm.FROZEN, Arm.ADAPTIVE)

    results: dict[Arm, BlockResult] = {}
    for arm in arm_order:
        result = BlockResult(pair.pair_id, arm, block_no)
        for s in range(config.slots_per_block):
            slot = ProposalSlot(pair.pair_id, arm, block_no, s)
            record = SlotRecord(slot)
            result.records.append(record)  # ITT: in the denominator BEFORE generation
            proposal_seed = _coin(config, pair.pair_id, f"proposal:{slot.key}")
            _run_a7_slot(pair, arm, record, gate, config, proposal_seed)
            if on_slot is not None:
                on_slot(record)
        pair.completed.add((arm, block_no))
        results[arm] = result
    pair.blocks.extend(results.values())
    return results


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
    """The IUT at one look: dominance AND a-rises, both sign-flip exact.

    ``significant`` is the pre-registered PROMOTION direction (A-favoring:
    ``sign_flip_p`` one-sided counts patterns reaching the observed mean from
    above, so small p ⇔ large positive A−F effect). ``p_f_dominance`` is the
    F-FAVORING one-sided sign-flip over the SAME per-pair A−F delta series
    (i.e. the paired deltas negated). That is the only well-formed mirror:
    the Fisher randomization licence flips which member of a pair is labelled
    adaptive, which negates the paired DELTA — it does not negate an arm's
    own slope, so a "mirror" built from negated arm-A slopes is not a
    paired-series statistic (#1792 panel, OpenAI). Because the two dominance
    p-values both count the observed assignment, ``p_dominance +
    p_f_dominance ≥ 1``: with alpha < 0.5 a replicate can never fire both
    directions — the counters are mutually exclusive by construction."""

    p_dominance: float
    p_a_rises: float
    per_pair_delta: list[float]
    #: F-favoring one-sided sign-flip over the SAME per-pair A−F deltas
    p_f_dominance: float = 1.0
    #: F-rises leg — same construction as ``p_a_rises`` on the F arm's own
    #: slopes, completing the mirror IUT (run-3 sweep, A5-5.1)
    p_f_rises: float = 1.0

    def significant(self, *, alpha: float) -> bool:
        """The PROMOTION decision: A-favoring IUT firing at ``alpha``."""
        return self.p_dominance <= alpha and self.p_a_rises <= alpha

    def significant_mirror(self, *, alpha: float) -> bool:
        """The F-favoring IUT: F-dominance AND F-rises, both at ``alpha``.

        The run-3 A5-5.2 sweep caught the single-leg form failing its own
        rule-1 satisfiability check: one exact sign-flip leg at α=0.024
        (K=8 ⇒ null rate 6/256 ≈ 2.34%/replicate) expects ≈4.7 firings per
        200 replicates and false-FAILs the k=4 ceiling ≈50% of the time on a
        healthy instrument — while the forward decision it mirrors is a
        TWO-leg IUT with measured Type I 0.3–1.3%. Completing the mirror
        with the F-rises leg (identical machinery to ``p_a_rises`` on the F
        arm) restores the conjunction and the matched rate class. Mutual
        exclusivity with ``significant`` is preserved: the dominance legs
        alone are exclusive (p_dominance + p_f_dominance ≥ 1, alpha < 0.5)
        and adding a conjunct can only shrink each firing set."""
        return self.p_f_dominance <= alpha and self.p_f_rises <= alpha


def trend_statistic(pairs: list[PairState]) -> TrendVerdict:
    """Per-pair difference in block-trend slopes of ITT pass fractions,
    sign-flip over pairs. Validates block alignment FIRST: missing, extra,
    or misaligned arm blocks raise instead of silently biasing a slope."""
    deltas: list[float] = []
    a_slopes: list[float] = []
    f_slopes: list[float] = []
    for pair in pairs:
        a_blocks = sorted((b for b in pair.blocks if b.arm is Arm.ADAPTIVE), key=lambda b: b.block)
        f_blocks = sorted((b for b in pair.blocks if b.arm is Arm.FROZEN), key=lambda b: b.block)
        if [b.block for b in a_blocks] != [b.block for b in f_blocks]:
            raise HarnessInvariant(f"pair {pair.pair_id}: A/F block sets differ")
        if len({b.block for b in a_blocks}) != len(a_blocks):
            raise HarnessInvariant(f"pair {pair.pair_id}: duplicate blocks")
        slope_a = _ols_slope([b.pass_fraction for b in a_blocks])
        slope_f = _ols_slope([b.pass_fraction for b in f_blocks])
        deltas.append(slope_a - slope_f)
        a_slopes.append(slope_a)
        f_slopes.append(slope_f)
    return TrendVerdict(
        p_dominance=sign_flip_p(deltas),
        p_a_rises=sign_flip_p(a_slopes),
        per_pair_delta=deltas,
        p_f_dominance=sign_flip_p([-d for d in deltas]),
        p_f_rises=sign_flip_p(f_slopes),
    )
