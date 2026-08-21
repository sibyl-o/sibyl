"""A6 §2.4 corpus-sufficiency checks + the §2.5 viability launch gate.

All mechanical, no operator judgment in any trigger. Functions take the
constants MAPPING as a parameter so the check logic is testable at
miniature scale; the real values live in
:mod:`sibyl.research.rsi_experiment.a6_constants` and are pinned by test.

The frozen evaluation ORDER (§2.4) is enforced by
:func:`sibyl.research.rsi_experiment.derivation.derive`, not here:
(a)/(b)/(f) [extendable] → §2.5 viability [NOT extendable] →
(c)/(d)/(e)/(g) [extendable].
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from statistics import median

from sibyl.research.rsi_experiment.corpus import COMPOSITION_CLASSES, Corpus

__all__ = [
    "CheckResult",
    "check_composition",
    "check_concentration",
    "check_instrument_constancy",
    "check_relative_range",
    "check_volume",
    "evaluate_viability",
]


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def check_volume(corpus: Corpus, constants: Mapping) -> CheckResult:
    """§2.4(a) — COLLECTION-basis volume floors (zero slack at the round
    minimum is intentional: one incomplete trajectory forces a round)."""
    problems: list[str] = []
    if corpus.n_rounds < int(constants["min_rounds"]):
        problems.append(f"rounds {corpus.n_rounds} < {constants['min_rounds']}")
    if corpus.n_rounds > int(constants["max_rounds"]):
        problems.append(f"rounds {corpus.n_rounds} > cap {constants['max_rounds']}")
    if (g := corpus.gated_count()) < int(constants["min_gated_total"]):
        problems.append(f"gated {g} < {constants['min_gated_total']}")
    for stream in ("f", "a_null"):
        if (gs := corpus.gated_count(stream)) < int(constants["min_gated_per_stream"]):
            problems.append(f"gated[{stream}] {gs} < {constants['min_gated_per_stream']}")
        if (t := corpus.trajectory_count(stream)) < int(constants["min_trajectories_per_stream"]):
            problems.append(
                f"trajectories[{stream}] {t} < {constants['min_trajectories_per_stream']}"
            )
    # hard-index on the frozen, startup-asserted table — a missing key must
    # fail fast, never default (PR #1928 review, Kimi)
    decimals = int(constants["triple_round_decimals"])
    if (u := corpus.unique_triples(decimals=decimals)) < int(constants["min_unique_triples"]):
        problems.append(f"unique triples {u} < {constants['min_unique_triples']}")
    return CheckResult("volume", not problems, "; ".join(problems) or "floors met")


def _strictly_monotone(series: list[float]) -> bool:
    # pairwise zip is INHERENTLY length-mismatched (series[1:] is one
    # shorter) — strict=True here raised ValueError exactly when the series
    # WAS monotone, because all() only reaches zip exhaustion on the
    # all-True path (gmk round-3 boundary, 2026-08-21)
    if len(series) < 2:
        return False
    inc = all(b > a for a, b in zip(series, series[1:]))
    dec = all(b < a for a, b in zip(series, series[1:]))
    return inc or dec


def check_composition(corpus: Corpus, constants: Mapping) -> CheckResult:
    """§2.4(b) — split-half stability over ALL FIVE ITT composition classes
    per stream (split = even vs odd trajectory collection index) plus the
    no-strictly-monotone-per-round-trend rule."""
    band = float(constants["composition_band_pp"]) / 100.0
    problems: list[str] = []
    for stream in ("f", "a_null"):
        even = corpus.composition_rates(stream, collection_parity=0)
        odd = corpus.composition_rates(stream, collection_parity=1)
        for c in COMPOSITION_CLASSES:
            if abs(even[c] - odd[c]) > band:
                problems.append(
                    f"{stream}/{c}: split-half |{even[c]:.3f} - {odd[c]:.3f}| > {band:.3f}"
                )
        for c, series in corpus.per_round_rates(stream).items():
            if _strictly_monotone(series):
                problems.append(f"{stream}/{c}: strictly monotone per-round trend {series}")
    return CheckResult("composition", not problems, "; ".join(problems) or "stable")


def check_instrument_constancy(corpus: Corpus) -> CheckResult:
    """§2.4(f) — pinned model snapshot + instrument version constant across
    the whole collection window (a mid-corpus change invalidates the corpus)."""
    models, shas = corpus.model_ids(), corpus.instrument_shas()
    ok = len(models) == 1 and len(shas) == 1
    return CheckResult(
        "instrument_constancy",
        ok,
        f"model_ids={sorted(models)} instrument_shas={sorted(shas)}",
    )


def check_relative_range(values: list[float], *, limit: float) -> CheckResult:
    """§2.4(d)/(g) — (max − min) / median across LOGO folds ≤ limit. A zero
    or negative median FAILS (routes to insufficiency, never divides)."""
    if not values:
        return CheckResult("relative_range", False, "no fold values")
    med = median(values)
    if med <= 0:
        return CheckResult("relative_range", False, f"non-positive median {med}")
    rel = (max(values) - min(values)) / med
    return CheckResult("relative_range", rel <= limit, f"relative range {rel:.4f} vs limit {limit}")


def check_concentration(pass_attribution: Counter | dict, constants: Mapping) -> CheckResult:
    """§2.4(e) — REPLICATE-basis pass concentration: no single unique
    parameter triple may own more than the cap's share of replicate passes
    (a null dominated by one boundary triple is a bootstrap-of-a-handful
    artifact). Vacuously true only when there are zero replicate passes —
    which the §2.4 frozen order makes unreachable (viability gates first)."""
    total = sum(pass_attribution.values())
    if total == 0:
        # vacuous truth is the LITERAL §2.4(e) reading (no triple contributes
        # anything). Deliberately NOT a failure: an extendable fail here would
        # be retry-until-viable in disguise — extension can no more
        # manufacture replicate passes than it could manufacture §2.5
        # viability. The loud detail + derive()'s structural note carry the
        # signal instead (PR #1928 review adjudication).
        return CheckResult(
            "concentration",
            True,
            "ZERO replicate passes despite a viable corpus — collection-basis "
            "pass events did not reproduce under fresh worlds/seeds; crit1 "
            "will seal at threshold 0 (vacuously within cap)",
        )
    cap = float(constants["concentration_cap"])
    worst_triple, worst = max(pass_attribution.items(), key=lambda kv: kv[1])
    share = worst / total
    return CheckResult(
        "concentration",
        share <= cap,
        f"worst triple {worst_triple} owns {share:.2%} of {total} passes (cap {cap:.0%})",
    )


def evaluate_viability(corpus: Corpus, constants: Mapping) -> CheckResult:
    """§2.5 launch gate — COLLECTION-basis corpus gate passes ≥ floor.
    NOT extendable: passes are not collectable-on-demand, and extending a
    pass-starved corpus in hope is retry-until-viable."""
    floor = int(constants["viability_floor_collection_passes"])
    n = corpus.collection_passes()
    return CheckResult(
        "viability",
        n >= floor,
        f"collection passes {n} vs floor {floor}",
    )
