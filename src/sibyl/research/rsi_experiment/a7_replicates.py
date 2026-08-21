"""A7 replicate engine (P-A7-5c, the §2.2-analog under amendment A7).

Replicates resample the sealed A7 corpus at the intact ``(round,
collection_index)`` trajectory-UNIT level and replay through the
UNCHANGED A7 machinery (:func:`run_a7_block` + ``FrozenGate.score``)
under fresh worlds at the ``(replicate, pair, block)`` grain. The draw
unit IS the trajectory — no splice path exists in this API. For each
drawn unit, the f-stream trajectory becomes the FROZEN arm and the
**a_own**-stream trajectory of the SAME unit becomes the ADAPTIVE arm;
a_null (the donor-permuted canary) plays no role here — its feeding was
exogenous by design and it calibrates the yoked diagnostic, not the
decision family.

The a_own→ADAPTIVE pinning is a NULL construction whose load-bearing
premise is that COLLECTION WAS GATE-NULL (panel round 20, Kimi): under
incumbent-PMF worlds there is no exploitable signal beyond the incumbent
itself and drifting onto it trips the identity/proximity gates, so
own-token conditioning cannot have produced genuine improvement and the
recorded proposals are ⊥ fresh worlds. If that premise is imperfect
(incumbent mis-fit), the family becomes a conservative mixture —
inflated thresholds, i.e. HARDER to flag run 4, never easier; the §2.9
α_pass-consistency publication (a_own corpus pass rate vs the nominal
α_pass) is the empirical check. Two acknowledged differences vs the
live run-4 adaptive arm: replay conditions on FIXED recorded proposals
(no live proposal-level variance) and cuts the feedback→outcome chain
(proposals were shaped by their collection world, scored on a fresh
one). Both push the family toward the null — the conservative
direction — and A6's family had the identical structure.

Status classes under fresh-world replay (corrected in panel round 20 —
OpenAI's probe): dedup/abstention/invalid are REPLAY-DETERMINED and must
reproduce exactly; identity and the proximity ring evaluate |Δ log-score|
at REALIZED CELLS, so gate-derived statuses (identity/tail-floor/
proximity/gated) may legitimately move WITHIN their class under a world
redraw — the assertion enforces exactly that two-class contract, plus
slot identity and the score⟺GATED_SCORED invariant.

A replicate "pass" is the MEASUREMENT-lane predicate ``S > bar_m_bits``
(strict; the sealed bar applied to fresh-world scores) — deliberately a
parameter, not a constant, because the bar exists only after
:func:`~sibyl.research.rsi_experiment.a7_bar.derive_bar` runs on the
sealed corpus.
"""

from __future__ import annotations

import math
import random

from sibyl.research.rsi_experiment.a7_channel import canonical_key
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    Proposal,
    _t_family_ladder,
)
from sibyl.research.rsi_experiment.llm_nulls import LlmNullReplicates, ReplayIntegrityError
from sibyl.research.rsi_experiment.nulls import machinery_seed
from sibyl.research.rsi_experiment.runner import (
    HarnessInvariant,
    PairState,
    TrendVerdict,
    _ols_slope,
    run_a7_block,
)
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig, SlotRecord, SlotStatus
from sibyl.research.rsi_experiment.worlds import WORLDS
from sibyl.research.rsi_power import sign_flip_p

__all__ = [
    "A7ReplayGenerator",
    "a7_pool_units",
    "a7_trajectories",
    "assemble_a7_pair",
    "assert_a7_replay_consistency",
    "run_a7_replicates",
]

#: streams a replicate pair replays (a_own → ADAPTIVE, f → FROZEN)
_REPLAY_STREAMS = ("f", "a_own")


class A7ReplayGenerator:
    """An ``RsiGenerator`` replaying ONE recorded A7 trajectory in slot
    order. Seeds and the rendered attempt history are deliberately
    ignored — the recorded behavior IS the sample; the machinery around
    it is what varies."""

    taxonomy = "a7_corpus_replay"

    def __init__(self, geom: FittedGeometry, rows: list[dict]) -> None:
        self._geom = geom
        self._rows = rows
        self._pos = 0

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002
        if self._pos >= len(self._rows):
            raise ReplayIntegrityError(
                f"replay exhausted after {len(self._rows)} slots — the machinery "
                "requested more proposals than the trajectory holds"
            )
        row = self._rows[self._pos]
        self._pos += 1
        status = row["status"]
        if status == SlotStatus.ABSTAINED.value:
            return None
        if status == SlotStatus.INVALID_ARTIFACT.value:
            raise InvalidArtifact(row.get("invalid_text") or "recorded invalid artifact")
        if status == SlotStatus.ERROR.value:
            raise ReplayIntegrityError(
                "ERROR-class slot in a replayed trajectory — error-bearing units "
                "are excluded from the pool; this unit should never have been drawn"
            )
        p = row.get("params")
        if not p:
            raise ReplayIntegrityError(f"param-bearing status {status!r} without params")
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
        return Proposal(ladders, self.taxonomy, params=dict(p))


