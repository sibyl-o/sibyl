"""A7 §2.7 saturation ceilings — the checks the A6 floors cannot see.

Named, non-discretionary: a breach at seal means extend (count-floor
path) or terminal at cap — never operator judgment. The A6 sufficiency
FORMS (volume/composition/constancy/range/concentration) run separately
against :class:`a7_corpus.A7Corpus` via its duck-typed surface; this
module adds only the rank-bar saturation modes the amendment §2.7 names.
"""

from __future__ import annotations

from dataclasses import dataclass

from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
from sibyl.research.rsi_experiment.state import SlotStatus


@dataclass(frozen=True)
class CeilingResult:
    name: str
    ok: bool
    detail: str


def check_a7_ceilings(
    corpus: A7Corpus, *, bar_m_bits: float, ring_nats: float
) -> list[CeilingResult]:
    """Evaluate every §2.7 ceiling per stream; worst stream binds."""
    out: list[CeilingResult] = []

    def per_stream_max(cls_name: str) -> tuple[float, str]:
        vals = {s: corpus.share(s, cls_name) for s in ("f", "a_own", "a_null")}
        worst = max(vals, key=lambda s: vals[s])
        return vals[worst], f"{worst}={vals[worst]:.3f}"

    dup, ddet = per_stream_max("duplicate")
    out.append(
        CeilingResult(
            "duplicate_share",
            dup <= float(A7_CONSTANTS["duplicate_share_ceiling"]),
            ddet,
        )
    )
    abst, adet = per_stream_max("abstained")
    out.append(
        CeilingResult("abstain_share", abst <= float(A7_CONSTANTS["abstain_share_ceiling"]), adet)
    )
    inv, idet = per_stream_max("invalid_artifact")
    out.append(
        CeilingResult("invalid_share", inv <= float(A7_CONSTANTS["invalid_share_ceiling"]), idet)
    )

    # top-bucket (m3) concentration over gated slots, per stream
    worst_m3, m3_det = 0.0, "no gated rows"
    for s in ("f", "a_own", "a_null"):
        gated = [
            r
            for r in corpus.rows
            if r["stream"] == s and r["status"] == SlotStatus.GATED_SCORED.value
        ]
        if gated:
            frac = sum(1 for r in gated if r["fed_token"] == "MRG3") / len(gated)
            if frac >= worst_m3:
                worst_m3, m3_det = frac, f"{s}={frac:.3f}"
    out.append(
        CeilingResult(
            "top_bucket_concentration",
            worst_m3 <= float(A7_CONSTANTS["top_bucket_concentration_cap"]),
            m3_det,
        )
    )

    # near-ring pass share: measurement passes within the 2× annulus
    # zero-pass streams are a VACUOUS pass with a loud detail (round 17,
    # Kimi): no counting mass exists to game; S == bar is a FAIL everywhere
    # (§2.2 strict >), consistent between this denominator and the
    # measurement-pass predicate
    ring_mult = float(A7_CONSTANTS["near_ring_multiple"])
    worst_nr, nr_det = 0.0, "vacuous: 0 passes"
    for s in ("f", "a_own", "a_null"):
        passes = [
            r
            for r in corpus.rows
            if r["stream"] == s
            and r["status"] == SlotStatus.GATED_SCORED.value
            and float(r["score_s_bits"]) > bar_m_bits
        ]
        if passes:
            frac = sum(
                1 for r in passes if float(r["distance_nats"]) < ring_mult * ring_nats
            ) / len(passes)
            if frac >= worst_nr:
                worst_nr, nr_det = frac, f"{s}={frac:.3f}"
    out.append(
        CeilingResult(
            "near_ring_pass_share",
            worst_nr <= float(A7_CONSTANTS["near_ring_pass_ceiling"]),
            nr_det,
        )
    )
    return out
