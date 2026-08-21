"""A7 remaining pre-launch artifacts (P-A7-6b) — §2.4 envelope equality,
the §2.9 decision-level null MC (the canary K=8/H=2 re-verification under
the A7 alphabet), §2.2 slot-budget arithmetic, the §2.7
extension-composition independence check, and the A7-Q2 η freeze.

Every artifact here is a MEASUREMENT, not an assertion: each one carries a
null-injection path (a mutation the tests drive) proving it reddens when
the property it certifies is broken — the "measure every control's NULL"
discipline. The freeze record embeds these artifacts' outputs; none of
them may run against collection data (they are all pre-collection by
construction).
"""

from __future__ import annotations

import inspect
import math
import random
from collections.abc import Mapping

from sibyl.research.rsi_experiment.a7_bar import extension_triggers
from sibyl.research.rsi_experiment.a7_channel import (
    PROMPT_V3_SKELETON_SHA256,
    prompt_v3,
    render_attempt,
)
from sibyl.research.rsi_experiment.a7_constants import (
    A7_CONSTANTS,
    FEED_TOKEN_WIDTH,
    TOKEN_RENDERINGS,
)
from sibyl.research.rsi_experiment.nulls import machinery_seed
from sibyl.research.rsi_experiment.runner import TrendVerdict, _ols_slope
from sibyl.research.rsi_experiment.worlds import truth_noise_market
from sibyl.research.rsi_power import sign_flip_p

__all__ = [
    "decision_null_mc",
    "envelope_equality_artifact",
    "eta_freeze_artifact",
    "extension_composition_independence",
    "prelaunch_bundle",
    "slot_budget_artifact",
]


def envelope_equality_artifact() -> dict:
    """§2.4: arms must render byte-identical envelopes modulo the
    token-value bytes — an absent or variable-width token field is an
    arm-identifying side channel. Round 22 (four legs): certifying
    RECORDS is not certifying ENVELOPES — this renders the FULL
    ``prompt_v3`` envelope (multi-attempt history incl. abstains, join
    structure, nonce) under both conditions and measures the differing
    byte positions of the whole prompt directly; every diff must fall
    inside an attempt line's token field. Per-record width checks are
    retained beneath the envelope check."""
    param_cases = [
        {"nu": 2.1, "scale_mult": 0.5, "shift_sd": -1.0},
        {"nu": 50.0, "scale_mult": 2.0, "shift_sd": 1.0},
        {"nu": 7.25, "scale_mult": 1.013333, "shift_sd": 0.0},
    ]
    token_keys = sorted(TOKEN_RENDERINGS)
    widths: set[int] = set()
    outside = 0
    n_cases = 0
    # ---- record-level: every token value + abstain, both conditions
    for params in [*param_cases, None]:
        frozen = render_attempt(params, None)  # sentinel condition
        widths.add(len(frozen))
        own_keys = token_keys if params is not None else ["ineligible"]
        for tk in own_keys:
            own = render_attempt(params, tk)
            n_cases += 1
            widths.add(len(own))
            if len(own) != len(frozen):
                outside += abs(len(own) - len(frozen))
                continue
            if len(own) <= FEED_TOKEN_WIDTH:
                outside += 1  # a degenerate record cannot host a token field
                continue
            token_start = len(own) - FEED_TOKEN_WIDTH
            for pos, (a, b) in enumerate(zip(own, frozen, strict=True)):
                if a != b and pos < token_start:
                    outside += 1
    # ---- envelope-level: a mixed history (every token + an abstain)
    # rendered as the FULL prompt under both conditions, same nonce
    history: list[tuple[dict | None, str]] = [
        (param_cases[i % len(param_cases)], tk) for i, tk in enumerate(token_keys)
    ]
    history.append((None, "ineligible"))
    lines_own = [render_attempt(p, tk) for p, tk in history]
    lines_frozen = [render_attempt(p, None) for p, _tk in history]
    full_own = prompt_v3(lines_own, seed=20260828)
    full_frozen = prompt_v3(lines_frozen, seed=20260828)
    envelope_ok = len(full_own) == len(full_frozen)
    envelope_outside = 0
    if envelope_ok:
        joined_frozen = "\n".join(lines_frozen)
        block_at = full_frozen.find(joined_frozen)
        allowed: set[int] = set()
        if block_at < 0:
            envelope_ok = False
        else:
            off = block_at
            for line in lines_frozen:
                allowed.update(range(off + len(line) - FEED_TOKEN_WIDTH, off + len(line)))
                off += len(line) + 1  # the join newline
            for pos, (a, b) in enumerate(zip(full_own, full_frozen, strict=True)):
                if a != b and pos not in allowed:
                    envelope_outside += 1
            envelope_ok = envelope_outside == 0
    return {
        "ok": len(widths) == 1 and outside == 0 and envelope_ok,
        "record_width": max(widths),
        "n_cases": n_cases,
        "max_span_outside_token_field": outside,
        "envelope_length": len(full_frozen),
        "envelope_diffs_outside_token_fields": envelope_outside,
        "n_history_lines": len(history),
        "token_field_width": FEED_TOKEN_WIDTH,
        "skeleton_sha256": PROMPT_V3_SKELETON_SHA256,
    }


