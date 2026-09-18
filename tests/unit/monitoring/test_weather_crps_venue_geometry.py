"""The reported symptom, reproduced through the REAL scorer. Written to fail first.

External review reported that feeding venue metadata into the actual scorer "produced 99%
YES for 'below 70F' with a 95F forecast, and the same error for a 76-77F interval." The
parser was fixed and this test was not written, which is exactly why the symptom still
reproduced. It is written first here, and it went red before anything was changed.

Everything drives the production path: `_parse_weather_row` builds each leg from a
ledger-shaped row exactly as the scoreboard does, and `unify_legs_to_exceedance` is the
function the CRPS ladder is actually built from. No stubs.

THE VENUE'S REAL LADDER, fetched from Kalshi 2026-09-18, event KXHIGHCHI-26SEP18 in full:

    KXHIGHCHI-26SEP18-T70     less     cap=70     "is less than 70 degrees"
    KXHIGHCHI-26SEP18-B70.5   between  [70, 71]   "is between 70-71 degrees"
    KXHIGHCHI-26SEP18-B72.5   between  [72, 73]
    KXHIGHCHI-26SEP18-B74.5   between  [74, 75]
    KXHIGHCHI-26SEP18-B76.5   between  [76, 77]
    KXHIGHCHI-26SEP18-T77     greater  floor=77   "is greater than 77 degrees"

The intervals step by TWO and are disjoint, so over integer temperatures this is an
exhaustive, mutually-exclusive PARTITION: {<=69} {70,71} {72,73} {74,75} {76,77} {>=78}.
Exactly one settles YES. It is the same shape as a crypto scalar bracket.

WHAT THE SCORER ASSUMED (monitoring/weather_crps.py:256):

    direction = str(leg.get("direction") or "T").upper()
    if direction == "B":  exc_prob = 1.0 - prob      # "B" means  Y < threshold
    else:                 exc_prob = prob            # "T" means  Y >= threshold

Both are false. `T` is `less` at the bottom of the ladder and `greater` at the top, so the
letter carries no direction; `B` is an interval, which contributes a probability MASS, not
a tail. A threshold ladder and a partition are different objects.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.weather_crps import (
    _parse_weather_row,
    is_coherent_exceedance,
    unify_legs_to_exceedance,
)

EVENT = "KXHIGHCHI-26SEP18"

# A confident and CORRECT forecast of 95F. Only the top tail can settle YES.
# (contract, P(that contract settles YES), did it settle YES at 95F)
CORRECT_95F_LADDER = [
    (f"{EVENT}-T70", 0.00, False),  # Y < 70      -> no
    (f"{EVENT}-B70.5", 0.00, False),  # [70, 71]  -> no
    (f"{EVENT}-B72.5", 0.00, False),  # [72, 73]  -> no
    (f"{EVENT}-B74.5", 0.00, False),  # [74, 75]  -> no
    (f"{EVENT}-B76.5", 0.00, False),  # [76, 77]  -> no
    (f"{EVENT}-T77", 1.00, True),  # Y > 77       -> YES
]


def _legs(ladder):
    out = []
    for cid, prob, outcome in ladder:
        row = {"contract_id": cid, "predicted_prob": prob, "outcome": outcome}
        parsed = _parse_weather_row(row)
        assert parsed is not None, f"{cid} did not normalise — the test is not driving the path"
        out.append(parsed)
    return out


def test_a_correct_hot_forecast_produces_a_coherent_ladder():
    """95F is above every strike, so every exceedance must be ~1.0 and the ladder monotone.

    This is the whole defect in one assertion. Under the letter reading, `T70` ("is less
    than 70", P(YES)=0.00) is filed as P(Y >= 70) = 0.00, while the intervals above it are
    filed near 1.0 — an exceedance curve that RISES with the threshold, which is not a
    distribution at all.
    """
    legs = unify_legs_to_exceedance(_legs(CORRECT_95F_LADDER))
    assert legs is not None, "the event was rejected outright"

    probs = [leg.exceedance_prob for leg in legs]
    assert all(p == pytest.approx(1.0, abs=1e-6) for p in probs), (
        f"a 95F forecast is at or above every strike in this ladder, so every P(Y >= t) "
        f"must be 1.0; got {probs}"
    )


def test_the_ladder_the_scorer_builds_is_monotone():
    """P(Y >= t) cannot increase with t. CRPS integrates this curve."""
    legs = unify_legs_to_exceedance(_legs(CORRECT_95F_LADDER))
    assert legs is not None

    probs = [leg.exceedance_prob for leg in legs]
    assert is_coherent_exceedance(probs), (
        f"exceedance must be non-increasing in the threshold; got {probs} at thresholds "
        f"{[leg.threshold for leg in legs]}"
    )


def test_every_settled_exceedance_outcome_is_true_at_95f():
    """95F exceeded every threshold in this ladder — including the one the tail names."""
    legs = unify_legs_to_exceedance(_legs(CORRECT_95F_LADDER))
    assert legs is not None

    outcomes = {leg.threshold: leg.exceedance_outcome for leg in legs}
    assert all(v is True for v in outcomes.values()), (
        f"the high was 95F, so `Y >= t` happened at every t in the ladder; got {outcomes}"
    )


def test_the_bottom_tail_is_not_read_as_an_exceedance():
    """`T70` is `less`. Its P(YES) is P(Y < 70) — the COMPLEMENT of the exceedance."""
    legs = unify_legs_to_exceedance(_legs(CORRECT_95F_LADDER))
    assert legs is not None

    at_70 = [leg for leg in legs if leg.threshold == pytest.approx(70.0)]
    assert at_70, f"no leg at threshold 70; got {[leg.threshold for leg in legs]}"
    assert at_70[0].exceedance_prob == pytest.approx(1.0, abs=1e-6), (
        "P(Y < 70) was 0.00, so P(Y >= 70) is 1.00; the scorer used the contract's own "
        "probability directly and recorded 0.00"
    )


def test_a_cold_forecast_is_the_mirror_image():
    """The same ladder with a correct 65F forecast: only the bottom tail settles YES.

    Included so the fix cannot be a constant. Every exceedance must now be ~0.0 and the
    outcomes all False, because 65F is below every strike.
    """
    cold = [
        (f"{EVENT}-T70", 1.00, True),
        (f"{EVENT}-B70.5", 0.00, False),
        (f"{EVENT}-B72.5", 0.00, False),
        (f"{EVENT}-B74.5", 0.00, False),
        (f"{EVENT}-B76.5", 0.00, False),
        (f"{EVENT}-T77", 0.00, False),
    ]
    legs = unify_legs_to_exceedance(_legs(cold))
    assert legs is not None

    probs = [leg.exceedance_prob for leg in legs]
    outcomes = [leg.exceedance_outcome for leg in legs]
    assert all(p == pytest.approx(0.0, abs=1e-6) for p in probs), (
        f"65F is below every strike, so every P(Y >= t) must be 0.0; got {probs}"
    )
    assert all(o is False for o in outcomes), f"65F exceeded nothing; got {outcomes}"


def test_a_middle_interval_forecast_puts_the_step_in_the_right_place():
    """Certain of [74,75]: exceedance is 1.0 up to 74 and 0.0 above it.

    This is the assertion an interval-as-tail reading cannot satisfy — the mass has to
    land between two thresholds, not be smeared by `1 - prob` at each leg independently.
    """
    mid = [
        (f"{EVENT}-T70", 0.00, False),
        (f"{EVENT}-B70.5", 0.00, False),
        (f"{EVENT}-B72.5", 0.00, False),
        (f"{EVENT}-B74.5", 1.00, True),
        (f"{EVENT}-B76.5", 0.00, False),
        (f"{EVENT}-T77", 0.00, False),
    ]
    legs = unify_legs_to_exceedance(_legs(mid))
    assert legs is not None
    by_t = {leg.threshold: leg.exceedance_prob for leg in legs}

    assert is_coherent_exceedance([leg.exceedance_prob for leg in legs]), f"not monotone: {by_t}"
    assert by_t.get(70.0) == pytest.approx(1.0, abs=1e-6), f"P(Y >= 70) must be 1.0; {by_t}"
    assert by_t.get(76.0) == pytest.approx(0.0, abs=1e-6), f"P(Y >= 76) must be 0.0; {by_t}"


# ── a forecast that is not a distribution is refused, not rescaled ─────────────


def test_an_event_whose_masses_do_not_sum_to_one_is_refused():
    """CRPS needs a distribution. Independent marginals are not one.

    Measured on the production ledger 2026-09-18, across all 315 settled `weather_v2`
    events, the per-contract probabilities within an event sum to a MEDIAN of 3.459
    (min 1.602, max 4.600) and NOT ONE event is within 0.02 of 1.0. The model emits
    independent per-contract marginals and never normalises them across the event.

    Without this refusal the construction is arithmetically fine and returns
    `P(Y >= t) > 1` — 302 of those 315 events did. Normalising instead would silently
    rescale a forecast the model never made and hand back a plausible figure with nothing
    behind it, which is the same class of number this rewrite exists to retire.
    """
    overweight = [
        (f"{EVENT}-T70", 0.60, False),
        (f"{EVENT}-B70.5", 0.70, False),
        (f"{EVENT}-B72.5", 0.80, True),
        (f"{EVENT}-B74.5", 0.70, False),
        (f"{EVENT}-B76.5", 0.60, False),
        (f"{EVENT}-T77", 0.60, False),
    ]  # sums to 4.0, the shape production actually emits
    assert unify_legs_to_exceedance(_legs(overweight)) is None


def test_a_distribution_within_tolerance_is_accepted():
    """The tolerance absorbs 1-cent rounding on an implied-probability ladder, not more."""
    nearly = [
        (f"{EVENT}-T70", 0.01, False),
        (f"{EVENT}-B70.5", 0.02, False),
        (f"{EVENT}-B72.5", 0.94, True),
        (f"{EVENT}-B74.5", 0.01, False),
        (f"{EVENT}-B76.5", 0.01, False),
        (f"{EVENT}-T77", 0.02, False),
    ]  # sums to 1.01
    assert unify_legs_to_exceedance(_legs(nearly)) is not None


# ── guards added after panel review of 567285e8d ──────────────────────────────
#
# Four legs (kimi/deepseek/grok/glm) reviewed the construction and named the
# partial-ladder path as the serious gap: 139 of 360 real events carry only one T leg.
# kimi's worst case — "a model certain of heat with the greater leg missing is scored as
# certain of DEEP COLD" — is caught by the mass check, because the absent leg's mass is
# absent from the sum. These cover the cases the mass check does NOT catch.


def _raw(spec):
    return [
        {"threshold": t, "direction": d, "predicted_prob": p, "outcome": o} for t, d, p, o in spec
    ]


def test_a_missing_greater_tail_is_refused():
    """kimi's worst case. The absent cell's mass is absent, so the total misses 1."""
    assert (
        unify_legs_to_exceedance(
            _raw([(70.0, "T", 0.0, False), (70.5, "B", 0.0, False), (72.5, "B", 0.0, False)])
        )
        is None
    )


def test_a_gap_in_the_cells_is_refused_even_when_the_masses_sum_to_one():
    """The mass check cannot see this one, which is why the pitch is checked separately.

    Floors 70 and 74 with nothing at 72: the [72,73] cell is simply absent, and
    `_mass_at_or_above` would sum as though the ladder were continuous — scoring those
    temperatures as if they could not occur. A model that skips a cell can still emit
    masses totalling exactly 1, so this is invisible to every other guard.
    """
    assert (
        unify_legs_to_exceedance(
            _raw(
                [
                    (70.0, "T", 0.1, False),
                    (70.5, "B", 0.2, False),
                    (74.5, "B", 0.6, True),
                    (75.0, "T", 0.1, False),
                ]
            )
        )
        is None
    )


def test_a_top_tail_off_the_pitch_is_refused():
    """The top cut must be exactly one pitch above the last cell, or the partition has a
    hole (or an overlap) that `_exceeded` cannot resolve."""
    assert (
        unify_legs_to_exceedance(
            _raw(
                [
                    (70.0, "T", 0.1, False),
                    (70.5, "B", 0.3, False),
                    (72.5, "B", 0.5, True),
                    (99.0, "T", 0.1, False),
                ]
            )
        )
        is None
    )


def test_a_missing_direction_is_refused_rather_than_assumed():
    """The old code defaulted to "T". Defaulting IS the guess that inverted every bottom
    tail, so a leg that does not say which way it points is undecidable."""
    assert (
        unify_legs_to_exceedance([{"threshold": 70.5, "predicted_prob": 0.5, "outcome": False}])
        is None
    )


def test_venue_vocabulary_in_the_direction_field_is_refused_not_filed_as_a_tail():
    """`parse_from_market` can emit venue `strike_type` values. `letter != "B"` would have
    filed "less" as a TAIL — the letter bug wearing the venue's vocabulary."""
    assert (
        unify_legs_to_exceedance(_raw([(70.0, "less", 0.1, False), (70.5, "B", 0.9, True)])) is None
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_threshold_is_refused_not_a_crash(bad):
    """`math.floor(NaN)` RAISES, which would kill the whole scoreboard batch; and every
    placement comparison is False for NaN, so an unguarded NaN slips through them all."""
    assert (
        unify_legs_to_exceedance(
            _raw([(bad, "B", 0.5, False), (70.5, "B", 0.3, False), (70.0, "T", 0.2, False)])
        )
        is None
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_non_finite_probability_is_refused(bad):
    assert (
        unify_legs_to_exceedance(
            _raw([(70.0, "T", bad, False), (70.5, "B", 0.5, False), (72.5, "B", 0.5, True)])
        )
        is None
    )


def test_a_distribution_just_OUTSIDE_the_tolerance_is_refused():
    """The boundary, because the tolerance itself was a surviving mutation.

    An external reviewer widened `_MASS_TOLERANCE` from 0.02 to 0.20 and 172 focused
    tests still passed — it admitted an event totalling 1.19 and produced an exceedance
    probability of 1.09. A constant with only an inside-the-bound test is not pinned;
    it is decorated.
    """
    outside = [
        (f"{EVENT}-T70", 0.05, False),
        (f"{EVENT}-B70.5", 0.05, False),
        (f"{EVENT}-B72.5", 0.90, True),
        (f"{EVENT}-B74.5", 0.05, False),
        (f"{EVENT}-B76.5", 0.05, False),
        (f"{EVENT}-T77", 0.05, False),
    ]  # sums to 1.15 — plausible-looking, and not a distribution
    assert unify_legs_to_exceedance(_legs(outside)) is None
