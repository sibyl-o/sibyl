"""A7 pass bar — the immutable partition, exact estimator, BarCertificate.

Amendment §2.2 (IN FORCE, 2026-08-21, v2.1):

- Every (round, unit, block) cell — INCLUDING extension rounds — is
  pre-assigned to BAR-TRAINING or VALIDATION by a seeded pure function
  (2:1 target). Validation cells never enter the reference under any
  path.
- ``bar_M`` = the smallest reference value b with #{S_i > b} ≤ ⌊α·n_ref⌋
  (strict-exceedance ties), over the f-stream's ring-eligible gated S in
  BAR-TRAINING cells only.
- The BarCertificate carries a block-bootstrap CI at the TRAJECTORY
  grain (a trajectory's two blocks share the generator's feedback
  history — the atomic cluster) and the arm-stratified per-stream pass
  table over VALIDATION cells.
- Extension triggers are COUNT/COMPOSITION floors only — never any
  statistic of S or pass events (the optional-stopping channel on the
  calibrator stays closed by the signature itself).
- Cap exhaustion with unmet preconditions is TERMINAL_NON_POWERABLE:
  no seal, no discretion.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from fractions import Fraction

from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

TERMINAL_NON_POWERABLE = "terminal_non_powerable"

#: bootstrap resamples for the certificate CI — report precision, not a
#: decision threshold; recorded here so the freeze record pins it
BAR_BOOTSTRAP_B = 1000


def bar_partition(master: int, *, rnd: int, cidx: int, block: int) -> str:
    """Immutable seeded 2:1 assignment. A pure function of the cell index
    and the master seed, so extension rounds are pre-assigned by
    construction and no collection outcome can ever influence membership."""
    digest = hashlib.blake2b(
        f"a7-partition:{master}:{rnd}:{cidx}:{block}".encode(), digest_size=8
    ).digest()
    # big-endian byte order pinned for independent reproduction (round 16)
    return "train" if int.from_bytes(digest, "big") % 3 < 2 else "validation"


def bar_quantile(s_values: list[float], *, alpha: float) -> float:
    """The §2.2 exact estimator: the smallest reference VALUE b such that
    #{S_i > b} ≤ ⌊α·n⌋, ties counted by strict exceedance.

    ⌊α·n⌋ is computed in RATIONAL arithmetic (round 16, Kimi): for α whose
    double sits below its decimal value (0.15, 0.3, …) the float product
    can round under an exact integer and silently shrink the allowance by
    one — invisible at the signed α=0.10 but non-conformant in general."""
    if not s_values:
        raise ValueError("bar_quantile: empty reference set")
    allow = int(Fraction(str(alpha)) * len(s_values))
    for v in sorted(s_values):
        if sum(1 for s in s_values if s > v) <= allow:
            return float(v)
    raise AssertionError("unreachable: the maximum has zero strict exceeders")


@dataclass(frozen=True)
class BarCertificate:
    """Sealed once at derive time; a constant of the lineage thereafter."""

    bar_m_bits: float
    n_ref: int
    n_blocks_ref: int
    block_bootstrap_ci: tuple[float, float]
    per_stream_pass: dict[str, float]
    #: the CONFIGURED α (input parameter recorded for the record) — never an
    #: empirical rate; the ref exceedance is ≤ α by estimator construction
    alpha_pass: float
    #: §2.7 v2 band: the f-VALIDATION pass rate implied by each bootstrap
    #: bar, [2.5%, 97.5%] — the cluster-honest replacement for v1's
    #: binomial band; gates f-validation ONLY (v2.1)
    validation_rate_band: tuple[float, float] = (0.0, 1.0)
    corpus_sha256: str | None = None  # stamped by the seal step (P-A7-5)


def _ref_scores(rows: dict, master: int) -> dict[tuple[int, int], list[float]]:
    """f-stream ring-eligible gated S in BAR-TRAINING cells, grouped by
    TRAJECTORY (round, unit) — the bootstrap's atomic cluster."""
    by_traj: dict[tuple[int, int], list[float]] = {}
    for r in rows.values():
        if r.get("stream") != "f" or r.get("status") != "gated_scored":
            continue
        if (
            bar_partition(master, rnd=r["round"], cidx=r["collection_index"], block=r["block"])
            != "train"
        ):
            continue
        by_traj.setdefault((r["round"], r["collection_index"]), []).append(float(r["score_s_bits"]))
    return by_traj


