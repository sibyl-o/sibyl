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
``SHARP_BOUND_MEASURED`` = 0.1767 against a budget of 0.0049 — **35.8x over**.
``identified_width_exceeds_budget()`` returns True, so no collection run can
support the primary claim at the declared precision: the width is a LOGICAL
bound, so more worlds shrink the SE and leave it untouched. ``B_WORLDS`` is
therefore None and no B is registrable. The lever is the missingness rate, not
the sample size.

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

#: world-level bootstrap SE of the transmitted bias, at B = 192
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

#: MEASURED on the sealed corpus: the one-sided 95% bound on the SHARP
#: identified bias interval, counting every unscored slot and taking opposite
#: corners per stream.
SHARP_BOUND_MEASURED = 0.176673

#: No B is registered, and none can be. The sharp bound is 35.8x the budget and
#: its width (0.195) is a LOGICAL bound: more worlds shrink the SE (0.005 /
#: 0.014) and leave the width untouched. B is not the lever here; the
#: missingness rate is.
#: no B is registrable against a logical bound. Kept OUT of A8_CONSTANTS so a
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
