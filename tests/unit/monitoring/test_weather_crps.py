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


def test_unify_T_contract_keeps_prob_and_outcome():
    legs = [{"threshold": 79.0, "direction": "T", "predicted_prob": 0.7, "outcome": True}]
    # < 2 legs returns a 1-element list (the gate elsewhere rejects < 2); check mapping.
    unified = unify_legs_to_exceedance(legs)
    assert unified is not None
    leg = unified[0]
    assert leg.threshold == 79.0
    assert leg.exceedance_prob == pytest.approx(0.7)  # P(Y>=79) == prob
    assert leg.exceedance_outcome is True  # T YES == exceedance YES


def test_unify_B_contract_flips_prob_and_outcome():
    # B83.5 = P(Y < 83.5). Realized 80 -> B settles YES (80 < 83.5).
    legs = [{"threshold": 83.5, "direction": "B", "predicted_prob": 0.7, "outcome": True}]
    leg = unify_legs_to_exceedance(legs)[0]
    assert leg.exceedance_prob == pytest.approx(0.3)  # P(Y>=83.5) == 1 - 0.7
    assert leg.exceedance_outcome is False  # Y>=83.5 did NOT happen


def test_unify_mixed_TB_into_single_ascending_cdf():
    # Realized high = 80. T75/T79 YES; B83/B85 YES (80<83, 80<85) -> exceedance NO.
    legs = [
        {"threshold": 79.0, "direction": "T", "predicted_prob": 0.6, "outcome": True},
        {"threshold": 75.0, "direction": "T", "predicted_prob": 0.85, "outcome": True},
        {"threshold": 85.0, "direction": "B", "predicted_prob": 0.95, "outcome": True},
        {"threshold": 83.0, "direction": "B", "predicted_prob": 0.80, "outcome": True},
    ]
    unified = unify_legs_to_exceedance(legs)
    assert [leg.threshold for leg in unified] == [75.0, 79.0, 83.0, 85.0]  # ascending
    probs = [leg.exceedance_prob for leg in unified]
    assert probs == pytest.approx([0.85, 0.6, 0.2, 0.05])  # B -> 1-prob, non-increasing
    outs = [leg.exceedance_outcome for leg in unified]
    assert outs == [True, True, False, False]  # monotone step at 80


def test_unify_duplicate_threshold_conflict_rejected():
    # A T79 and a B79 at the same strike with CONFLICTING settled outcomes -> reject.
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


def _high_event(city, date, probs, outcomes, *, thresholds=(75, 79, 83), predicted_at=_T0):
    return [
        _high_leg(city, date, t, "T", probs[i], outcomes[i], predicted_at=predicted_at)
        for i, t in enumerate(thresholds)
    ]


def test_scoreboard_scores_two_complete_events():
    # Two NY-high events, realized in [79,83) both times (T75/T79 YES, T83 NO).
    rows = _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, False))
    rows += _high_event("NY", "26JUN29", (0.95, 0.6, 0.05), (True, True, False))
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
    rows = _high_event("NY", "26JUN28", (1.0, 1.0, 0.0), (True, True, False))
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
    rows = _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, False))
    # A later rescan of the T79 leg with a different prob must NOT win.
    rows.append(_high_leg("NY", "26JUN28", 79, "T", 0.2, True, predicted_at=_T1))
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    baseline = compute_weather_crps_scoreboard(
        _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, False)),
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.crps == pytest.approx(baseline.crps)


def test_scoreboard_incomplete_event_dropped_and_counted():
    rows = _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, None))  # leg unsettled
    rows += _high_event("NY", "26JUN29", (0.95, 0.6, 0.05), (True, True, False))  # good
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.health["n_incomplete_events"] == 1


def test_scoreboard_incoherent_event_dropped_and_counted():
    # An incoherent (increasing) exceedance ladder is surfaced, never scored.
    rows = _high_event("NY", "26JUN28", (0.1, 0.5, 0.9), (True, True, False))  # rising p
    rows += _high_event("NY", "26JUN29", (0.95, 0.6, 0.05), (True, True, False))  # good
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.health["n_incoherent_events"] == 1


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
    high = _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, False))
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
    rows = _high_event("NY", "26JUN28", (1.0, 1.0, 0.0), (True, True, False))
    for row in rows:
        row["realized_value"] = 81.4
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    # Mass all at 79; |79 - 81.4| = 2.4.
    assert r.crps == pytest.approx(2.4, abs=1e-9)


def test_scoreboard_below_two_events_has_no_ci():
    rows = _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, False))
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
        _high_leg("NY", "26JUN28", 75, "T", 0.85, True),
        _high_leg("NY", "26JUN28", 79, "T", 0.60, True),
        _high_leg("NY", "26JUN28", 83, "B", 0.80, True),  # B83 YES (80<83)
        _high_leg("NY", "26JUN28", 85, "B", 0.95, True),  # B85 YES (80<85)
    ]
    r = compute_weather_crps_scoreboard(
        rows,
        model_id="m",
        model_version=1,
        domain="weather",
        metric="daily_high",
    )
    assert r.n_events == 1
    assert r.n_legs == 4
    assert r.crps is not None and r.crps >= 0


# ── Sidecar shape + subscriber stub ─────────────────────────────────────────


def test_sidecar_record_shape():
    rows = _high_event("NY", "26JUN28", (0.9, 0.7, 0.1), (True, True, False))
    rows += _high_event("NY", "26JUN29", (0.95, 0.6, 0.05), (True, True, False))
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
    explicit = _high_event("NY", "26JUN28", (1.0, 1.0, 0.0), (True, True, False))
    for row in explicit:
        row["realized_value"] = 81.4
    fallback = _high_event("NY", "26JUN29", (0.95, 0.6, 0.05), (True, True, False))
    r = compute_weather_crps_scoreboard(
        explicit + fallback, model_id="m", model_version=1, domain="weather", metric="daily_high"
    )
    assert r.n_events == 2
    assert r.health["n_explicit_y"] == 1
    assert r.health["n_fallback_y"] == 1


def test_scoreboard_counts_below_ladder_and_subthreshold_mass():
    # Realized 60 is below the lowest strike (75) and the forecast leaves real mass
    # below it (p1=0.7 ⇒ 0.3 sub-threshold). Both sentinel-influence flags fire.
    rows = _high_event("NY", "26JUN28", (0.7, 0.4, 0.1), (False, False, False))
    for row in rows:
        row["realized_value"] = 60.0
    r = compute_weather_crps_scoreboard(
        rows, model_id="m", model_version=1, domain="weather", metric="daily_high"
    )
    assert r.n_events == 1
    assert r.health["n_y_below_ladder"] == 1
    assert r.health["n_sub_threshold_mass_events"] == 1
    assert r.health["sentinel_floor"] is None  # daily_high has no physical floor