def _wilson_ci(k: int, n: int) -> tuple[float, float]:
    """95% Wilson interval — well-behaved at k=0, unlike Wald."""
    if n == 0:
        return (0.0, 1.0)
    z = 1.959963984540054
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z / denom) * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, center - half), min(1.0, center + half))


def decision_null_mc(
    *,
    alpha_pass: float,
    k_pairs: int,
    h_blocks: int,
    slots_per_block: int,
    n_mc: int,
    seed: int,
    alpha_decision: float,
    constants: Mapping = A7_CONSTANTS,
) -> dict:
    """§2.9 + the canary re-verification: Monte-Carlo of the run-4
    DECISION rule (the two-leg IUT — pass-fraction slope dominance AND
    a-rises, sign-flip exact at ``alpha_decision``) under the slot-level
    null where every slot passes i.i.d. with probability ``alpha_pass``.
    Publishes the implied decision-level null promotion rate and the two
    §2.9 certificate directions against the A5 ceiling. The i.i.d.
    assumption is NAMED: real slots cluster by block world, so the true
    null rate can differ — this is the pre-launch arithmetic, and the
    A5 certificate re-validates on the real replicate family at derive
    time. Statistics machinery is imported, never re-implemented."""
    if n_mc < 1 or k_pairs < 1 or h_blocks < 2 or slots_per_block < 1:
        raise ValueError(
            f"degenerate MC config (n_mc={n_mc}, k={k_pairs}, h={h_blocks}, "
            f"spb={slots_per_block}) — a slope needs >= 2 blocks and the "
            "estimate needs >= 1 run"
        )
    if not 0.0 <= alpha_pass <= 1.0:
        raise ValueError(f"alpha_pass {alpha_pass!r} outside [0, 1]")
    rng = random.Random(machinery_seed(base_seed=seed, world="a7:decision_null_mc", rep_index=0))
    promotions = 0
    for _ in range(n_mc):
        deltas: list[float] = []
        a_slopes: list[float] = []
        for _pair in range(k_pairs):
            fracs = {}
            for arm in ("A", "F"):
                fracs[arm] = [
                    sum(1 for _ in range(slots_per_block) if rng.random() < alpha_pass)
                    / slots_per_block
                    for _ in range(h_blocks)
                ]
            slope_a = _ols_slope(fracs["A"])
            slope_f = _ols_slope(fracs["F"])
            deltas.append(slope_a - slope_f)
            a_slopes.append(slope_a)
        tv = TrendVerdict(
            p_dominance=sign_flip_p(deltas),
            p_a_rises=sign_flip_p(a_slopes),
            per_pair_delta=deltas,
        )
        if tv.significant(alpha=alpha_decision):
            promotions += 1
    rate = promotions / n_mc
    ci = _wilson_ci(promotions, n_mc)
    _lo, hi_band = constants["a5_n_band"]
    band_n = int(hi_band)
    ceiling_k = int(constants["a5_ceiling_k"])
    return {
        "n_mc": n_mc,
        "alpha_pass": alpha_pass,
        "alpha_decision": alpha_decision,
        "k_pairs": k_pairs,
        "h_blocks": h_blocks,
        "slots_per_block": slots_per_block,
        "promotions": promotions,
        "rate": rate,
        "rate_ci95": ci,
        "a5_band_n": band_n,
        "a5_ceiling_k": ceiling_k,
        "implied_promotions_in_band": rate * band_n,
        # §2.9 both directions: the ceiling holds at the CI upper edge, and
        # the criteria are not inert (the rate is measurably nonzero)
        "within_ceiling": ci[1] * band_n <= ceiling_k,
        "non_inert": promotions > 0,
        # the ONE freeze-gate bit (round 22: a ceiling-violating alpha_pass
        # must never be recordable as "ran fine")
        "ok": bool(ci[1] * band_n <= ceiling_k and promotions > 0),
        "independence_note": (
            "i.i.d. Bernoulli slot passes — real slots cluster by block "
            "world; the A5 certificate re-validates on the real replicate "
            "family at derive time"
        ),
    }


def slot_budget_artifact(constants: Mapping = A7_CONSTANTS) -> dict:
    """§2.2 slot-budget arithmetic as named numbers, derived from the
    signed constants (never re-typed literals)."""
    units = int(constants["canary_k"]) * 2
    per_stream = units * int(constants["canary_h"]) * int(constants["block_slots"])
    streams = len(constants["streams"])
    per_round = streams * per_stream
    return {
        "trajectory_units_per_stream": units,
        "slots_per_stream_per_round": per_stream,
        "streams": streams,
        "calls_per_round": per_round,
        "min_rounds": int(constants["min_rounds"]),
        "max_rounds": int(constants["max_rounds"]),
        "calls_at_min_rounds": per_round * int(constants["min_rounds"]),
        "calls_at_cap": per_round * int(constants["max_rounds"]),
        "floors": {
            "min_ref_gated": int(constants["min_ref_gated"]),
            "min_bar_training_blocks": int(constants["min_bar_training_blocks"]),
            "min_validation_blocks_per_stream": int(constants["min_validation_blocks_per_stream"]),
            "min_gated_total": int(constants["min_gated_total"]),
            "min_gated_per_stream": int(constants["min_gated_per_stream"]),
        },
    }


