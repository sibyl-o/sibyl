"""A8 re-gate inputs — and why they do NOT currently yield a registrable margin.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

⚠ **THIS MODULE DELIBERATELY REFUSES TO PRODUCE ``delta_g1``.**

Importing it is safe; calling :func:`derive_registered_constants` raises. That
is the correct behaviour, not a defect, and it is what the instrument was built
to reveal.

Three successive signatures of this pre-registration carried a margin that
could not pass a defect-free corpus (0.1%, 18.8%). A fourth was drafted here at
delta = 0.065 and looked sound — a 0.0046-wide window bracketed by a power
floor and a materiality ceiling. Panel review (7 legs) found that window rested
on two slacks:

* ``BIAS_BUDGET`` was set to 0.010 while its comment said "1% of the 0.4931
  separation". 1% of 0.4931 is 0.004931. The constant was 2.03%, and the
  window was non-empty only because of the doubling. Caught by OpenAI, Grok
  and DeepSeek independently.
* the transmission upper bound was ASSUMED (2.5x), with 6.7% headroom, while
  carrying the entire materiality half of "two independent constraints".

And one defect that is worse than either:

* ``expected`` (0.07604) is an A7 MEASUREMENT with SE 0.0182, but the gate
  differenced against it as though it were exact. The SE of the decision
  statistic is ``sqrt(se_new^2 + se_expected^2)``, so the honest floor is

      delta_min(B) = 3.3995 * sqrt(0.0182^2 + 0.0182^2 * 192/B)

  which as B -> infinity tends to **0.0619, not 0.0**. A7's own error is an
  IRREDUCIBLE FLOOR: no corpus size reaches the honest ceiling of 0.0343.
  Flagged by Gemini, OpenAI, Grok, DeepSeek and Kimi.

So the honest arithmetic says the design as scoped is infeasible, and that is
an operator decision, not a constant this module may quietly pick. The
resolutions are recorded in the pre-registration; each needs a signature.
"""

from __future__ import annotations

import math
from types import MappingProxyType
from typing import Any

from sibyl.research.rsi_experiment.a8_gate import margin_window


class PendingMeasurementError(RuntimeError):
    """A registered input is assumed rather than measured.

    A gate parameter must be justified from a stated sensitivity or
    measurement. A placeholder that happens to make the window non-empty is
    the failure this chain exists to refuse, so the derivation refuses instead
    of substituting one.
    """


# ---- measured on the sealed A7 corpus -------------------------------------

#: world-level bootstrap SE of the G1 differential (95% CI [+0.04115,+0.11250])
REFERENCE_SE = 0.03567 / 1.96
REFERENCE_B = 192

#: the A7 differential the gate compares against — a MEASUREMENT, not a target
EXPECTED_DIFFERENTIAL = 0.07604

#: primary separation the bias budget is a fraction of
PRIMARY_SEPARATION = 0.4931

#: bias transmitted to the separation per unit differential shift
TRANSMISSION_POINT = 0.0023 / 0.040

# ---- declared requirements ------------------------------------------------

#: a defect-free corpus must clear G1 at least this often
MIN_PASS_PROBABILITY = 0.85

#: largest immaterial bias, as a FRACTION of the separation. The absolute
#: budget is derived below, so the stated percentage and the number used can
#: never drift apart again — the exact defect panel review found here.
BIAS_BUDGET_FRACTION = 0.01
BIAS_BUDGET = BIAS_BUDGET_FRACTION * PRIMARY_SEPARATION  # 0.004931

B_WORLDS = 192

# ---- the two unresolved inputs --------------------------------------------

#: ⚠ UNMEASURED. Upper bound on the transmission coefficient, as a multiple of
#: its point estimate. Sets the materiality ceiling. Must be measured on the
#: sealed corpus (free, CPU-only) before signature.
TRANSMISSION_UPPER_MULTIPLE: float | None = None

#: ⚠ UNDECIDED. SE carried by ``EXPECTED_DIFFERENTIAL``.
#: ``REFERENCE_SE`` treats it as the A7 measurement it is. ``0.0`` treats it as
#: a registered policy constant the corpus must hit — defensible, but only if
#: the registration ARGUES it, because it imports A7's estimation error into
#: the definition of "clean".
EXPECTED_SE: float | None = None


def derive_registered_constants() -> MappingProxyType:
    """Build the frozen constants, or refuse and say exactly why."""
    if TRANSMISSION_UPPER_MULTIPLE is None:
        raise PendingMeasurementError(
            "TRANSMISSION_UPPER_MULTIPLE is unmeasured. It sets delta_max = "
            f"{BIAS_BUDGET:.6f} / (transmission x multiple) and is half of the "
            "'two independent constraints' the margin is derived from. Measure it "
            "on the sealed corpus, then register it."
        )
    if EXPECTED_SE is None:
        raise PendingMeasurementError(
            "EXPECTED_SE is undecided. EXPECTED_DIFFERENTIAL is an A7 measurement "
            f"with SE {REFERENCE_SE:.5f}; differencing against it as though exact "
            "shrinks the decision interval ~30%, which makes an EQUIVALENCE test "
            "pass more easily. Register it as REFERENCE_SE (a measurement) or as "
            "0.0 (a declared policy constant), with the argument for whichever."
        )
    inputs: dict[str, Any] = {
        "reference_se": REFERENCE_SE,
        "reference_b": REFERENCE_B,
        "b_worlds": B_WORLDS,
        "expected_se": EXPECTED_SE,
    }
    se = math.sqrt(
        (REFERENCE_SE * math.sqrt(REFERENCE_B / B_WORLDS)) ** 2 + float(EXPECTED_SE) ** 2
    )
    delta, delta_min, delta_max = margin_window(
        se=se,
        target_power=MIN_PASS_PROBABILITY,
        bias_budget=BIAS_BUDGET,
        transmission_upper=TRANSMISSION_POINT * float(TRANSMISSION_UPPER_MULTIPLE),
    )
    return MappingProxyType(
        inputs
        | {
            "delta_g1": delta,
            "delta_min": delta_min,
            "delta_max": delta_max,
            "expected_differential": EXPECTED_DIFFERENTIAL,
            "min_pass_probability": MIN_PASS_PROBABILITY,
            "bias_budget": BIAS_BUDGET,
            "bias_budget_fraction": BIAS_BUDGET_FRACTION,
            "primary_separation": PRIMARY_SEPARATION,
            "transmission_point": TRANSMISSION_POINT,
            "transmission_upper_multiple": TRANSMISSION_UPPER_MULTIPLE,
            "g2_band": 0.020,
            "f_baseline_rate": 0.0216,
            "block_slots": 20,
            "streams": ("f", "a_own", "a_null"),
            "alpha_pass": 0.10,
            "bootstrap_seed": 20260828,
            "bootstrap_draws": 4000,
        }
    )


def irreducible_margin_floor() -> float:
    """The margin floor as B -> infinity, when ``expected`` carries its error.

    0.0619 against a materiality ceiling of 0.0343: **no corpus size closes
    that gap.** Recorded as a function so the claim is recomputed, not quoted.
    """
    z = 1.96 + 1.4395  # 95% interval + the 85% power quantile
    return z * REFERENCE_SE
