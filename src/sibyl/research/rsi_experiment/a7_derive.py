"""A7 derive spine — the frozen §2.9 order over the verified parts.

Order (amendment §2.2/§2.5/§2.7/§2.9, IN FORCE 2026-08-21):

1. load the SEALED snapshot strictly (grid equality, expected rounds);
2. the §2.4 forms (volume, composition, constancy);
3. extension triggers (COUNT floors only) — unmet below the round cap ⇒
   EXTEND; unmet at the cap ⇒ TERMINAL_NON_POWERABLE;
4. derive_bar → BarCertificate (fail-closed band);
5. the §2.7 validation band gate (f-validation rate inside the
   certificate's cluster-honest band — f-validation ONLY, v2.1);
6. the §2.5-analog OOS viability floor (f-validation measurement passes);
7. the §2.7 saturation ceilings;
8. the CRITERIA HOOK (crit1/2/3 + replicates + A5 arithmetic —
   P-A7-5c). The spine NEVER seals without it: a healthy corpus with no
   binding is a STRUCTURAL error, not a silent seal.

The wrapping script (frozen at P-A7-7) maps verdicts to the exit-code
contract: sealed=0, terminal=2, extend=3, structural=1.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sibyl.research.rsi_experiment.a7_bar import (
    TERMINAL_NON_POWERABLE,
    BarCertificate,
    bar_partition,
    derive_bar,
    extension_triggers,
    oos_viability,
)
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
from sibyl.research.rsi_experiment.a7_sufficiency import (
    CeilingResult,
    check_a7_ceilings,
    check_a7_composition,
    check_a7_constancy,
    check_a7_volume,
)
from sibyl.research.rsi_experiment.state import SlotStatus


class A7DeriveStructural(RuntimeError):
    """The derive machinery itself is broken/incomplete — exit 1, never a
    verdict."""


@dataclass
class A7DeriveReport:
    verdict: str  # "sealed" | "extend" | "terminal"
    checks: list[CeilingResult] = field(default_factory=list)
    extension_reasons: list[str] = field(default_factory=list)
    terminal_finding: str = ""
    certificate: BarCertificate | None = None
    criteria: dict | None = None


def _count_floor_inputs(corpus: A7Corpus, master_seed: int) -> dict:
    """The extension-trigger inputs — counts and composition shares ONLY
    (§2.2: no statistic of S or pass events may reach the trigger)."""
    n_ref = 0
    train_cells: set[tuple] = set()
    val_cells: dict[str, set[tuple]] = {s: set() for s in ("f", "a_own", "a_null")}
    for r in corpus.rows:
        part = bar_partition(
            master_seed, rnd=r["round"], cidx=r["collection_index"], block=r["block"]
        )
        cell = (r["round"], r["collection_index"], r["block"])
        if part == "train":
            if r["stream"] == "f":
                train_cells.add(cell)
                if r["status"] == SlotStatus.GATED_SCORED.value:
                    n_ref += 1
        else:
            val_cells[r["stream"]].add(cell)
    dup_share = max(corpus.share(s, "duplicate") for s in ("f", "a_own", "a_null"))
    return {
        "n_ref": n_ref,
        "n_train_blocks": len(train_cells),
        "n_validation_blocks_min_per_stream": min(len(v) for v in val_cells.values()),
        "duplicate_share": dup_share,
    }


def derive_a7(
    path: str,
    *,
    k_pairs: int,
    h_blocks: int,
    slots_per_block: int,
    expected_rounds: int,
    master_seed: int,
    criteria_hook: Callable[[A7Corpus, BarCertificate], dict] | None = None,
) -> A7DeriveReport:
    """Run the frozen order; return the structured report the script
    serializes. Raises :class:`A7DeriveStructural` on machinery gaps —
    never converts them into verdicts."""
    corpus = A7Corpus.load(
        path,
        k_pairs=k_pairs,
        h_blocks=h_blocks,
        slots_per_block=slots_per_block,
        expected_rounds=expected_rounds,
    )
    report = A7DeriveReport(verdict="extend")
    at_cap = corpus.n_rounds >= int(A7_CONSTANTS["max_rounds"])

    # ---- forms (a, b, f) ---------------------------------------------------
    forms = [
        check_a7_volume(corpus, A7_CONSTANTS),
        check_a7_composition(corpus, A7_CONSTANTS),
        check_a7_constancy(corpus),
    ]
    report.checks.extend(forms)

    # ---- extension triggers (count floors only) ----------------------------
    reasons = extension_triggers(**_count_floor_inputs(corpus, master_seed))
    form_failures = [f.name for f in forms if not f.ok]
    report.extension_reasons = reasons + form_failures
    if report.extension_reasons:
        if at_cap:
            report.verdict = "terminal"
            report.terminal_finding = TERMINAL_NON_POWERABLE
        else:
            report.verdict = "extend"
        return report

    # ---- bar + certificate (fail-closed band inside) -----------------------
    cert = derive_bar(
        {i: r for i, r in enumerate(corpus.rows)},
        alpha=float(A7_CONSTANTS["alpha_pass"]),
        master_seed=master_seed,
    )
    report.certificate = cert

    # ---- §2.7 validation band gate (f-validation ONLY) ---------------------
    f_val_rate = cert.per_stream_pass["f"]
    lo, hi = cert.validation_rate_band
    if not (lo <= f_val_rate <= hi):
        report.checks.append(
            CeilingResult(
                "validation_band",
                False,
                f"f-validation {f_val_rate:.4f} outside [{lo:.4f}, {hi:.4f}]",
            )
        )
        if at_cap:
            report.verdict = "terminal"
            report.terminal_finding = TERMINAL_NON_POWERABLE
        else:
            report.verdict = "extend"
            report.extension_reasons = ["validation_band_breach"]
        return report
    report.checks.append(
        CeilingResult(
            "validation_band", True, f"f-validation {f_val_rate:.4f} in [{lo:.4f}, {hi:.4f}]"
        )
    )

    # ---- §2.5-analog OOS viability floor -----------------------------------
    viability = oos_viability(
        {i: r for i, r in enumerate(corpus.rows)},
        bar_m_bits=cert.bar_m_bits,
        master_seed=master_seed,
    )
    floor = int(A7_CONSTANTS["viability_floor_collection_passes"])
    report.checks.append(
        CeilingResult("oos_viability", viability >= floor, f"passes {viability} vs floor {floor}")
    )
    if viability < floor:
        # A6 §2.5 semantics carried: a pass-starved corpus is an
        # instrument-lane finding — extension is retry-until-viable and
        # therefore NEVER offered for this floor
        report.verdict = "terminal"
        report.terminal_finding = "oos_viability_below_floor"
        return report

    # ---- §2.7 saturation ceilings ------------------------------------------
    ceilings = check_a7_ceilings(
        corpus,
        bar_m_bits=cert.bar_m_bits,
        ring_nats=float(A7_CONSTANTS["proximity_min_nats"]),
    )
    report.checks.extend(ceilings)
    bad = [c.name for c in ceilings if not c.ok]
    if bad:
        if at_cap:
            report.verdict = "terminal"
            report.terminal_finding = TERMINAL_NON_POWERABLE
        else:
            report.verdict = "extend"
            report.extension_reasons = [f"ceiling:{n}" for n in bad]
        return report

    # ---- the criteria hook (P-A7-5c) ---------------------------------------
    if criteria_hook is None:
        raise A7DeriveStructural(
            "corpus is healthy but no criteria binding is installed — the "
            "spine never seals without crit1/2/3 + replicates + A5"
        )
    report.criteria = criteria_hook(corpus, cert)
    report.verdict = "sealed"
    return report
