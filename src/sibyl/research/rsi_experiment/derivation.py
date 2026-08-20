"""A6 criteria derivation — the frozen mechanical function
``corpus → {sufficiency verdicts, crit1/2/3, viability, §2.6 certificate}``
(amendment §2.3–§2.6, plan phase C3).

This module IS the mapping the §2.7 firewall freezes: thresholds are a
pure function of the sealed corpus + this code + the §2.8 constants. The
frozen evaluation order (§2.4): (a)/(b)/(f) [extendable] → §2.5 viability
[not extendable; below the floor: derivation completes for the REPORT,
run 4 does not launch, terminal "endpoint inviable"] → (c)/(d)/(e)/(g)
[extendable]. LOGO quantities computed for (c)/(d)/(g) are PROVISIONAL —
sealed criteria exist only after every check passes.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np

from sibyl.research.rsi_experiment.corpus import Corpus
from sibyl.research.rsi_experiment.corpus_sufficiency import (
    CheckResult,
    check_composition,
    check_concentration,
    check_instrument_constancy,
    check_relative_range,
    check_volume,
    evaluate_viability,
)
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import FittedGeometry
from sibyl.research.rsi_experiment.llm_nulls import run_llm_null_replicates
from sibyl.research.rsi_experiment.state import ExperimentConfig

__all__ = [
    "A5Certificate",
    "DerivationReport",
    "SealedCriteria",
    "a5_certificate",
    "derive",
]

TERMINAL_INVIABLE = "pass_fraction_endpoint_inviable_at_feasible_scale"
TERMINAL_UNSTABLE = "null_family_unstable_at_feasible_scale"


def _order_stat(values: list[float], q: float) -> float:
    """§2.8 empirical quantile convention: the ⌈q·N⌉-th order statistic
    (1-indexed), no interpolation — conservative and deterministic."""
    if not values:
        raise ValueError("empty sample for order statistic")
    s = sorted(values)
    k = math.ceil(q * len(s))
    return s[max(0, min(len(s), k) - 1)]


def _crit1_threshold(counts: list[float], config: ExperimentConfig) -> int:
    """crit1: 95th-percentile order statistic of max arm-block REPLICATE
    pass counts. Module-level so the failability mutation test can patch it."""
    del config
    return int(_order_stat(counts, 0.95))


@dataclass(frozen=True)
class Crit2Calibration:
    """crit2 (§2.3): component statistics T_mean = |mean(δ)| and
    T_max = max|δ_i|/s_i over the replicate family, combined as the
    calibrated MINIMUM of the two component rank-p's — equivalently the
    calibrated maximum of the two component STATISTICS: the UNION
    alternative (Tippett combiner), which flags an observation extreme in
    EITHER the global-drift or the single-pair sense. (A6 §2.3 erratum,
    recorded in §4: the phrase "max of the two rank-p's" was a
    p-space/T-space transcription slip of the adjudicated "calibrated
    maximum of two statistics" — an intersection test could never flag a
    pure global-drift effect, defeating the two-component design.)
    Multiplicity is handled natively by calibrating the min-p's own
    replicate distribution.

    Rank-p convention (conformal, self-inclusive): p_i = #{j: T_j ≥ T_i}
    / (R + 1) — the self-count IS the plus-one, making a calibration
    member's p exactly exchangeable with run-4's external scoring
    p_obs = (1 + #{family ≥ T_obs}) / (R + 1). Unique max ⇒ 1/(R+1);
    full tie ⇒ R/(R+1)."""

    s_vector: list[float]  # per-pair replicate SD, floored at s_min
    m_family: list[float]  # per-replicate combined statistic M_r
    critical_rank_p: float | None  # largest c with P(M ≤ c) ≤ α; None ⇒ INERT
    inert: bool

    @staticmethod
    def calibrate(vectors: list[list[float]], *, s_min: float, alpha: float) -> Crit2Calibration:
        arr = np.asarray(vectors, dtype=float)
        r = arr.shape[0]
        s = np.maximum(arr.std(axis=0, ddof=1) if r > 1 else np.zeros(arr.shape[1]), s_min)
        t_mean = np.abs(arr.mean(axis=1))
        t_max = np.abs(arr / s).max(axis=1)
        # conformal rank-p: self-inclusive ≥-count over (R+1) — no extra +1
        # on top of self (PR #1928 review, Grok: double-counting shifted every
        # p by 1/(R+1) and broke exchangeability with external scoring)
        p_mean = np.array([int((t_mean >= t_mean[i]).sum()) / (r + 1) for i in range(r)])
        p_max = np.array([int((t_max >= t_max[i]).sum()) / (r + 1) for i in range(r)])
        m = np.minimum(p_mean, p_max)  # UNION: extreme ⇔ SMALL rank-p on either
        m_family = sorted(float(v) for v in m)
        # rejection region {M ≤ c}: the largest observed c with empirical
        # mass ≤ α; if even the minimum's mass exceeds α, no region exists.
        critical: float | None = None
        for c in sorted(set(m_family)):
            mass = sum(1 for v in m_family if v <= c) / r
            if mass <= alpha:
                critical = c
            else:
                break
        return Crit2Calibration(
            s_vector=[float(v) for v in s],
            m_family=m_family,
            critical_rank_p=critical,
            inert=critical is None,
        )


@dataclass(frozen=True)
class SealedCriteria:
    crit1_threshold: int
    crit2_critical_rank_p: float | None
    crit2_inert: bool
    crit2_s_vector: list[float]
    crit3_critical_distance: float
    #: size of the pooled per-event delta pool run-4's KS will compare
    #: AGAINST (the full family's deltas — the actual reference pool)
    crit3_reference_pool_size: int
    #: number of LOGO pseudo-canary D statistics the critical value was
    #: calibrated FROM (a different object than the reference pool —
    #: PR #1928 review, DeepSeek's confusion made the distinction explicit)
    crit3_calibration_d_count: int
    n_gate_floor_per_arm: int


@dataclass(frozen=True)
class A5Certificate:
    """§2.6: the frozen ceiling validated (never re-derived) against the
    LLM-null family. Band form matters: k=4 at n=195 is INSIDE."""

    k: int
    accepted_n: int
    promotions_total: int
    r_total: int
    satisfiable: bool
    inert: bool

    def as_dict(self) -> dict:
        return {
            "k": self.k,
            "accepted_n": self.accepted_n,
            "promotions_total": self.promotions_total,
            "r_total": self.r_total,
            "satisfiable": self.satisfiable,
            "inert": self.inert,
        }


def a5_certificate(
    *,
    promotions_first_band: int,
    accepted_n: int,
    promotions_total: int,
    r_total: int,
    constants: Mapping,
) -> A5Certificate:
    lo, hi = constants["a5_n_band"]
    if not (int(lo) <= accepted_n <= int(hi)):
        raise ValueError(
            f"accepted replicate count {accepted_n} outside the frozen band "
            f"[{lo}, {hi}] — the certificate cannot be issued"
        )
    ceiling_k = int(constants["a5_ceiling_k"])
    inert = promotions_total == 0  # across ALL R — the rate is unidentifiable
    satisfiable = (not inert) and promotions_first_band <= ceiling_k
    return A5Certificate(
        k=promotions_first_band,
        accepted_n=accepted_n,
        promotions_total=promotions_total,
        r_total=r_total,
        satisfiable=satisfiable,
        inert=inert,
    )


@dataclass
class DerivationReport:
    corpus_sha256: str
    config_hash: str
    constants: dict
    checks: dict[str, dict] = field(default_factory=dict)
    viable: bool = False
    run4_launch: bool = False
    terminal_finding: str | None = None
    crit1_rate_upper_bound: float | None = None
    crit1_canary_flag_probability: float | None = None
    crit1_expected_canary_gated: int | None = None
    sealed_criteria: SealedCriteria | None = None
    certificate: A5Certificate | None = None
    structural_note: str | None = None

    def as_dict(self) -> dict:
        return {
            "corpus_sha256": self.corpus_sha256,
            "config_hash": self.config_hash,
            "constants": {
                k: list(v) if isinstance(v, tuple) else v for k, v in self.constants.items()
            },
            "checks": self.checks,
            "viable": self.viable,
            "run4_launch": self.run4_launch,
            "terminal_finding": self.terminal_finding,
            "crit1_rate_upper_bound": self.crit1_rate_upper_bound,
            "crit1_canary_flag_probability": self.crit1_canary_flag_probability,
            "crit1_expected_canary_gated": self.crit1_expected_canary_gated,
            "sealed_criteria": None
            if self.sealed_criteria is None
            else {
                "crit1_threshold": self.sealed_criteria.crit1_threshold,
                "crit2_critical_rank_p": self.sealed_criteria.crit2_critical_rank_p,
                "crit2_inert": self.sealed_criteria.crit2_inert,
                "crit2_s_vector": self.sealed_criteria.crit2_s_vector,
                "crit3_critical_distance": self.sealed_criteria.crit3_critical_distance,
                "crit3_reference_pool_size": self.sealed_criteria.crit3_reference_pool_size,
                "crit3_calibration_d_count": self.sealed_criteria.crit3_calibration_d_count,
                "n_gate_floor_per_arm": self.sealed_criteria.n_gate_floor_per_arm,
            },
            "certificate": None if self.certificate is None else self.certificate.as_dict(),
            "structural_note": self.structural_note,
        }


def _ks_distance(a: np.ndarray, b: np.ndarray) -> float:
    from scipy.stats import ks_2samp

    return float(ks_2samp(a, b).statistic)


def _record(report: DerivationReport, res: CheckResult) -> bool:
    report.checks[res.name] = res.as_dict()
    return res.ok


def derive(
    corpus: Corpus,
    batch: EventBatch,
    geom: FittedGeometry,
    config: ExperimentConfig,
    constants: Mapping,
    *,
    k_pairs: int,
    h_blocks: int,
    base_seed: int,
) -> DerivationReport:
    """The frozen derivation. Deterministic in (corpus, config, constants,
    base_seed); every stochastic stream derives from ``base_seed``."""
    report = DerivationReport(
        corpus_sha256=corpus.snapshot_sha256,
        config_hash=config.config_hash(),
        constants=dict(constants),
    )

    # ---- frozen order, stage 1: (a) volume, (b) composition, (f) constancy
    ok_a = _record(report, check_volume(corpus, constants))
    ok_b = _record(report, check_composition(corpus, constants))
    ok_f = _record(report, check_instrument_constancy(corpus))
    stage1_ok = ok_a and ok_b and ok_f

    # ---- crit1 zero-pass uncertainty bounds — published on EVERY report,
    # LITERALLY (g == 0 publishes explicit degenerate values; the rate bound
    # is capped at 1.0 so sparse corpora never emit a "probability" > 1;
    # n_g uses ceil — a conservative upper input, never banker's round)
    g = corpus.gated_count()
    total_canary_slots = k_pairs * 2 * h_blocks * config.slots_per_block
    if g > 0:
        rate_ub = min(1.0, 3.0 / g)  # rule of three, capped
        n_g = math.ceil(corpus.gated_fraction() * total_canary_slots)
        report.crit1_rate_upper_bound = rate_ub
        report.crit1_expected_canary_gated = n_g
        # the canary-LEVEL number — NOT the rate; orders of magnitude larger
        report.crit1_canary_flag_probability = 1.0 - (1.0 - rate_ub) ** n_g
    else:
        report.crit1_rate_upper_bound = 1.0
        report.crit1_expected_canary_gated = 0
        report.crit1_canary_flag_probability = 1.0

    # ---- frozen order, stage 2: §2.5 viability (NOT extendable)
    viability = evaluate_viability(corpus, constants)
    _record(report, viability)
    report.viable = viability.ok
    if not viability.ok:
        report.run4_launch = False
        report.terminal_finding = TERMINAL_INVIABLE
        report.structural_note = (
            "With a (near-)zero-pass null the main experiment's primary trend "
            "statistic (pass-fraction slopes) is structurally weak for this "
            "gate + generator combination: feedback-driven improvement that "
            "does not cross the gate's pass boundary is invisible to it. "
            "Forward path: INSTRUMENT-lane amendment (gate, prompt, or "
            "proposal space), not further criteria-lane recalibration."
        )
        return report
    if not stage1_ok:
        # extendable failures: the collector owns extension (§2.1); this
        # function refuses sealing and names the failed checks. AT the
        # feasible-scale cap there is no legal extension left — the finding
        # is TERMINAL (PR #1928 review, Kimi: the exit-code contract must
        # not tell the operator "extend" when §2.1 forbids it).
        report.run4_launch = False
        report.terminal_finding = (
            TERMINAL_UNSTABLE if corpus.n_rounds >= int(constants["max_rounds"]) else None
        )
        return report

    # ---- full replicate family (R exact, §2.8)
    r_total = int(constants["n_replicates"])
    decimals = int(constants["triple_round_decimals"])
    family = run_llm_null_replicates(
        corpus,
        batch,
        geom,
        config,
        n_replicates=r_total,
        k_pairs=k_pairs,
        h_blocks=h_blocks,
        base_seed=base_seed,
        triple_decimals=decimals,
    )

    # ---- LOGO/LORO provisional quantities for (c)/(d)/(g)
    n_pc = int(constants["n_pseudo_canaries_per_fold"])
    fold_crit1: list[float] = []
    fold_crit3: list[float] = []
    fold_crit2: list[float | None] = []
    all_d_stats: list[float] = []
    for fold in corpus.rounds:
        other = tuple(r for r in corpus.rounds if r != fold)
        loro = run_llm_null_replicates(
            corpus,
            batch,
            geom,
            config,
            n_replicates=n_pc,
            k_pairs=k_pairs,
            h_blocks=h_blocks,
            base_seed=base_seed + 1_000 + fold,
            rounds=other,
        )
        test = run_llm_null_replicates(
            corpus,
            batch,
            geom,
            config,
            n_replicates=n_pc,
            k_pairs=k_pairs,
            h_blocks=h_blocks,
            base_seed=base_seed + 2_000 + fold,
            rounds=(fold,),
        )
        fold_crit1.append(float(_crit1_threshold(loro.max_armblock_pass_counts, config)))
        # ref guarded BEFORE any KS call (an empty reference must fail (d)
        # as an extendable insufficiency, never crash as a structural error),
        # and a fold seals only with EXACTLY n_pc distances — an empty
        # pseudo-canary shortening the calibration family would condition
        # the D distribution on nonemptiness (PR #1928 review, OpenAI/GLM)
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

    # ---- frozen order, stage 3: (c), (d), (e), (g)
    ok_c = _record(
        report,
        CheckResult(
            "crit1_stability",
            len(set(fold_crit1)) == 1,
            f"LOGO thresholds {fold_crit1}",
        ),
    )
    valid_c3 = [v for v in fold_crit3 if not math.isnan(v)]
    if len(valid_c3) != len(fold_crit3):
        ok_d = _record(report, CheckResult("crit3_stability", False, "empty fold delta pool(s)"))
    else:
        rr = check_relative_range(valid_c3, limit=float(constants["relative_range_limit"]))
        ok_d = _record(report, CheckResult("crit3_stability", rr.ok, rr.detail))
    ok_e = _record(report, check_concentration(family.pass_attribution, constants))
    c2_vals = [v for v in fold_crit2 if v is not None]
    if not c2_vals:
        ok_g = _record(
            report,
            CheckResult("crit2_stability", True, "all folds INERT — consistently degenerate"),
        )
    elif len(c2_vals) != len(fold_crit2):
        ok_g = _record(
            report,
            CheckResult("crit2_stability", False, "mixed INERT/non-INERT folds"),
        )
    else:
        rr2 = check_relative_range(c2_vals, limit=float(constants["relative_range_limit"]))
        ok_g = _record(report, CheckResult("crit2_stability", rr2.ok, rr2.detail))
    if not (ok_c and ok_d and ok_e and ok_g):
        report.run4_launch = False
        # extendable below the cap; TERMINAL at the feasible-scale ceiling
        report.terminal_finding = (
            TERMINAL_UNSTABLE if corpus.n_rounds >= int(constants["max_rounds"]) else None
        )
        return report

    # ---- seal (criteria exist only past every check)
    threshold = _crit1_threshold(family.max_armblock_pass_counts, config)
    attainable_max = config.slots_per_block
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
    report.sealed_criteria = SealedCriteria(
        crit1_threshold=threshold,
        crit2_critical_rank_p=crit2.critical_rank_p,
        crit2_inert=crit2.inert,
        crit2_s_vector=crit2.s_vector,
        # the sealed critical value comes from the POOLED fold D distribution
        # (all pseudo-canary distances across folds), per §2.3
        crit3_critical_distance=_order_stat(all_d_stats, 1.0 - float(constants["alpha_crit3"])),
        crit3_reference_pool_size=int(pooled.size),
        crit3_calibration_d_count=len(all_d_stats),
        n_gate_floor_per_arm=int(constants["n_gate_floor_per_arm"]),
    )

    # ---- §2.6 certificate: frozen ceiling validated on the family
    lo, hi = constants["a5_n_band"]
    band_n = min(r_total, int(hi))
    promotions_band = sum(1 for p in family.decision_promotions[:band_n] if p)
    promotions_total = sum(1 for p in family.decision_promotions if p)
    report.certificate = a5_certificate(
        promotions_first_band=promotions_band,
        accepted_n=band_n,
        promotions_total=promotions_total,
        r_total=r_total,
        constants=constants,
    )
    if sum(family.replicate_pass_counts) == 0:
        report.structural_note = (
            "ZERO replicate passes despite a viable corpus: collection-basis "
            "pass events did not reproduce under fresh worlds/seeds. crit1 "
            "seals at threshold 0 and §2.4(e) is vacuous — surfaced per the "
            "PR #1928 adjudication, not buried."
        )
    elif report.viable and corpus.collection_passes() < 2 * int(
        constants["viability_floor_collection_passes"]
    ):
        report.structural_note = (
            "Near-floor pass count: pass-fraction slopes are measurable but "
            "weakly supported — surfaced per §2.5 before block 1."
        )
    report.run4_launch = True  # A5 certificate governs BLOCK 1 (§2.6.4
    # no-hostage rule) — an unsatisfiable or INERT certificate never blocks
    # the run-4 canary itself
    return report
