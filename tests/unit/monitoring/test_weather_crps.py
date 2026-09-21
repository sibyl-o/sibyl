"""Unit tests for the weather CRPS-over-the-ladder forecast-skill metric
(task #52-weather, ADR-021 measurement). Covers the pure energy-form CRPS
(perfect/hedged/confidently-wrong ordering, y outside the ladder, input
validation, and the KEY width-invariance / no-denser-ladder-bias property),
the T/B → exceedance unification, the boundary realized-value derivation, the
coherence/completeness gate, and the event-level scoreboard aggregation.
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from sibyl.monitoring.weather_crps import (
    WeatherCrpsResult,
    bottom_sentinel,
    compute_weather_crps_scoreboard,
    derive_realized_value,
    is_coherent_exceedance,
    subscriber_integration_stub,
    unify_legs_to_exceedance,
    weather_crps,
    weather_crps_sidecar_record,
)

_T0 = datetime(2026, 6, 28, tzinfo=UTC)
_T1 = datetime(2026, 6, 28, 1, tzinfo=UTC)


# ── Pure metric: ordering (perfect < hedged < confidently-wrong) ────────────


def test_perfect_forecast_scores_zero():
    # All mass at the realized threshold (a step forecast that nails it).
    t = [78.0, 79.0, 80.0, 81.0]
    p = [1.0, 1.0, 0.0, 0.0]  # P(Y>=79)=1, P(Y>=80)=0 -> all mass in [79,80) at 79
    assert weather_crps(t, p, 79.0) == pytest.approx(0.0, abs=1e-12)


def test_hedged_forecast_scores_higher_than_perfect():
    t = [78.0, 79.0, 80.0, 81.0]
    perfect = weather_crps(t, [1.0, 1.0, 0.0, 0.0], 79.0)
    hedged = weather_crps(t, [0.8, 0.6, 0.4, 0.2], 79.0)  # spread-out belief
    assert hedged > perfect
    assert hedged == pytest.approx(0.4)


def test_confidently_wrong_scores_highest():
    t = [78.0, 79.0, 80.0, 81.0]
    perfect = weather_crps(t, [1.0, 1.0, 0.0, 0.0], 79.0)
    hedged = weather_crps(t, [0.8, 0.6, 0.4, 0.2], 79.0)
    # Certain the temp is at/above 81 (all mass at 81) but it was 79 -> far miss.
    wrong = weather_crps(t, [1.0, 1.0, 1.0, 1.0], 79.0)
    assert wrong > hedged > perfect
    assert wrong == pytest.approx(2.0)  # |81 - 79| * mass 1.0


def test_farther_miss_scores_worse():
    # The metric is distance-aware: a forecast concentrated further from y is worse.
    t = [70.0, 75.0, 80.0, 85.0, 90.0]
    near = weather_crps(t, [1.0, 1.0, 0.0, 0.0, 0.0], 80.0)  # mass at 75, y=80
    far = weather_crps(t, [1.0, 1.0, 1.0, 1.0, 1.0], 80.0)  # mass at 90, y=80
    assert far > near


# ── Pure metric: y outside the ladder is handled transparently ──────────────


def test_realized_value_below_ladder():
    t = [70.0, 75.0, 80.0]
    # Forecast says certainly >= 70 (p1=1) but it was 60 (below the lowest strike).
    crps = weather_crps(t, [1.0, 0.5, 0.0], 60.0)
    assert np.isfinite(crps)
    assert crps > 0
    # A forecast that (correctly) put all mass below the ladder beats one that didn't.
    below_mass = weather_crps(t, [0.0, 0.0, 0.0], 60.0)  # all mass at the sentinel
    assert below_mass < crps


def test_realized_value_above_ladder():
    t = [70.0, 75.0, 80.0]
    # It was 95 (above the top strike). A forecast confident it's high beats a low one.
    high = weather_crps(t, [1.0, 1.0, 1.0], 95.0)  # all mass at 80 (top)
    low = weather_crps(t, [0.2, 0.1, 0.0], 95.0)
    assert low > high > 0


def test_perfect_below_ladder_scores_zero_at_sentinel():
    # All-NO settlement -> y = bottom sentinel; an all-mass-below forecast nails it.
    t = np.array([70.0, 75.0, 80.0])
    y = bottom_sentinel(t)  # = 65.0
    assert y == pytest.approx(65.0)
    assert weather_crps(t, [0.0, 0.0, 0.0], y) == pytest.approx(0.0, abs=1e-12)


# ── Pure metric: THE width-invariance / no-denser-ladder-bias property ──────


def test_width_invariance_redundant_subdivision_is_exact():
    """KEY CORRECTNESS CHECK. Describing the SAME forecast belief with a denser
    ladder must NOT change the CRPS — this is the panel's "avoids denser-ladder
    bias" requirement (per-threshold Brier fails it). A redundant interior
    threshold carries the exceedance of the next real threshold (the step has
    already dropped), so the reconstructed distribution is identical and the CRPS
    is bit-identical for every realized value, INCLUDING values outside the ladder.
    """
    # Belief fully described within the ladder span (p1=1, pM=0).
    coarse_t = [70.0, 75.0, 80.0, 85.0, 90.0]
    coarse_p = [1.0, 0.80, 0.50, 0.20, 0.0]
    # Same belief, one redundant threshold inserted per gap (true exceedance).
    fine_t = [70.0, 72.5, 75.0, 77.5, 80.0, 82.5, 85.0, 87.5, 90.0]
    fine_p = [1.0, 0.80, 0.80, 0.50, 0.50, 0.20, 0.20, 0.0, 0.0]
    for y in (72.0, 80.0, 88.0, 65.0, 95.0):  # incl. below (65) and above (95)
        c1 = weather_crps(coarse_t, coarse_p, y)
        c2 = weather_crps(fine_t, fine_p, y)
        assert c1 == pytest.approx(c2, abs=1e-9), f"width-variance at y={y}: {c1} vs {c2}"


def test_denser_continuous_sampling_converges():
    # Sampling a fixed continuous CDF (logistic) at finer ladders converges toward a
    # stable value (a softer, secondary check — the exact property is above).
    def sf(x):  # P(Y>=x) for a logistic centered at 80, scale 3
        return 1.0 / (1.0 + np.exp((x - 80.0) / 3.0))

    y = 80.0
    vals = []
    for step in (4.0, 2.0, 1.0, 0.5):
        t = np.arange(64.0, 96.0 + step, step)
        p = np.array([sf(x) for x in t])
        vals.append(weather_crps(t, p, y))
    # Monotone shrinking gap between successive refinements (Cauchy-like convergence).
    gaps = [abs(vals[i + 1] - vals[i]) for i in range(len(vals) - 1)]
    assert gaps[-1] < gaps[0]
    assert gaps[-1] < 0.05


# ── Pure metric: input validation ───────────────────────────────────────────


def test_single_threshold_raises():
    with pytest.raises(ValueError, match="at least 2"):
        weather_crps([79.0], [0.5], 79.0)


def test_length_mismatch_raises():
    with pytest.raises(ValueError, match="length mismatch"):
        weather_crps([78.0, 79.0], [0.5], 79.0)


def test_non_ascending_thresholds_raise():
    with pytest.raises(ValueError, match="ascending"):
        weather_crps([80.0, 79.0], [0.5, 0.4], 79.0)


def test_non_finite_inputs_raise():
    with pytest.raises(ValueError):
        weather_crps([78.0, 79.0], [0.5, float("nan")], 79.0)
    with pytest.raises(ValueError):
        weather_crps([78.0, 79.0], [0.6, 0.4], float("inf"))


def test_bottom_sentinel_is_one_gap_below():
    assert bottom_sentinel(np.array([70.0, 75.0, 80.0])) == pytest.approx(65.0)


# ── T/B unification ─────────────────────────────────────────────────────────


def test_unify_refuses_a_lone_tail_with_no_intervals():
    """A `T` leg alone cannot be placed: the letter does not say which tail it is.

    Kalshi puts a `less` tail at the BOTTOM of a weather ladder and a `greater` tail at
    the TOP, both spelled `T`. With no intervals to sit beside, nothing in the data says
    which one this is, so the honest answer is to refuse the event. The previous contract
    guessed "at or above", which inverted every bottom tail.
    """
    legs = [{"threshold": 79.0, "direction": "T", "predicted_prob": 0.7, "outcome": True}]
    assert unify_legs_to_exceedance(legs) is None


def test_unify_refuses_a_tail_that_sits_inside_the_interval_range():
    """A `T` between the intervals is neither tail and cannot be placed."""
    legs = [
        {"threshold": 70.5, "direction": "B", "predicted_prob": 0.3, "outcome": False},
        {"threshold": 72.5, "direction": "B", "predicted_prob": 0.3, "outcome": True},
        {"threshold": 71.0, "direction": "T", "predicted_prob": 0.5, "outcome": False},
    ]
    assert unify_legs_to_exceedance(legs) is None


def test_unify_builds_a_descending_cdf_from_the_real_partition():
    """The venue's actual shape: less tail, disjoint intervals, greater tail.

    Masses: P(Y<70)=0.10, P([70,71])=0.20, P([72,73])=0.60, P(Y>73)=0.10, and the high
    landed in [72,73]. Exceedance is the mass at or above each threshold::

        P(Y >= 70) = 0.20 + 0.60 + 0.10 = 0.90
        P(Y >= 72) =        0.60 + 0.10 = 0.70
        P(Y >= 74) =               0.10 = 0.10
    """
    legs = [
        {"threshold": 72.5, "direction": "B", "predicted_prob": 0.60, "outcome": True},
        {"threshold": 70.0, "direction": "T", "predicted_prob": 0.10, "outcome": False},
        {"threshold": 73.0, "direction": "T", "predicted_prob": 0.10, "outcome": False},
        {"threshold": 70.5, "direction": "B", "predicted_prob": 0.20, "outcome": False},
    ]
    unified = unify_legs_to_exceedance(legs)
    assert unified is not None
    assert [leg.threshold for leg in unified] == [70.0, 72.0, 74.0]
    assert [leg.exceedance_prob for leg in unified] == pytest.approx([0.90, 0.70, 0.10])
    assert is_coherent_exceedance([leg.exceedance_prob for leg in unified]) is True
    # The high was in [72,73]: it exceeded 70 and 72, and did not reach 74.
    assert [leg.exceedance_outcome for leg in unified] == [True, True, False]


def test_unify_refuses_two_winners_because_a_partition_has_one():
    """Exactly one cell of a partition settles YES. Two is incoherent settlement data."""
    legs = [
        {"threshold": 70.0, "direction": "T", "predicted_prob": 0.10, "outcome": True},
        {"threshold": 70.5, "direction": "B", "predicted_prob": 0.20, "outcome": True},
        {"threshold": 72.5, "direction": "B", "predicted_prob": 0.60, "outcome": False},
        {"threshold": 73.0, "direction": "T", "predicted_prob": 0.10, "outcome": False},
    ]
    assert unify_legs_to_exceedance(legs) is None


def test_unify_duplicate_threshold_conflict_rejected():
    # Under the partition grammar a `T` at the same strike as a `B` is neither tail, so
    # it cannot be placed — rejected for that reason rather than by outcome collision.
    legs = [
        {"threshold": 79.0, "direction": "T", "predicted_prob": 0.6, "outcome": True},
        {"threshold": 79.0, "direction": "B", "predicted_prob": 0.6, "outcome": True},
    ]
    # T79 YES => exceedance YES; B79 YES => exceedance NO. Conflict at 79.
    assert unify_legs_to_exceedance(legs) is None


def test_unify_missing_field_returns_none():
    assert unify_legs_to_exceedance([{"threshold": 79.0, "direction": "T"}]) is None


# ── Coherence gate ──────────────────────────────────────────────────────────


def test_coherent_monotone_accepted():
    assert is_coherent_exceedance(np.array([0.9, 0.6, 0.3, 0.1])) is True


def test_noninc_within_tolerance_accepted():
    # 1e-9 float wobble is not a real incoherence.
    assert is_coherent_exceedance(np.array([0.6, 0.6 + 1e-9, 0.3])) is True


def test_increasing_exceedance_rejected():
    # P(Y>=t) rising with t is impossible for a coherent CDF.
    assert is_coherent_exceedance(np.array([0.3, 0.6, 0.9])) is False


# ── Realized-value derivation (boundary choice) ─────────────────────────────


def test_derive_y_interior_uses_highest_yes_threshold():
    t = np.array([75.0, 79.0, 83.0, 85.0])
    # Y in [79, 83): T75/T79 YES, rest NO -> y = 79 (lower boundary).
    assert derive_realized_value(t, [True, True, False, False]) == pytest.approx(79.0)


def test_derive_y_all_no_uses_sentinel():
    t = np.array([75.0, 79.0, 83.0])
    assert derive_realized_value(t, [False, False, False]) == pytest.approx(bottom_sentinel(t))


def test_derive_y_all_yes_uses_top_threshold():
    t = np.array([75.0, 79.0, 83.0])
    assert derive_realized_value(t, [True, True, True]) == pytest.approx(83.0)


def test_derive_y_non_monotone_step_rejected():
    t = np.array([75.0, 79.0, 83.0])
    # [YES, NO, YES] is not a monotone exceedance step -> cannot locate y.
    assert derive_realized_value(t, [True, False, True]) is None


# ── Event-level scoreboard (mirrors compute_scalar_bracket_scoreboard) ──────


def _high_leg(city, date, thr, direction, prob, outcome, *, predicted_at=_T0):
    """A settled weather daily-high ladder leg as a ledger-shaped row."""
    cid = f"KXHIGH{city}-{date}-{direction}{thr}"
    return {
        "contract_id": cid,
        "predicted_prob": prob,
        "outcome": outcome,
        "predicted_at": predicted_at,
        "settled_at": predicted_at,
    }


# The VENUE's real ladder, fetched from Kalshi 2026-09-18 (KXHIGHCHI-26SEP18 in full):
#
#     T70     less     cap=70     "is less than 70 degrees"
#     B70.5   between  [70, 71]
#     B72.5   between  [72, 73]
#     T73     greater  floor=73   "is greater than 73 degrees"
#
# An earlier version of this fixture built `thresholds=(75, 79, 83)` with EVERY leg a
# "T", i.e. a pure threshold ladder with no intervals at all. That shape does not exist:
# across all 360 weather events in the ledger, on all five stations, 100% carry intervals
# and NOT ONE is a pure-T ladder. The fixture was invented, and because the scorer was
# written to match it, fourteen tests passed while the scorer inverted every bottom tail
# in production. A fixture that does not model the source cannot catch a convention bug —
# this one encoded the bug and then defended it.
#
# `probs`/`outcomes` are over the partition CELLS in ascending order:
#     (Y < 70, [70,71], [72,73], Y > 73)
# Exactly one cell settles YES, because the event is a partition.
_LESS_STRIKE = 70
_BRACKETS = ("70.5", "72.5")
_GREATER_STRIKE = 73


def _high_event(city, date, probs, outcomes, *, predicted_at=_T0):
    legs = [
        _high_leg(city, date, _LESS_STRIKE, "T", probs[0], outcomes[0], predicted_at=predicted_at)
    ]
    for i, b in enumerate(_BRACKETS):
        legs.append(
            _high_leg(city, date, b, "B", probs[i + 1], outcomes[i + 1], predicted_at=predicted_at)
        )
    legs.append(
        _high_leg(
            city, date, _GREATER_STRIKE, "T", probs[3], outcomes[3], predicted_at=predicted_at
        )
    )
    return legs


def test_scoreboard_scores_two_complete_events():
    # Two NY-high events, realized in [79,83) both times (T75/T79 YES, T83 NO).
    rows = _high_event("NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, True, False))
    rows += _high_event("NY", "26JUN29", (0.05, 0.25, 0.65, 0.05), (False, False, True, False))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="weather_v2",
        model_version=1,
        domain="weather",
        metric="daily_high",
        bootstrap_n=200,
    )
    assert isinstance(r, WeatherCrpsResult)
    assert r.metric_kind == "crps"
    assert r.units == "degrees"
    assert r.n_events == 2
    assert r.n_legs == 6
    assert r.crps is not None and r.crps > 0
    assert r.crps_ci_low is not None and r.crps_ci_high is not None
    assert r.crps_ci_low <= r.crps <= r.crps_ci_high
    assert r.brier is not None  # calibration diagnostic present
    assert r.health["brier_is_diagnostic_only"] is True


def test_scoreboard_perfect_forecast_event_scores_zero():
    # A step forecast that nails the [79,83) bracket -> per-event CRPS 0.
    rows = _high_event("NY", "26JUN28", (0.0, 0.0, 1.0, 0.0), (False, False, True, False))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.crps == pytest.approx(0.0, abs=1e-9)


def test_scoreboard_decision_time_dedup_keeps_earliest():
    rows = _high_event("NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, True, False))
    # A later rescan of the [72,73] leg with a different prob must NOT win.
    rows.append(_high_leg("NY", "26JUN28", "72.5", "B", 0.2, True, predicted_at=_T1))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    baseline = compute_weather_crps_scoreboard(
        _high_event("NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, True, False)),
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.crps == pytest.approx(baseline.crps)


def test_scoreboard_incomplete_event_dropped_and_counted():
    rows = _high_event(
        "NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, None, False)
    )  # leg unsettled
    rows += _high_event(
        "NY", "26JUN29", (0.05, 0.25, 0.65, 0.05), (False, False, True, False)
    )  # good
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.health["n_incomplete_events"] == 1


def test_a_partition_cannot_produce_an_incoherent_ladder():
    """Exceedance is a CUMULATIVE SUM over the partition, so it is monotone by construction.

    This test previously fed "rising probabilities" and asserted the event was dropped as
    incoherent. Under the real geometry that input is not incoherent at all — it is simply
    a distribution with more mass low down, and the cumulative sum is non-increasing
    whatever the masses are. The incoherent ladders the old code surfaced were an artifact
    of reading each leg as an independent exceedance; they were never a property of the
    venue's data.

    `is_coherent_exceedance` is still exercised directly by
    `test_increasing_exceedance_rejected`, which is where that gate belongs.
    """
    rows = _high_event("NY", "26JUN28", (0.5, 0.3, 0.1, 0.1), (False, False, True, False))
    rows += _high_event("NY", "26JUN29", (0.05, 0.25, 0.65, 0.05), (False, False, True, False))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 2, "both events are coherent under the partition construction"
    assert r.health["n_incoherent_events"] == 0


def test_scoreboard_single_threshold_event_rejected():
    rows = [_high_leg("NY", "26JUN28", 79, "T", 0.7, True)]  # only one leg
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 0
    assert r.health["n_incoherent_events"] == 1


def test_scoreboard_filters_to_target_metric():
    # A daily_high event + a snowfall event; ask for daily_high only.
    high = _high_event("NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, True, False))
    snow = [
        {
            "contract_id": "KXSNOW-26JUN28-NY-S2",
            "predicted_prob": 0.3,
            "outcome": False,
            "predicted_at": _T0,
            "settled_at": _T0,
        },
        {
            "contract_id": "KXSNOW-26JUN28-NY-S4",
            "predicted_prob": 0.1,
            "outcome": False,
            "predicted_at": _T0,
            "settled_at": _T0,
        },
    ]
    r = compute_weather_crps_scoreboard(
        high + snow,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1  # snowfall event excluded from the daily_high series
    assert r.metric == "daily_high"


def test_scoreboard_explicit_realized_value_preferred():
    # Provide the true temperature (81.4) — more precise than the boundary (79).
    rows = _high_event("NY", "26JUN28", (0.0, 0.0, 1.0, 0.0), (False, False, True, False))
    for row in rows:
        row["realized_value"] = 81.4
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    # All mass in [72,73], so the reconstructed atom is at the bracket floor 72;
    # |72 - 81.4| = 9.4.
    assert r.crps == pytest.approx(9.4, abs=1e-9)


def test_scoreboard_below_two_events_has_no_ci():
    rows = _high_event("NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, True, False))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.crps_ci_low is None and r.crps_ci_high is None


def test_scoreboard_handles_mixed_TB_legs_via_parser():
    # A real mixed ladder (T and B contracts), parsed from contract ids. Realized 80.
    rows = [
        _high_leg("NY", "26JUN28", 70, "T", 0.10, False),  # less tail:   Y < 70
        _high_leg("NY", "26JUN28", "70.5", "B", 0.20, False),  # [70, 71]
        _high_leg("NY", "26JUN28", "72.5", "B", 0.60, True),  # [72, 73] <- settled
        _high_leg("NY", "26JUN28", 73, "T", 0.10, False),  # greater tail: Y > 73
    ]
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    # Four contracts, three thresholds: the interval floors (70, 72) plus the top tail's
    # first integer (74). The bottom tail contributes no threshold of its own — its
    # complement IS the exceedance at the lowest interval floor.
    assert r.n_legs == 3
    assert r.crps is not None and r.crps >= 0


# ── Sidecar shape + subscriber stub ─────────────────────────────────────────


def test_sidecar_record_shape():
    rows = _high_event("NY", "26JUN28", (0.1, 0.2, 0.6, 0.1), (False, False, True, False))
    rows += _high_event("NY", "26JUN29", (0.05, 0.25, 0.65, 0.05), (False, False, True, False))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="weather_v2",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    rec = weather_crps_sidecar_record(r)
    assert rec["metric_kind"] == "crps"
    assert rec["units"] == "degrees"
    assert rec["rank_ic"] is None  # honest: no single IC for a CDF forecast
    assert rec["value"] == r.crps
    assert rec["ci_metric"] == "crps"
    assert rec["metric"] == "daily_high"


def test_subscriber_integration_is_a_deferred_stub():
    with pytest.raises(NotImplementedError, match="operator review"):
        subscriber_integration_stub()


# ── DECISION 2: bottom-sentinel physical floor + visibility counters ─────────


def test_bottom_sentinel_clamps_to_physical_floor():
    # Snow ladder [1, 3, 5]: raw sentinel = 1 − (3−1) = −1 (physically impossible inches).
    t = np.array([1.0, 3.0, 5.0])
    assert bottom_sentinel(t) == pytest.approx(-1.0)  # unclamped (legacy behaviour)
    assert bottom_sentinel(t, floor=0.0) == pytest.approx(0.0)  # clamped UP to the floor
    # Temperature is unbounded below — floor=None leaves the sentinel negative-capable.
    assert bottom_sentinel(np.array([70.0, 75.0]), floor=None) == pytest.approx(65.0)


def test_derive_realized_value_respects_floor():
    t = np.array([1.0, 3.0, 5.0])
    # All-NO → y = the FLOORED sentinel (0.0), not the raw −1.0.
    assert derive_realized_value(t, [False, False, False], floor=0.0) == pytest.approx(0.0)


def test_floor_keeps_perfect_below_ladder_zero_for_bounded_metric():
    # A forecast that (correctly) puts all mass below a bounded ladder still scores 0
    # when y and the sentinel use the SAME floor (the consistency invariant).
    t = [1.0, 3.0, 5.0]
    y = bottom_sentinel(np.asarray(t), floor=0.0)
    assert y == pytest.approx(0.0)
    assert weather_crps(t, [0.0, 0.0, 0.0], y, floor=0.0) == pytest.approx(0.0, abs=1e-12)


def test_exact_on_interior_strike_scores_zero():
    # Realized lands EXACTLY on an interior strike; a step forecast that nails it (all
    # mass at 80 via P≥80=1, P≥81=0) scores exactly 0 (left-endpoint tie-break).
    t = [78.0, 79.0, 80.0, 81.0]
    assert weather_crps(t, [1.0, 1.0, 1.0, 0.0], 80.0) == pytest.approx(0.0, abs=1e-12)


def test_scoreboard_counts_explicit_vs_fallback_y():
    # One event carries an explicit realized_value (DECISION 1, width-invariant), the
    # other falls back to the boundary; the mix is surfaced so heavy fallback reliance
    # (a conditional-bias risk) is measurable.
    explicit = _high_event("NY", "26JUN28", (0.0, 0.0, 1.0, 0.0), (False, False, True, False))
    for row in explicit:
        row["realized_value"] = 81.4
    fallback = _high_event("NY", "26JUN29", (0.05, 0.25, 0.65, 0.05), (False, False, True, False))
    r = compute_weather_crps_scoreboard(
        explicit + fallback, model_id="m", model_version=1, domain="weather", metric="daily_high"
    )
    assert r.n_events == 2
    assert r.health["n_explicit_y"] == 1
    assert r.health["n_fallback_y"] == 1


def test_scoreboard_counts_below_ladder_and_subthreshold_mass():
    # Realized 60 is below the lowest strike (70) and the forecast leaves real mass
    # below it (P(Y<70)=0.3). Both sentinel-influence flags fire.
    # Realized 60 is below the whole ladder, so the `less` tail is the cell that settled.
    rows = _high_event("NY", "26JUN28", (0.3, 0.3, 0.3, 0.1), (True, False, False, False))
    for row in rows:
        row["realized_value"] = 60.0
    r = compute_weather_crps_scoreboard(
        rows, model_id="m", model_version=1, domain="weather", metric="daily_high"
    )
    assert r.n_events == 1
    assert r.health["n_y_below_ladder"] == 1
    assert r.health["n_sub_threshold_mass_events"] == 1
    assert r.health["sentinel_floor"] is None  # daily_high has no physical floor