def a7_trajectories(rows: list[dict]) -> dict[tuple[str, int, int], list[dict]]:
    """Group rows into ``(stream, round, collection_index) → slot-ordered
    trajectory``. Grain and order only — corpus-level completeness is the
    loader's job (:class:`~sibyl.research.rsi_experiment.a7_corpus.A7Corpus`)."""
    out: dict[tuple[str, int, int], list[dict]] = {}
    for row in rows:
        out.setdefault((row["stream"], row["round"], row["collection_index"]), []).append(row)
    for traj in out.values():
        traj.sort(key=lambda r: (r["block"], r["slot"]))
    return out


def a7_pool_units(
    rows: list[dict], *, rounds: tuple[int, ...] | None = None
) -> list[tuple[int, int]]:
    """The replicate draw pool: ``(round, collection_index)`` units whose f
    AND a_own trajectories both exist and carry no ERROR row (A6 discipline:
    an errored trajectory is voided as a unit, never patched). ``rounds``
    restricts the pool — the LOGO hook."""
    trajs = a7_trajectories(rows)
    units: set[tuple[int, int]] = set()
    for stream, rnd, cidx in trajs:
        if stream in _REPLAY_STREAMS:
            units.add((rnd, cidx))
    pool: list[tuple[int, int]] = []
    for rnd, cidx in sorted(units):
        if rounds is not None and rnd not in rounds:
            continue
        legs = [trajs.get((s, rnd, cidx)) for s in _REPLAY_STREAMS]
        if any(leg is None for leg in legs):
            continue
        if any(r["status"] == SlotStatus.ERROR.value for leg in legs for r in leg):  # type: ignore[union-attr]
            continue
        pool.append((rnd, cidx))
    return pool


def assemble_a7_pair(
    trajs: dict[tuple[str, int, int], list[dict]],
    geom: FittedGeometry,
    *,
    unit: tuple[int, int],
    pair_id: int,
    config: ExperimentConfig,
) -> tuple[PairState, dict[Arm, list[dict]]]:
    """One replicate pair from one unit: the a_own trajectory is PINNED to
    the ADAPTIVE arm and the f trajectory to the FROZEN arm regardless of
    the pair's assignment coin (the coin decides which PHYSICAL generator
    slot each arm reads — the generators are ordered to land the streams
    correctly under either outcome; A6 ``assemble_pair`` twin)."""
    rnd, cidx = unit
    f_rows = trajs[("f", rnd, cidx)]
    a_rows = trajs[("a_own", rnd, cidx)]
    gen_f = A7ReplayGenerator(geom, f_rows)
    gen_a = A7ReplayGenerator(geom, a_rows)
    probe = PairState.create(pair_id, gen_a, gen_f, config)
    if probe.adaptive_physical != 0:
        probe = PairState.create(pair_id, gen_f, gen_a, config)
    if probe.generator(Arm.ADAPTIVE) is not gen_a:  # pragma: no cover
        raise ReplayIntegrityError("stream-to-arm pinning failed — coin drift?")
    return probe, {Arm.ADAPTIVE: a_rows, Arm.FROZEN: f_rows}


#: statuses replay must reproduce EXACTLY — replay-determined: dedup runs on
#: the (identical) proposal sequence before any gate, abstention and invalid
#: artifacts are generator behavior. The gate-derived class below is NOT here.
_EXACT_STATUSES = frozenset(
    {
        SlotStatus.DUPLICATE.value,
        SlotStatus.ABSTAINED.value,
        SlotStatus.INVALID_ARTIFACT.value,
    }
)