def derive_bar(rows: dict, *, alpha: float, master_seed: int) -> BarCertificate:
    """Compute the sealed bar + certificate from committed rows. Reference
    scope: f-stream, bar-training cells only (pinned by the poisoning
    test). The CI resamples TRAJECTORIES (clusters) with replacement,
    B = BAR_BOOTSTRAP_B, seeded from the master seed — deterministic."""
    by_traj = _ref_scores(rows, master_seed)
    ref = [s for scores in by_traj.values() for s in scores]
    if not ref:
        raise ValueError("derive_bar: empty f-stream bar-training reference")
    bar = bar_quantile(ref, alpha=alpha)
    n_blocks = sum(
        1
        for r in rows.values()
        if r.get("stream") == "f"
        and r.get("status") == "gated_scored"
        and bar_partition(master_seed, rnd=r["round"], cidx=r["collection_index"], block=r["block"])
        == "train"
        and r["slot"] == 0  # count distinct cells via their first slot
    ) or len(by_traj)
    # trajectory-grain bootstrap CI
    rng = random.Random(
        int.from_bytes(
            hashlib.blake2b(f"a7-bar-boot:{master_seed}".encode(), digest_size=8).digest(), "big"
        )
    )
    trajs = list(by_traj.values())
    boots: list[float] = []
    for _ in range(BAR_BOOTSTRAP_B):
        sample: list[float] = []
        for _ in range(len(trajs)):
            sample.extend(trajs[rng.randrange(len(trajs))])
        boots.append(bar_quantile(sample, alpha=alpha))
    boots.sort()
    ci = (boots[int(0.025 * len(boots))], boots[int(0.975 * len(boots)) - 1])
    # arm-stratified pass table over VALIDATION cells (v2.1: measured
    # re-baseline inputs — the coherent null may legitimately exceed α)
    per_stream: dict[str, float] = {}
    for stream in ("f", "a_own", "a_null"):
        gated = [
            r
            for r in rows.values()
            if r.get("stream") == stream
            and r.get("status") == "gated_scored"
            and bar_partition(
                master_seed, rnd=r["round"], cidx=r["collection_index"], block=r["block"]
            )
            == "validation"
        ]
        if gated:
            per_stream[stream] = sum(1 for r in gated if float(r["score_s_bits"]) > bar) / len(
                gated
            )
        else:
            per_stream[stream] = 0.0
    ci_lo = min(ci[0], bar)
    ci_hi = max(ci[1], bar)
    # the §2.7 validation band: the f-VALIDATION pass rate implied by each
    # bootstrap bar (cluster-honest by construction — the band inherits the
    # trajectory-grain resampling)
    f_val_scores = [
        float(r["score_s_bits"])
        for r in rows.values()
        if r.get("stream") == "f"
        and r.get("status") == "gated_scored"
        and bar_partition(master_seed, rnd=r["round"], cidx=r["collection_index"], block=r["block"])
        == "validation"
    ]
    if not f_val_scores:
        # round 17 (five legs convergent): a vacuous band would certify
        # anything — a gate enforces its own precondition, never relies on
        # a floor wired in a different layer
        raise ValueError(
            "derive_bar: no gated f-validation scores — cannot derive the "
            "validation band (an all-abstain validation stream satisfies "
            "block floors but yields nothing to gate on)"
        )
    # per-replicate rate = exceedances of the FIXED observed validation
    # scores under that replicate's bar (round 17, Kimi: convention pinned
    # — the denominator never resamples, so no per-replicate 0/0 exists)
    rates = sorted(sum(1 for s in f_val_scores if s > b) / len(f_val_scores) for b in boots)
    band = (rates[int(0.025 * len(rates))], rates[int(0.975 * len(rates)) - 1])
    return BarCertificate(
        bar_m_bits=bar,
        n_ref=len(ref),
        n_blocks_ref=n_blocks,
        block_bootstrap_ci=(ci_lo, ci_hi),
        per_stream_pass=per_stream,
        alpha_pass=alpha,
        validation_rate_band=band,
    )


def extension_triggers(
    *,
    n_ref: int,
    n_train_blocks: int,
    n_validation_blocks_min_per_stream: int,
    duplicate_share: float,
) -> list[str]:
    """The ONLY quantities that may drive an extension decision — counts
    and composition shares, never any statistic of S or of pass events
    (§2.2 v2: the optional-stopping channel on the calibrator is closed
    by this signature). Returns the named floors currently unmet."""
    reasons: list[str] = []
    if n_ref < int(A7_CONSTANTS["min_ref_gated"]):
        reasons.append("n_ref_below_floor")
    if n_train_blocks < int(A7_CONSTANTS["min_bar_training_blocks"]):
        reasons.append("train_blocks_below_floor")
    if n_validation_blocks_min_per_stream < int(A7_CONSTANTS["min_validation_blocks_per_stream"]):
        reasons.append("validation_blocks_below_floor")
    if duplicate_share > float(A7_CONSTANTS["duplicate_share_ceiling"]):
        reasons.append("duplicate_share_above_ceiling")
    return reasons


def oos_viability(rows: dict, *, bar_m_bits: float, master_seed: int) -> int:
    """The §2.5-analog viability count, OUT-OF-SAMPLE by construction:
    measurement passes (S > bar) among the f-stream's VALIDATION cells."""
    return sum(
        1
        for r in rows.values()
        if r.get("stream") == "f"
        and r.get("status") == "gated_scored"
        and bar_partition(master_seed, rnd=r["round"], cidx=r["collection_index"], block=r["block"])
        == "validation"
        and float(r["score_s_bits"]) > bar_m_bits
    )
