"""A8 re-gate registered constants — bias-scale estimand.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

The differential-scale gate is RETIRED (operator decision 2026-08-27, option
(b); all seven panel legs recommended it). Its parameters are not carried
forward, and its machinery was deleted rather than left importable.

Why this one resolves where three signatures did not. The differential scale
had no natural anchor, so every candidate margin had to be argued into being,
and differencing against an A7 measurement imported A7's own SE as an
irreducible floor no corpus size could reach below. The bias scale is anchored
by the declared budget and is measured directly per world, so it needs neither
a transmission coefficient nor a reference value. Both blockers vanish because
the estimand no longer depends on either.

Every number below is measured on the sealed A7 corpus or derived from a
declared requirement. None was chosen because the observed data would clear it.

⚠ THE CORPUS IS DISQUALIFIED ON IDENTIFICATION. Censoring is only partially
identified, and the SHARP identified bound measured on the sealed corpus is
``SHARP_BOUND_MEASURED`` = 0.221116 against a budget of 0.004931 — **44.84x
over**. (Quoted unrounded on purpose: 0.2211/0.0049 is 45.12, not 44.84, so a
reader checking the rounded figures could not reproduce the ratio.)
``identified_width_exceeds_budget()`` returns True, so no collection run can
support the primary claim at the declared precision: the width is a LOGICAL
bound, so more worlds shrink the SE and leave it untouched. ``B_WORLDS`` is
therefore None and no B is registrable. The lever is the missingness rate, not
the sample size.

That figure was 0.176673 / 35.8x until 2026-08-31 (#2024). The smaller number
came from a version that silently DROPPED the 7 worlds whose contrast stream is
wholly unscored — the most censored worlds in the corpus — so it made the corpus
look less censored than it is. ``sharp_bias_interval_per_world`` was fixed to
retain those at full [0, 1] width, and the constant was never recomputed, so the
code and the pre-registration quoting it disagreed for three days, in the
optimistic direction, about the one number that says whether the experiment can
run at all. ``scripts/rsi_a8_recompute.py`` re-derives SHARP_BOUND_MEASURED from
the sealed ledger and EXITS NONZERO while the two disagree — but only that one
figure, and only where the ~11 MB ledger is present, which excludes CI. The
others below are pinned against each other by
``test_the_recorded_figures_are_mutually_consistent``, which is weaker: it
cannot catch a coordinated edit of several at once. Do not hand-edit these;
recompute them.

This paragraph previously described an ``EXCLUDED_IMPUTATIONS`` exclusion as
"the load-bearing claim in this registration", needing an operator signature on
that basis. That is RETIRED and the text was stale against the code twelve
lines below it: the exclusion rested on a misreading of ``tail_floor``, and
both ``SENSITIVITY_SET`` and ``EXCLUDED_IMPUTATIONS`` are now empty by
registration. Nothing is excluded; the gate bounds the sharp interval and the
corners are diagnostics. Left uncorrected this would have solicited an operator
signature for a premise the module no longer holds.
"""

from __future__ import annotations

from types import MappingProxyType

from sibyl.research.rsi_experiment.a8_bias_gate import bias_gate_power  # noqa: F401

# ---- measured on the sealed A7 corpus (185 paired worlds of 192) ----------

#: measurement bar, alpha_pass = 0.10
BAR_M = -0.011316

#: primary separation the budget is a fraction of
PRIMARY_SEPARATION = 0.4931

#: World-level bootstrap SE at B = 192 of the ``all_fail`` CORNER IMPUTATION —
#: not of the sharp bound the gate actually uses. Verified 2026-08-31: it
#: reproduces to 1e-6 from the sealed corpus, so unlike SHARP_BOUND_MEASURED it
#: was never stale. Named precisely here because "the transmitted bias" matched
#: three different measurable quantities and identifying it required computing
#: all three.
#:
#: ⚠ The BINDING endpoint's SE is 10.4x larger (SHARP_HI_SE_MEASURED below; the
#: lower endpoint's is only 3.1x, but ``hi`` is what binds). B scales as SE², so
#: feeding this into ``worlds_needed_for_power`` understates the required B by
#: ~108x. Note ``worlds_needed_for_power`` contains no branch that stops this —
#: nothing guards it in code. It is inert today only because
#: ``identified_width_exceeds_budget()`` is True, so no B is registrable and its
#: output is not consulted. Anyone who fixes the width problem must revisit this
#: pairing FIRST, or the power calculation will silently under-demand data at
#: exactly the moment it starts being believed.
REFERENCE_BIAS_SE = 0.001728
REFERENCE_B = 192

# ---- declared requirements ------------------------------------------------

#: largest immaterial bias, as a FRACTION of the separation. The absolute
#: budget is DERIVED, so a stated percentage can never drift from the number
#: used — the defect panel review found in the previous draft.
BIAS_BUDGET_FRACTION = 0.01
BIAS_BUDGET = BIAS_BUDGET_FRACTION * PRIMARY_SEPARATION  # 0.004931

#: a defect-free corpus must clear the gate at least this often
MIN_PASS_PROBABILITY = 0.85