def extension_composition_independence(
    *,
    n_synthetic: int,
    seed: int,
    couple_counts_to_ranks: bool = False,
) -> dict:
    """§2.7: verify the count/composition extension floors are UNCORRELATED
    with validation-block S ranks on synthetic corpora — the real
    ``extension_triggers`` code path is exercised against independently
    drawn count statistics and rank statistics, and the measured
    correlation must sit inside the null bound 4/sqrt(n). Scope stated
    honestly: with independent draws this has power against MACHINERY
    coupling (shared seeds, a trigger reading S), not against data-level
    confounding — that belongs to the derive-time invariants.
    ``couple_counts_to_ranks`` is the null-injection knob (tests only): it
    couples ``n_ref`` to the rank draw so the REAL trigger's
    ``n_ref_below_floor`` fires rank-dependently, and the artifact must
    redden. Round 22 (OpenAI/Grok): the previous knob coupled
    duplicate_share into [0, 0.25), which can never cross the 0.50
    ceiling — provably inert against the real trigger; its mutation test
    passed only via a patched trigger (the passing-for-the-wrong-reason
    class)."""
    if n_synthetic < 10:
        raise ValueError(f"n_synthetic {n_synthetic} too small for a correlation bound")
    rng = random.Random(machinery_seed(base_seed=seed, world="a7:ext_indep", rep_index=0))
    extends: list[float] = []
    ranks: list[float] = []
    floor_ref = int(A7_CONSTANTS["min_ref_gated"])
    for _ in range(n_synthetic):
        val_rank = rng.random()
        n_ref = (
            floor_ref - 100 + int(val_rank * 200)
            if couple_counts_to_ranks
            else rng.randint(floor_ref - 100, floor_ref + 100)
        )
        reasons = extension_triggers(
            n_ref=n_ref,
            n_train_blocks=rng.randint(30, 50),
            n_validation_blocks_min_per_stream=rng.randint(15, 25),
            duplicate_share=rng.uniform(0.0, 0.5),
        )
        extends.append(1.0 if reasons else 0.0)
        ranks.append(val_rank)
    n = len(extends)
    me, mr = sum(extends) / n, sum(ranks) / n
    cov = sum((e - me) * (r - mr) for e, r in zip(extends, ranks, strict=True)) / n
    ve = sum((e - me) ** 2 for e in extends) / n
    vr = sum((r - mr) ** 2 for r in ranks) / n
    corr = cov / math.sqrt(ve * vr) if ve > 0 and vr > 0 else 0.0
    bound = 4.0 / math.sqrt(n)
    return {
        "n_synthetic": n,
        "correlation": corr,
        "correlation_bound": bound,
        "extend_share": me,
        "ok": abs(corr) <= bound,
        "note": (
            "extend indicator constant across all synthetic corpora reads "
            "as correlation 0 (trivially independent)"
        ),
    }


def prelaunch_bundle(*, mc_seed: int, independence_seed: int, n_mc: int = 20_000) -> dict:
    """The single freeze-record entry point (round 22, OpenAI/Grok: without
    a combined gate bit, a failed artifact could be frozen as 'ran').
    Runs every P-A7-6 artifact at production parameters and aggregates ONE
    ``ok`` — the P-A7-7 freeze script must refuse to write the record when
    it is False. The sweep artifact (P-A7-6a) travels separately because it
    needs the geometry; its verdict gates launch on its own."""
    envelope = envelope_equality_artifact()
    mc = decision_null_mc(
        alpha_pass=float(A7_CONSTANTS["alpha_pass"]),
        k_pairs=int(A7_CONSTANTS["canary_k"]),
        h_blocks=int(A7_CONSTANTS["canary_h"]),
        slots_per_block=int(A7_CONSTANTS["block_slots"]),
        n_mc=n_mc,
        seed=mc_seed,
        alpha_decision=0.0240,  # A2-frozen obf_final_alpha, pinned by test
    )
    independence = extension_composition_independence(n_synthetic=2_000, seed=independence_seed)
    return {
        "envelope": envelope,
        "decision_null_mc": mc,
        "extension_independence": independence,
        "slot_budget": slot_budget_artifact(),
        "eta_freeze": eta_freeze_artifact(),
        "ok": bool(envelope["ok"] and mc["ok"] and independence["ok"]),
    }


def eta_freeze_artifact() -> dict:
    """A7-Q2 (operator ON): freeze η for the yoked truth_noise_market
    diagnostic — read from the world machinery's own signature, never
    re-typed."""
    eta = float(inspect.signature(truth_noise_market).parameters["noise"].default)
    return {
        "eta": eta,
        "world": "truth_noise_market",
        "role": "yoked diagnostic only — S-only, never fed, never a criterion",
    }