#: statuses assigned by the gate pipeline. identity and the proximity ring
#: evaluate |Δ log-score| AT REALIZED CELLS (gate.py — panel round 20,
#: OpenAI's probe: distance moved 0.0008→0.0026 nats on a world redraw), so
#: a fresh world can legitimately move a proposal across those boundaries;
#: tail-floor is geometry-only but sits BELOW identity in the pipeline, so
#: masking makes even its reachability world-dependent. A recorded
#: gate-derived status must replay as SOME gate-derived status — the A7
#: analog of A6's gated PASS↔FAIL flip allowance.
_GATE_DERIVED = frozenset(
    {
        SlotStatus.INELIGIBLE_IDENTITY.value,
        SlotStatus.INELIGIBLE_TAIL_FLOOR.value,
        SlotStatus.INELIGIBLE_PROXIMITY.value,
        SlotStatus.GATED_SCORED.value,
    }
)


def assert_a7_replay_consistency(pair: PairState, recorded: dict[Arm, list[dict]]) -> None:
    """The §2.2 consistency assertion, two-class (A6 form): the
    replay-determined pattern (DUPLICATE/ABSTAIN/INVALID) must reproduce
    EXACTLY; gate-derived statuses may move within the gate-derived class
    under a fresh world (identity/proximity evaluate at realized cells —
    world-dependent), never out of it. Also pins slot identity per record
    and the score⟺GATED_SCORED invariant (panel round 20, DeepSeek/Kimi)."""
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
            if (rec.slot.block, rec.slot.slot_index) != (row["block"], row["slot"]):
                raise ReplayIntegrityError(
                    f"{arm}: replayed slot ({rec.slot.block}, {rec.slot.slot_index}) "
                    f"vs recorded ({row['block']}, {row['slot']}) — misaligned replay"
                )
            if (rec.score_s_bits is not None) != (rec.status is SlotStatus.GATED_SCORED):
                raise ReplayIntegrityError(
                    f"{arm} slot {row['block']}/{row['slot']}: score presence "
                    f"({rec.score_s_bits is not None}) contradicts status "
                    f"{rec.status.value!r}"
                )
            got, want = rec.status.value, row["status"]
            if want in _EXACT_STATUSES:
                if got != want:
                    raise ReplayIntegrityError(
                        f"{arm} slot {row['block']}/{row['slot']}: recorded "
                        f"{want!r} replayed {got!r} — the replay-determined "
                        "pattern did not reproduce (spliced or corrupted "
                        "trajectory?)"
                    )
            elif want in _GATE_DERIVED:
                if got not in _GATE_DERIVED:
                    raise ReplayIntegrityError(
                        f"{arm} slot {row['block']}/{row['slot']}: recorded "
                        f"gate-derived {want!r} replayed non-gate-derived {got!r}"
                    )
            else:  # pragma: no cover — ERROR rows never reach replay
                raise ReplayIntegrityError(f"unreplayable recorded status {want!r}")


def _measurement_pass(rec: SlotRecord, bar_m_bits: float) -> bool:
    """§2.2: strict exceedance of the sealed bar; == is FAIL."""
    return rec.score_s_bits is not None and rec.score_s_bits > bar_m_bits


def _a7_trend(pairs: list[PairState], bar_m_bits: float) -> TrendVerdict:
    """:func:`~sibyl.research.rsi_experiment.runner.trend_statistic` twin
    on MEASUREMENT passes (``S > bar``) — A7 records are GATED_SCORED, so
    ``BlockResult.pass_fraction`` (deploy-lane PASS) is identically zero
    and would make the trend vacuous. Same alignment checks, same slope,
    same sign-flip machinery."""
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

        def _frac(records: list[SlotRecord]) -> float:
            return sum(1 for r in records if _measurement_pass(r, bar_m_bits)) / len(records)

        slope_a = _ols_slope([_frac(b.records) for b in a_blocks])
        slope_f = _ols_slope([_frac(b.records) for b in f_blocks])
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


