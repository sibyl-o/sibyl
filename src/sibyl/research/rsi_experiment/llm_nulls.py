"""A6 LLM-null replicate engine (§2.2 of the amendment, plan phase C2).

Replicates resample the sealed corpus at the intact (round, pair, arm)
trajectory-UNIT level and replay through the UNCHANGED machinery
(`run_block` + `FrozenGate`) with fresh gate-bootstrap seeds. The draw
unit IS the trajectory — no splice path exists in this API. For each
drawn unit, the F-stream trajectory becomes the FROZEN arm and the
A-null-stream trajectory of the SAME unit becomes the ADAPTIVE arm
(pair-mates sharing world draws; the donor derangement is feedback
sourcing only and plays no role here).

Fresh-seed replay is coherent because A-null feedback was exogenous by
construction: no later proposal was conditioned on a verdict the replay
changes. The one thing replay MUST reproduce is the non-gated pattern —
DUPLICATE/ABSTAIN/INVALID/INELIGIBLE are world-draw-independent, so any
mismatch is a machinery defect (:class:`ReplayIntegrityError`); gated
rows may flip PASS↔FAIL under fresh bootstrap seeds (#1782 RC2 — that
variance is part of what crit1 calibrates).
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field

from sibyl.research.rsi_experiment.corpus import Corpus, CorpusRow, Unit
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    Proposal,
    _t_family_ladder,
)
from sibyl.research.rsi_experiment.nulls import machinery_seed
from sibyl.research.rsi_experiment.runner import PairState, _coin, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig, SlotStatus
from sibyl.research.rsi_experiment.worlds import WORLDS

__all__ = [
    "CorpusReplayGenerator",
    "LlmNullReplicates",
    "ReplayIntegrityError",
    "assemble_pair",
    "assert_replay_consistency",
    "run_llm_null_replicates",
]

#: statuses replay must reproduce EXACTLY (world-draw-independent)
_EXACT_STATUSES = frozenset(
    {
        SlotStatus.DUPLICATE.value,
        SlotStatus.ABSTAINED.value,
        SlotStatus.INVALID_ARTIFACT.value,
        SlotStatus.INELIGIBLE_IDENTITY.value,
        SlotStatus.INELIGIBLE_TAIL_FLOOR.value,
    }
)
_GATED = frozenset({SlotStatus.PASS.value, SlotStatus.FAIL.value})


class ReplayIntegrityError(RuntimeError):
    """Replay diverged from the recorded trajectory — a machinery defect
    (or a spliced/misaligned recorded reference), never a statistic."""


class CorpusReplayGenerator:
    """An :class:`RsiGenerator` replaying ONE recorded trajectory in slot
    order. Seeds and feedback are deliberately ignored — the recorded
    behavior IS the sample; the machinery around it is what varies."""

    taxonomy = "corpus_replay"

    def __init__(self, geom: FittedGeometry, rows: list[CorpusRow]) -> None:
        self._geom = geom
        self._rows = rows
        self._pos = 0

    def peek_first_params(self) -> dict | None:
        """Test/audit hook: the first recorded parameter set."""
        return self._rows[0].params if self._rows else None

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002
        if self._pos >= len(self._rows):
            raise ReplayIntegrityError(
                f"replay exhausted after {len(self._rows)} slots — the machinery "
                "requested more proposals than the trajectory holds"
            )
        row = self._rows[self._pos]
        self._pos += 1
        if row.status == SlotStatus.ABSTAINED.value:
            return None
        if row.status == SlotStatus.INVALID_ARTIFACT.value:
            raise InvalidArtifact(row.invalid_text or "recorded invalid artifact")
        if row.status == SlotStatus.ERROR.value:
            raise ReplayIntegrityError(
                "ERROR-class slot in a replayed trajectory — error-bearing units "
                "are excluded from the pool; this unit should never have been drawn"
            )
        p = row.params
        if not p:
            raise ReplayIntegrityError(f"param-bearing status {row.status!r} without params")
        ladders = [
            _t_family_ladder(
                self._geom,
                i,
                nu=float(p["nu"]),
                scale_mult=float(p["scale_mult"]),
                shift=float(p["shift_sd"]) * self._geom.sigmas[i],
            )
            for i in range(len(self._geom.mus))
        ]
        return Proposal(ladders, self.taxonomy)


def assemble_pair(
    corpus: Corpus,
    geom: FittedGeometry,
    *,
    unit: Unit,
    pair_id: int,
    config: ExperimentConfig,
) -> tuple[PairState, dict[Arm, list[CorpusRow]]]:
    """One replicate pair from one corpus unit: the A-null-stream trajectory
    is PINNED to the ADAPTIVE arm and the F-stream trajectory to the FROZEN
    arm regardless of the pair's assignment coin (the coin decides which
    PHYSICAL generator slot each arm reads — so the generators are ordered
    to land the streams correctly under either outcome)."""
    rnd, pair, arm_pos = unit
    f_rows = corpus.trajectory("f", rnd, pair, arm_pos)
    a_rows = corpus.trajectory("a_null", rnd, pair, arm_pos)
    gen_f = CorpusReplayGenerator(geom, f_rows)
    gen_a = CorpusReplayGenerator(geom, a_rows)
    adaptive_physical = _coin(config, pair_id, "feedback-assignment") % 2
    if adaptive_physical == 0:
        pair_state = PairState.create(pair_id, gen_a, gen_f, config)
    else:
        pair_state = PairState.create(pair_id, gen_f, gen_a, config)
    if pair_state.generator(Arm.ADAPTIVE) is not gen_a:  # pragma: no cover
        raise ReplayIntegrityError("stream-to-arm pinning failed — coin drift?")
    return pair_state, {Arm.ADAPTIVE: a_rows, Arm.FROZEN: f_rows}


def assert_replay_consistency(pair: PairState, recorded: dict[Arm, list[CorpusRow]]) -> None:
    """The §2.2 consistency assertion: after replay, each arm's non-gated
    pattern must equal the recorded one slot-for-slot, and recorded gated
    rows must replay gated (PASS↔FAIL flips are legitimate seed variance)."""
    for arm in (Arm.ADAPTIVE, Arm.FROZEN):
        replayed = [
            r
            for b in sorted((b for b in pair.blocks if b.arm is arm), key=lambda b: b.block)
            for r in b.records
        ]
        rows = recorded[arm]
        if len(replayed) != len(rows):
            raise ReplayIntegrityError(
                f"{arm}: replayed {len(replayed)} slots vs {len(rows)} recorded"
            )
        for rec, row in zip(replayed, rows, strict=True):
            got = rec.status.value
            want = row.status
            if want in _EXACT_STATUSES:
                if got != want:
                    raise ReplayIntegrityError(
                        f"{arm} slot {row.block}/{row.slot}: recorded {want!r} "
                        f"replayed {got!r} — the world-draw-independent pattern "
                        "did not reproduce (spliced or corrupted trajectory?)"
                    )
            elif want in _GATED:
                if got not in _GATED:
                    raise ReplayIntegrityError(
                        f"{arm} slot {row.block}/{row.slot}: recorded gated "
                        f"{want!r} replayed non-gated {got!r}"
                    )
            else:  # pragma: no cover — ERROR rows never reach replay
                raise ReplayIntegrityError(f"unreplayable recorded status {want!r}")


@dataclass
class LlmNullReplicates:
    """The LLM-null replicate family — crit1/crit2/crit3 calibration input
    plus the §2.6 decision-level series and §2.4(e) attribution."""

    n_replicates: int = 0
    max_armblock_pass_counts: list[float] = field(default_factory=list)
    pooled_per_event_deltas: list[float] = field(default_factory=list)
    #: per replicate: that pseudo-canary's own gated per-event deltas
    #: (pooled_per_event_deltas is their concatenation, in replicate order)
    per_replicate_deltas: list[list[float]] = field(default_factory=list)
    #: per replicate: the K-vector of per-pair slope deltas (crit2 input)
    slope_delta_vectors: list[list[float]] = field(default_factory=list)
    #: per replicate: did the decision-level promotion fire (§2.6 input)
    decision_promotions: list[bool] = field(default_factory=list)
    #: unique parameter triple → number of REPLICATE passes it produced
    pass_attribution: Counter = field(default_factory=Counter)
    gated_per_replicate: list[int] = field(default_factory=list)
    replicate_pass_counts: list[int] = field(default_factory=list)


def run_llm_null_replicates(
    corpus: Corpus,
    batch: EventBatch,
    geom: FittedGeometry,
    config: ExperimentConfig,
    *,
    n_replicates: int,
    k_pairs: int,
    h_blocks: int,
    base_seed: int,
    rounds: tuple[int, ...] | None = None,
    world: str = "incumbent_generated",
    triple_decimals: int = 6,
) -> LlmNullReplicates:
    """The §2.2 replicate suite: ``n_replicates`` pseudo-canaries, each
    drawing ``k_pairs`` units with replacement (uniformly, restricted to
    ``rounds`` when given — the LOGO/LORO hook), replayed through the
    frozen machinery against a fresh incumbent world per replicate."""
    # replay dimensions are SEALED to the corpus dimensions — a same-total
    # reshape (2×20 → 4×10) would consume the trajectory while changing dedup
    # windows, block seeds, and arm-block statistics (PR #1928 review, OpenAI)
    if h_blocks != corpus.h_blocks or config.slots_per_block != corpus.slots_per_block:
        raise ReplayIntegrityError(
            f"replay dims ({h_blocks}×{config.slots_per_block}) != corpus dims "
            f"({corpus.h_blocks}×{corpus.slots_per_block})"
        )
    pool = corpus.pool_units(rounds=rounds)
    if not pool:
        raise ReplayIntegrityError("empty replicate pool — nothing to resample")
    make_world = WORLDS[world]
    result = LlmNullReplicates()
    rng = random.Random(base_seed)
    for rep in range(n_replicates):
        wseed = rng.randrange(1 << 30)
        rep_seed = machinery_seed(base_seed=base_seed, world=f"llm:{world}", rep_index=rep)
        wbatch = make_world(batch, seed=wseed)
        cfg = ExperimentConfig(
            **{
                **config.__dict__,
                "master_seed": config.master_seed
                ^ ((rep_seed * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF),
            }
        )
        gate = FrozenGate(wbatch, cfg)
        draws = [pool[rng.randrange(len(pool))] for _ in range(k_pairs)]
        pairs: list[PairState] = []
        recorded: list[dict[Arm, list[CorpusRow]]] = []
        for pid, unit in enumerate(draws):
            pair, rows = assemble_pair(corpus, geom, unit=unit, pair_id=pid, config=cfg)
            pairs.append(pair)
            recorded.append(rows)
        passes = 0
        rep_max = 0
        rep_gated = 0
        rep_deltas: list[float] = []
        for block_no in range(h_blocks):
            for pair in pairs:
                res = run_block(pair, block_no, gate, cfg)
                for arm, block_result in res.items():
                    if len(block_result.records) != cfg.slots_per_block:
                        raise ReplayIntegrityError(
                            f"sparse arm-block: {len(block_result.records)} records "
                            f"vs {cfg.slots_per_block} slots"
                        )
                    rep_max = max(rep_max, block_result.n_pass)
                    passes += block_result.n_pass
                    for rec in block_result.records:
                        if rec.per_event_deltas:
                            rep_deltas.extend(rec.per_event_deltas)
                        if rec.min_leg_lb is not None:
                            rep_gated += 1
                        if rec.status is SlotStatus.PASS:
                            # index by the record's OWN (block, slot) — every
                            # slot consumes exactly one propose(), so the
                            # recorded row at that position holds the triple
                            row = recorded[pair.pair_id][arm][
                                rec.slot.block * cfg.slots_per_block + rec.slot.slot_index
                            ]
                            triple = row.triple(decimals=triple_decimals)
                            if triple is not None:
                                result.pass_attribution[triple] += 1
        for pair, rows in zip(pairs, recorded, strict=True):
            assert_replay_consistency(pair, rows)
        tv = trend_statistic(pairs)
        result.n_replicates += 1
        result.per_replicate_deltas.append(rep_deltas)
        result.pooled_per_event_deltas.extend(rep_deltas)
        result.max_armblock_pass_counts.append(float(rep_max))
        result.slope_delta_vectors.append(list(tv.per_pair_delta))
        result.decision_promotions.append(tv.significant(alpha=cfg.obf_final_alpha))
        result.gated_per_replicate.append(rep_gated)
        result.replicate_pass_counts.append(passes)
    return result
