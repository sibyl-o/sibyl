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


# ---------------- the §2.4 FORMS bound to the three A7 streams -------------


def check_a7_volume(corpus: A7Corpus, constants) -> CeilingResult:
    """§2.4(a) form over three streams: rounds window, gated floors per
    stream and total, trajectory floor per stream, unique-proposal floor
    (canonical 6-decimal identity — round-13 contract)."""
    problems: list[str] = []
    if corpus.n_rounds < int(constants["min_rounds"]):
        problems.append(f"rounds {corpus.n_rounds} < {constants['min_rounds']}")
    if corpus.n_rounds > int(constants["max_rounds"]):
        problems.append(f"rounds {corpus.n_rounds} > cap {constants['max_rounds']}")
    # note (round 18, Kimi): with three per-stream floors of 250 the 600
    # total can never be the SOLE failure (3×250 > 600) — kept as a signed
    # invariant of the table, not an independent gate
    total = sum(corpus.gated_count(s) for s in ("f", "a_own", "a_null"))
    if total < int(constants["min_gated_total"]):
        problems.append(f"gated {total} < {constants['min_gated_total']}")
    for stream in ("f", "a_own", "a_null"):
        if (gs := corpus.gated_count(stream)) < int(constants["min_gated_per_stream"]):
            problems.append(f"gated[{stream}] {gs} < {constants['min_gated_per_stream']}")
        if (tc := corpus.trajectory_count(stream)) < int(constants["min_trajectories_per_stream"]):
            problems.append(
                f"trajectories[{stream}] {tc} < {constants['min_trajectories_per_stream']}"
            )
    if (u := corpus.unique_triples(decimals=6)) < int(constants["min_unique_triples"]):
        problems.append(f"unique proposals {u} < {constants['min_unique_triples']}")
    return CeilingResult("volume", not problems, "; ".join(problems) or "floors met")


def check_a7_composition(corpus: A7Corpus, constants) -> CeilingResult:
    """§2.4(b) form over the three streams and the A7 six-class taxonomy:
    split-half stability (even vs odd collection index) + the
    no-strictly-monotone-per-round rule (via the REPAIRED helper — the
    round-3-boundary crash class stays fixed by import)."""
    from sibyl.research.rsi_experiment.a7_corpus import A7_COMPOSITION_CLASSES
    from sibyl.research.rsi_experiment.corpus_sufficiency import _strictly_monotone

    band = float(constants["composition_band_pp"]) / 100.0
    problems: list[str] = []
    for stream in ("f", "a_own", "a_null"):
        even = corpus.composition_rates(stream, collection_parity=0)
        odd = corpus.composition_rates(stream, collection_parity=1)
        for c in A7_COMPOSITION_CLASSES:
            if abs(even[c] - odd[c]) > band:
                problems.append(
                    f"{stream}/{c}: split-half |{even[c]:.3f} - {odd[c]:.3f}| > {band:.3f}"
                )
        for c, series in corpus.per_round_rates(stream).items():
            if _strictly_monotone(series):
                problems.append(f"{stream}/{c}: strictly monotone per-round trend {series}")
    return CeilingResult("composition", not problems, "; ".join(problems) or "stable")


def check_a7_constancy(corpus: A7Corpus) -> CeilingResult:
    """§2.4(f): one model snapshot + one instrument identity across the
    whole collection window — a mid-corpus change invalidates the corpus."""
    models, shas = corpus.model_ids(), corpus.instrument_shas()
    ok = len(models) == 1 and len(shas) == 1
    return CeilingResult(
        "instrument_constancy",
        ok,
        f"model_ids={sorted(models)} instrument_shas={sorted(shas)}",
    )