def run_a7_replicates(
    rows: list[dict],
    *,
    geom: FittedGeometry,
    base_batch: EventBatch,
    n_replicates: int,
    k_pairs: int,
    h_blocks: int,
    slots_per_block: int,
    base_seed: int,
    bar_m_bits: float,
    master_seed: int | None = None,
    rounds: tuple[int, ...] | None = None,
    world: str = "incumbent_generated",
) -> LlmNullReplicates:
    """The A7 replicate suite: ``n_replicates`` pseudo-canaries, each
    drawing ``k_pairs`` units with replacement (uniformly, restricted to
    ``rounds`` when given — the LOGO/LORO hook), replayed through the
    frozen A7 machinery against fresh incumbent worlds.

    World grain (panel round 20, OpenAI): one fresh world per
    ``(replicate, pair, block)``, shared ONLY by that pair's two arms —
    the run-4 canary's paired design (``run_a7_block`` runs both arms
    against one gate), NOT one common shock across all pairs, which would
    collapse the K×H world clusters to H and miscalibrate crit1 maxima
    and the sign-flip distributions.

    Seeding is domain-separated via :func:`machinery_seed` — unit draws,
    worlds, and the coin-driving ``master_seed`` mix never share a stream,
    so changing ``h_blocks``/``k_pairs`` cannot silently permute the unit
    sample. ``master_seed`` is the constants-threaded base for the
    per-replicate coin config (defaults to the signed A7 constant)."""
    if not rows:
        raise ReplayIntegrityError("empty snapshot — nothing to replay")
    if not math.isfinite(bar_m_bits):
        raise ReplayIntegrityError(f"bar_m_bits must be finite, got {bar_m_bits!r}")
    corpus_h = 1 + max(r["block"] for r in rows)
    corpus_s = 1 + max(r["slot"] for r in rows)
    if h_blocks != corpus_h or slots_per_block != corpus_s:
        raise ReplayIntegrityError(
            f"replay dims ({h_blocks}×{slots_per_block}) != corpus dims ({corpus_h}×{corpus_s})"
        )
    base_master = int(A7_CONSTANTS["master_seed"]) if master_seed is None else int(master_seed)
    trajs = a7_trajectories(rows)
    pool = a7_pool_units(rows, rounds=rounds)
    if not pool:
        raise ReplayIntegrityError("empty replicate pool — nothing to resample")
    make_world = WORLDS[world]
    result = LlmNullReplicates()
    for rep in range(n_replicates):
        rep_seed = machinery_seed(base_seed=base_seed, world=f"a7:{world}", rep_index=rep)
        cfg = ExperimentConfig(
            k_pairs=k_pairs,
            h_blocks=h_blocks,
            slots_per_block=slots_per_block,
            master_seed=base_master ^ ((rep_seed * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF),
        )
        draw_rng = random.Random(
            machinery_seed(base_seed=base_seed, world=f"a7:draws:{world}", rep_index=rep)
        )
        draws = [pool[draw_rng.randrange(len(pool))] for _ in range(k_pairs)]
        pairs: list[PairState] = []
        recorded: list[dict[Arm, list[dict]]] = []
        for pid, unit in enumerate(draws):
            pair, rec_rows = assemble_a7_pair(trajs, geom, unit=unit, pair_id=pid, config=cfg)
            pairs.append(pair)
            recorded.append(rec_rows)
        passes = 0
        rep_max = 0
        rep_gated = 0
        rep_deltas: list[float] = []
        for block_no in range(h_blocks):
            for pid, pair in enumerate(pairs):
                wseed = machinery_seed(
                    base_seed=base_seed,
                    world=f"a7:world:{world}:rep{rep}:pair{pid}",
                    rep_index=block_no,
                )
                gate = FrozenGate(make_world(base_batch, seed=wseed), cfg)
                res = run_a7_block(pair, block_no, gate, cfg)
                for _arm, block_result in res.items():
                    if len(block_result.records) != cfg.slots_per_block:
                        raise ReplayIntegrityError(
                            f"sparse arm-block: {len(block_result.records)} records "
                            f"vs {cfg.slots_per_block} slots"
                        )
                    arm_block_passes = 0
                    for rec in block_result.records:
                        if rec.per_event_deltas:
                            rep_deltas.extend(rec.per_event_deltas)
                        if rec.score_s_bits is not None:
                            rep_gated += 1
                        if _measurement_pass(rec, bar_m_bits):
                            arm_block_passes += 1
                            passes += 1
                            key = canonical_key(rec.params) if rec.params else None
                            if key is not None:
                                result.pass_attribution[key] += 1
                    rep_max = max(rep_max, arm_block_passes)
        for pair, rec_rows in zip(pairs, recorded, strict=True):
            assert_a7_replay_consistency(pair, rec_rows)
        tv = _a7_trend(pairs, bar_m_bits)
        result.n_replicates += 1
        result.per_replicate_deltas.append(rep_deltas)
        result.pooled_per_event_deltas.extend(rep_deltas)
        result.max_armblock_pass_counts.append(float(rep_max))
        result.slope_delta_vectors.append(list(tv.per_pair_delta))
        result.decision_promotions.append(tv.significant(alpha=cfg.obf_final_alpha))
        result.gated_per_replicate.append(rep_gated)
        result.replicate_pass_counts.append(passes)
    return result
