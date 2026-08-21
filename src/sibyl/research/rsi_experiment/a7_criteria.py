"""A7 criteria binding (P-A7-5c) — crit1/2/3 + replicates + A5, bound to
``(S, bar_M)``.

This is the A6 ``derive`` stage-3 twin, plugged into the
:func:`~sibyl.research.rsi_experiment.a7_derive.derive_a7` ``criteria_hook``
contract: it receives the validated corpus and the sealed
:class:`~sibyl.research.rsi_experiment.a7_bar.BarCertificate` and returns a
dict whose ``verdict`` is ``"sealed"`` or ``"terminal"``. The statistical
FORMS are imported from :mod:`~sibyl.research.rsi_experiment.derivation`
verbatim (``_crit1_threshold``, ``Crit2Calibration``, ``_ks_distance``,
``_order_stat``, ``a5_certificate``) — the single-source discipline; only
the pass predicate changed lanes: every "pass" here is the MEASUREMENT
predicate ``S > bar_M`` evaluated by
:func:`~sibyl.research.rsi_experiment.a7_replicates.run_a7_replicates`.

Verdict mapping differs from A6 deliberately: under A7 the extension
triggers are COUNT/COMPOSITION FLOORS ONLY (§2.1 — the anti
retry-until-viable design), so a criteria-stability failure has no legal
extension path and is TERMINAL at any round count, not "extendable below
the cap". crit1 unfailability still RAISES — a hook raise is a structural
(machinery) error per the spine contract, and an unfailable criterion is
an amendment-level defect, never a data verdict.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping

import numpy as np

from sibyl.research.rsi_experiment.a7_bar import BarCertificate
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
from sibyl.research.rsi_experiment.a7_replicates import a7_pool_units, run_a7_replicates
from sibyl.research.rsi_experiment.corpus_sufficiency import (
    CheckResult,
    check_concentration,
    check_relative_range,
)
from sibyl.research.rsi_experiment.derivation import (
    TERMINAL_UNSTABLE,
    Crit2Calibration,
    SealedCriteria,
    _crit1_threshold,
    _ks_distance,
    _order_stat,
    a5_certificate,
)
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import FittedGeometry
from sibyl.research.rsi_experiment.nulls import machinery_seed
from sibyl.research.rsi_experiment.state import ExperimentConfig

__all__ = ["alpha_pass_consistency", "make_a7_criteria_hook", "seal_a7_criteria"]


def _sealed_criteria_dict(sc: SealedCriteria) -> dict:
    """The A6 report serialization, verbatim shape."""
    return {
        "crit1_threshold": sc.crit1_threshold,
        "crit2_critical_rank_p": sc.crit2_critical_rank_p,
        "crit2_inert": sc.crit2_inert,
        "crit2_s_vector": sc.crit2_s_vector,
        "crit3_critical_distance": sc.crit3_critical_distance,
        "crit3_reference_pool_size": sc.crit3_reference_pool_size,
        "crit3_calibration_d_count": sc.crit3_calibration_d_count,
        "n_gate_floor_per_arm": sc.n_gate_floor_per_arm,
    }


def alpha_pass_consistency(corpus: A7Corpus, bar_m_bits: float, family, constants: Mapping) -> dict:
    """§2.9: the decision-level α_pass consistency PUBLICATION — measured
    per-stream null pass rates under the sealed bar, replacing the retired
    "~α by construction" claim with observations. Publication only; the
    validation-rate band gate lives in the spine."""
    corpus_rates: dict[str, dict] = {}
    for stream in constants["streams"]:
        gated = corpus.gated_count(stream)
        passes = corpus.measurement_passes(stream, bar_m_bits=bar_m_bits)
        corpus_rates[stream] = {
            "gated": gated,
            "passes": passes,
            "rate": passes / gated if gated else None,
        }
    fam_gated = sum(family.gated_per_replicate)
    fam_passes = sum(family.replicate_pass_counts)
    return {
        "alpha_pass": float(constants["alpha_pass"]),
        "corpus": corpus_rates,
        "replicates": {
            "gated": fam_gated,
            "passes": fam_passes,
            "rate": fam_passes / fam_gated if fam_gated else None,
            # rule of three on the pooled-slot rate when zero passes —
            # DESCRIPTIVE, not a confidence bound: family draws cluster by
            # resampled unit and by shared per-pair-block world, so the
            # i.i.d. assumption understates the true interval (round 20)
            "rate_upper_bound_rule_of_three": (
                min(1.0, 3.0 / fam_gated) if fam_passes == 0 and fam_gated else None
            ),
            "independence_note": "slot-level bound; draws cluster by unit and block world",
        },
    }


def seal_a7_criteria(
    corpus: A7Corpus,
    cert: BarCertificate,
    *,
    batch: EventBatch,
    geom: FittedGeometry,
    base_seed: int,
    constants: Mapping = A7_CONSTANTS,
) -> dict:
    """Run the full replicate family + LOGO stability + seal, returning the
    hook-contract dict. Deterministic in (corpus, cert, constants,
    base_seed)."""
    bar = float(cert.bar_m_bits)
    k = int(constants["canary_k"])
    h = int(constants["canary_h"])
    spb = int(constants["block_slots"])
    r_total = int(constants["n_replicates"])
    mseed = int(constants["master_seed"])
    checks: list[CheckResult] = []

    # ---- fold-pool pre-validation (round 20, DeepSeek): a fold whose
    # held-out or training pool is empty is a DATA condition — the A7
    # mapping owes it a terminal verdict, not a structural raise. (The
    # volume/composition floors upstream make this near-unreachable;
    # defense-in-depth because the hook contract treats raises as
    # machinery errors.)
    rounds = tuple(sorted({r["round"] for r in corpus.rows}))
    for fold in rounds:
        other = tuple(r for r in rounds if r != fold)
        if not a7_pool_units(corpus.rows, rounds=(fold,)) or not a7_pool_units(
            corpus.rows, rounds=other
        ):
            return {
                "verdict": "terminal",
                "finding": TERMINAL_UNSTABLE,
                "checks": [
                    CheckResult(
                        "fold_pools", False, f"fold {fold}: empty LOGO train or test pool"
                    ).as_dict()
                ],
            }

    family = run_a7_replicates(
        corpus.rows,
        geom=geom,
        base_batch=batch,
        n_replicates=r_total,
        k_pairs=k,
        h_blocks=h,
        slots_per_block=spb,
        base_seed=base_seed,
        bar_m_bits=bar,
        master_seed=mseed,
    )

    # ---- exchangeability tripwire (round 20, Kimi HIGH): the f-arm
    # proposals are ⊥ worlds by sentinel construction and the bar is the
    # (1−α)-quantile of f-stream collection scores, so a bar-viable corpus
    # must reproduce ~α_pass measurement passes under fresh worlds. Zero
    # family passes alongside f-stream corpus passes means replay/scoring
    # drift — the family is NOT a valid null, and sealing would seal the
    # most sensitive crit1 possible (threshold 0). Machinery, not data:
    # raise (the same class as the unfailability guard).
    corpus_f_passes = corpus.measurement_passes("f", bar_m_bits=bar)
    if sum(family.replicate_pass_counts) == 0 and corpus_f_passes > 0:
        raise RuntimeError(
            f"A7 replay/scoring exchangeability broken: corpus is bar-viable "
            f"({corpus_f_passes} f-stream measurement passes) but the replicate "
            "family reproduced ZERO under fresh worlds — the family is not a "
            "valid null; machinery investigation required"
        )

    # ---- LOGO/LORO provisional quantities for (c)/(d)/(g) — A6 form
    # (obf_final_alpha rides ExperimentConfig's A2-frozen default 0.0240 —
    # a plain dataclass constant, seed-invariant; pinned by test)
    cfg = ExperimentConfig(k_pairs=k, h_blocks=h, slots_per_block=spb, master_seed=mseed)
    n_pc = int(constants["n_pseudo_canaries_per_fold"])
    fold_crit1: list[float] = []
    fold_crit3: list[float] = []
    fold_crit2: list[float | None] = []
    all_d_stats: list[float] = []
    for fold in rounds:
        other = tuple(r for r in rounds if r != fold)
        loro = run_a7_replicates(
            corpus.rows,
            geom=geom,
            base_batch=batch,
            n_replicates=n_pc,
            k_pairs=k,
            h_blocks=h,
            slots_per_block=spb,
            base_seed=machinery_seed(base_seed=base_seed, world="a7:logo:loro", rep_index=fold),
            bar_m_bits=bar,
            master_seed=mseed,
            rounds=other,
        )
        test = run_a7_replicates(
            corpus.rows,
            geom=geom,
            base_batch=batch,
            n_replicates=n_pc,
            k_pairs=k,
            h_blocks=h,
            slots_per_block=spb,
            base_seed=machinery_seed(base_seed=base_seed, world="a7:logo:test", rep_index=fold),
            bar_m_bits=bar,
            master_seed=mseed,
            rounds=(fold,),
        )
        fold_crit1.append(float(_crit1_threshold(loro.max_armblock_pass_counts, cfg)))
        ref = np.asarray(loro.pooled_per_event_deltas, dtype=float)
        if ref.size == 0:
            fold_crit3.append(float("nan"))
        else:
            d_stats = [
                _ks_distance(np.asarray(d, dtype=float), ref)
                for d in test.per_replicate_deltas
                if len(d)
            ]
            if len(d_stats) != n_pc:
                fold_crit3.append(float("nan"))
            else:
                all_d_stats.extend(d_stats)
                fold_crit3.append(_order_stat(d_stats, 1.0 - float(constants["alpha_crit3"])))
        cal = Crit2Calibration.calibrate(
            loro.slope_delta_vectors,
            s_min=float(constants["s_min"]),
            alpha=float(constants["alpha_crit2"]),
        )
        fold_crit2.append(cal.critical_rank_p)

    # ---- stability checks (c), (d), (e), (g) — A6 form
    checks.append(
        CheckResult("crit1_stability", len(set(fold_crit1)) == 1, f"LOGO thresholds {fold_crit1}")
    )
    valid_c3 = [v for v in fold_crit3 if not math.isnan(v)]
    if len(valid_c3) != len(fold_crit3):
        checks.append(CheckResult("crit3_stability", False, "empty fold delta pool(s)"))
    else:
        rr = check_relative_range(valid_c3, limit=float(constants["relative_range_limit"]))
        checks.append(CheckResult("crit3_stability", rr.ok, rr.detail))
    checks.append(check_concentration(family.pass_attribution, constants))
    c2_vals = [v for v in fold_crit2 if v is not None]
    if not c2_vals:
        checks.append(
            CheckResult("crit2_stability", True, "all folds INERT — consistently degenerate")
        )
    elif len(c2_vals) != len(fold_crit2):
        checks.append(CheckResult("crit2_stability", False, "mixed INERT/non-INERT folds"))
    else:
        rr2 = check_relative_range(c2_vals, limit=float(constants["relative_range_limit"]))
        checks.append(CheckResult("crit2_stability", rr2.ok, rr2.detail))
    check_dicts = [c.as_dict() for c in checks]
    if not all(c.ok for c in checks):
        # A7 §2.1: extension triggers are count/composition floors ONLY — a
        # criteria-stability failure has no legal extension path, so the
        # finding is TERMINAL at any round count (never "extend and retry").
        # The §2.9 publication rides the terminal payload too — the measured
        # rates are MOST diagnostic when the criteria die (round 20, Kimi).
        return {
            "verdict": "terminal",
            "finding": TERMINAL_UNSTABLE,
            "checks": check_dicts,
            "alpha_pass_consistency": alpha_pass_consistency(corpus, bar, family, constants),
        }

    # ---- seal (criteria exist only past every check) — A6 form
    threshold = int(_crit1_threshold(family.max_armblock_pass_counts, cfg))
    attainable_max = spb
    if threshold >= attainable_max:
        raise RuntimeError(
            f"crit1 is UNFAILABLE (threshold {threshold} >= attainable max "
            f"{attainable_max}) — amendment required"
        )
    crit2 = Crit2Calibration.calibrate(
        family.slope_delta_vectors,
        s_min=float(constants["s_min"]),
        alpha=float(constants["alpha_crit2"]),
    )
    pooled = np.asarray(family.pooled_per_event_deltas, dtype=float)
    sealed = SealedCriteria(
        crit1_threshold=threshold,
        crit2_critical_rank_p=crit2.critical_rank_p,
        crit2_inert=crit2.inert,
        crit2_s_vector=crit2.s_vector,
        crit3_critical_distance=_order_stat(all_d_stats, 1.0 - float(constants["alpha_crit3"])),
        crit3_reference_pool_size=int(pooled.size),
        crit3_calibration_d_count=len(all_d_stats),
        n_gate_floor_per_arm=int(constants["n_gate_floor_per_arm"]),
    )

    # ---- §2.6 certificate — frozen ceiling validated on the family
    lo, hi = constants["a5_n_band"]
    band_n = min(r_total, int(hi))
    promotions_band = sum(1 for p in family.decision_promotions[:band_n] if p)
    promotions_total = sum(1 for p in family.decision_promotions if p)
    certificate = a5_certificate(
        promotions_first_band=promotions_band,
        accepted_n=band_n,
        promotions_total=promotions_total,
        r_total=r_total,
        constants=constants,
    )

    structural_note: str | None = None
    if sum(family.replicate_pass_counts) == 0:
        # the corpus-viable variant of this state raised above as an
        # exchangeability breach — reaching here means the corpus ALSO has
        # zero f-stream measurement passes under the sealed bar (round 20,
        # Grok/Kimi: the old wording asserted "bar-viable" unchecked)
        structural_note = (
            "ZERO replicate passes AND zero f-stream corpus measurement "
            "passes under the sealed bar — a bar-at-ceiling / discrete-tie "
            "state, not fresh-world signal loss. crit1 seals at threshold 0 "
            "and §2.4(e) is vacuous — surfaced, not buried."
        )

    # the run-4 driver must bind against the SAME family definition; the
    # config travels with the seal so drift is assertable at bind time, and
    # the crit3 reference pool (too large to inline) is pinned by digest —
    # the family is deterministic in these inputs, so the driver recomputes
    # it and verifies byte-equality before scoring run 4 (round 20,
    # Grok/OpenAI/Kimi)
    pooled_arr = np.ascontiguousarray(pooled, dtype=np.float64)
    family_config = {
        "world": "incumbent_generated",
        "k_pairs": k,
        "h_blocks": h,
        "slots_per_block": spb,
        "n_replicates": r_total,
        "base_seed": base_seed,
        "master_seed": mseed,
        "crit1_max_over": "both_arms",
        "trend": "a7_measurement_pass_fractions_v1",
        "crit3_reference_sha256": hashlib.sha256(pooled_arr.tobytes()).hexdigest(),
    }

    return {
        "verdict": "sealed",
        "finding": None,
        "checks": check_dicts,
        "sealed_criteria": _sealed_criteria_dict(sealed),
        "certificate": certificate.as_dict(),
        # A5 does NOT gate the seal (§2.6.4 no-hostage rule) — the driver
        # must honor the certificate itself; say so machine-readably
        "a5_gates_verdict": False,
        "family_config": family_config,
        "alpha_pass_consistency": alpha_pass_consistency(corpus, bar, family, constants),
        "structural_note": structural_note,
    }


def make_a7_criteria_hook(
    *,
    batch: EventBatch,
    geom: FittedGeometry,
    base_seed: int,
    constants: Mapping = A7_CONSTANTS,
) -> Callable[[A7Corpus, BarCertificate], dict]:
    """Bind the run context into the spine's two-argument hook shape."""

    def hook(corpus: A7Corpus, cert: BarCertificate) -> dict:
        return seal_a7_criteria(
            corpus, cert, batch=batch, geom=geom, base_seed=base_seed, constants=constants
        )

    return hook