#: TWO-SIDED 95%. A one-sided 1.645 was used at first; panel review showed it
#: gives only 90% coverage of |bias| when the mean sits near zero — which is
#: exactly the PASSING regime, so it under-covered precisely where it is used.
BIAS_BOUND_Z = 1.96

#: NO imputation restriction is registered. The exclusion an earlier draft
#: carried rested on a misreading of ``tail_floor`` (see a8_bias_gate). The gate
#: bounds the SHARP identified interval; the corners are diagnostics only.
SENSITIVITY_SET = ()
EXCLUDED_IMPUTATIONS = ()

#: The corpus these figures are measured on. Recorded so the numbers below name
#: their own source: an unsealed or substituted ledger is refused by the
#: recompute script rather than quietly measured.
SEALED_CORPUS_SHA256 = "0b342b411e1e0a8d123e9618c7ef49490eaccc96ef60f947efa4883f99f61152"
SEALED_CORPUS_PATH = "data/research/rsi_run4_a7/corpus_sealed.jsonl"

#: MEASURED on the sealed corpus: the TWO-SIDED 95% bound on the SHARP
#: identified bias interval, counting every unscored slot and taking opposite
#: corners per stream. Reproduce with ``scripts/rsi_a8_recompute.py``.
#:
#: This said "one-sided 95%" until 2026-08-31, contradicting ``BIAS_BOUND_Z``
#: twenty lines above, which says TWO-SIDED and is set to 1.96. The recorded
#: figures settle it: the margin the interval carries over the identified width
#: is 0.045837, and 1.96 x (0.005420 + 0.017966) = 0.045837, agreeing to 4e-7,
#: where a one-sided 1.645 would give 0.038470. A reader recomputing per the old
#: prose would have got a bound ~0.0074 tighter and concluded the constant was
#: wrong — the exact confusion this module exists to prevent.
SHARP_BOUND_MEASURED = 0.221116

#: The interval itself, BOTH endpoints. Recorded because the magnitude alone
#: loses the sign, and an ``abs()`` in the bound helper once printed a magnitude
#: as an endpoint — publishing a genuinely negative lower limit as positive.
#: ``SHARP_BOUND_MEASURED`` is ``max(|lo|, |hi|)`` of this pair.
SHARP_INTERVAL_MEASURED = (-0.052846, 0.221116)

#: World-level bootstrap SEs of the two endpoints, at B = 192.
SHARP_LO_SE_MEASURED = 0.005420
SHARP_HI_SE_MEASURED = 0.017966

#: Mean per-world IDENTIFIED WIDTH. This equals total contrast-stream
#: missingness EXACTLY — verified on this corpus to six decimals:
#: u(a_own) 0.076042 + u(a_null) 0.152083 = 0.228125. That identity is why B is
#: not a lever: the width carries no sample-size term, so more worlds shrink the
#: SEs above and leave this untouched.
#:
#: Note the streams are NOT symmetric: a_null carries EXACTLY twice a_own's
#: censoring (584 vs 292 slots). A common-``u`` closed form is still exact if
#: ``u`` is the POOLED rate (876/7680 = 0.1140625, and 2u = 0.228125 on the
#: nose); it understates by a third only if calibrated on the less-censored
#: stream alone (2 x 0.076042 = 0.152084).
IDENTIFIED_WIDTH_MEASURED = 0.228125

#: No B is registered, and none can be: see the width identity above. B is not
#: the lever here; the missingness rate is. Kept OUT of A8_CONSTANTS so a
#: consumer indexing the mapping numerically cannot crash on a None.
B_WORLDS = None

A8_CONSTANTS: MappingProxyType = MappingProxyType(
    {
        "bar_m": BAR_M,
        "bias_budget": BIAS_BUDGET,
        "bias_budget_fraction": BIAS_BUDGET_FRACTION,
        "primary_separation": PRIMARY_SEPARATION,
        "bias_bound_z": BIAS_BOUND_Z,
        "sensitivity_set": SENSITIVITY_SET,
        "excluded_imputations": EXCLUDED_IMPUTATIONS,
        "min_pass_probability": MIN_PASS_PROBABILITY,
        "reference_bias_se": REFERENCE_BIAS_SE,
        "reference_b": REFERENCE_B,
        # ---- carried unchanged ----
        "g2_band": 0.020,
        "f_baseline_rate": 0.0216,
        "block_slots": 20,
        "streams": ("f", "a_own", "a_null"),
        "alpha_pass": 0.10,
        "bootstrap_seed": 20260828,
        "bootstrap_draws": 4000,
    }
)


def identified_width_exceeds_budget() -> tuple[bool, float]:
    """Is the corpus DISQUALIFIED on identification alone, before any sampling?

    Returns ``(exceeds, multiple_of_budget)``. When this is True the experiment
    cannot support the primary claim at the declared precision no matter how
    much data is collected, and ``worlds_needed_for_power`` is meaningless.
    """
    return SHARP_BOUND_MEASURED > BIAS_BUDGET, SHARP_BOUND_MEASURED / BIAS_BUDGET
