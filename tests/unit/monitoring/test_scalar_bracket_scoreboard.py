"""Unit tests for the scalar-bracket (crypto) event-level scoreboard compute
(ADR-021 PR-3): decision-time dedup, partition-completeness gate, price ordering,
event-level RPS aggregation, and the RPS sidecar shape.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.monitoring.scoreboard import (
    ScoreboardConfig,
    compute_scalar_bracket_scoreboard,
    scalar_bracket_sidecar_record,
)

_CFG = ScoreboardConfig(bootstrap_n=200, domains=("crypto",))
_T0 = datetime(2026, 6, 1, tzinfo=UTC)
_T1 = datetime(2026, 6, 1, 1, tzinfo=UTC)


def _bracket(eid, cid, prob, outcome, floor, cap, *, predicted_at=_T0):
    return {
        "scalar_bracket_event_id": eid,
        "contract_id": cid,
        "predicted_prob": prob,
        "outcome": outcome,
        "floor_strike": floor,
        "cap_strike": cap,
        "predicted_at": predicted_at,
    }


def _event(eid, *, probs=(0.2, 0.5, 0.3), realized=1):
    # 3 ordered brackets: less[None,100], between[100,110], greater[110,None].
    edges = [(None, 100.0), (100.0, 110.0), (110.0, None)]
    return [
        _bracket(eid, f"{eid}-{i}", probs[i], (i == realized), edges[i][0], edges[i][1])
        for i in range(3)
    ]


def test_two_complete_events_scored():
    rows = _event("E1") + _event("E2")
    r = compute_scalar_bracket_scoreboard(
        rows, model_id="crypto_v16b", model_version=1, domain="crypto", config=_CFG
    )
    assert r.metric_kind == "rps"
    assert r.n_events == 2
    assert r.rps == pytest.approx(0.065)  # both events: [.2,.5,.3] realized=1
    assert r.top1_hit_rate == pytest.approx(1.0)  # argmax (.5) == realized
    assert r.top1_baseline == pytest.approx(1 / 3)
    assert r.n_brackets == 6
    assert r.brier is not None  # diagnostic present
    assert r.health["brier_is_diagnostic_only"] is True


def test_decision_time_dedup_keeps_earliest():
    # Same bracket scanned twice: earlier (_T0) prob 0.5 must win over later 0.9.
    rows = _event("E1")
    rows.append(
        _bracket("E1", "E1-1", 0.9, True, 100.0, 110.0, predicted_at=_T1)
    )  # later rescan, different prob
    r = compute_scalar_bracket_scoreboard(
        rows, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.n_events == 1
    # If the earliest (0.5) won, RPS == 0.065; if the 0.9 rescan leaked in it would differ.
    assert r.rps == pytest.approx(0.065)


def test_incomplete_partitions_dropped_not_scored():
    unsettled = _event("U")
    unsettled[2]["outcome"] = None  # a bracket not yet settled
    two_yes = _event("TY")
    two_yes[0]["outcome"] = True  # now two brackets settled YES — invalid partition
    good = _event("G")
    r = compute_scalar_bracket_scoreboard(
        unsettled + two_yes + good,
        model_id="m",
        model_version=1,
        domain="crypto",
        config=_CFG,
    )
    assert r.n_events == 1  # only G scored
    assert r.health["n_incomplete_events"] == 2


def test_price_ordering_independent_of_row_order():
    # Shuffle the bracket rows; the score must reflect price order, not row order.
    rows = _event("E1")
    shuffled = [rows[2], rows[0], rows[1]]
    r = compute_scalar_bracket_scoreboard(
        shuffled, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.rps == pytest.approx(0.065)  # same as ordered
    assert r.top1_hit_rate == pytest.approx(1.0)


def test_far_miss_scores_worse_than_near_miss_at_event_level():
    # Event A: mass on the realized bracket (good). Event B: mass far from realized.
    good = _event("A", probs=(0.1, 0.8, 0.1), realized=1)
    bad = _event("B", probs=(0.8, 0.1, 0.1), realized=2)  # mass on bracket 0, settle 2
    ra = compute_scalar_bracket_scoreboard(
        good, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    rb = compute_scalar_bracket_scoreboard(
        bad, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert ra.rps < rb.rps  # the model that located the region better scores lower


def test_void_exclusion_is_measured_in_health_and_sidecar():
    # An event with one permanently-open bracket (outcome=None, e.g. a voided /
    # never-resolved leg) is dropped as incomplete — and that exclusion must be
    # MEASURED, not silent: counted in health['n_incomplete_events'] AND surfaced
    # in the sidecar record (panel review 2026-06-28).
    good = _event("G")
    voided = _event("V")
    voided[2]["outcome"] = None  # the greater tail never settles → perpetual void
    r = compute_scalar_bracket_scoreboard(
        good + voided, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.n_events == 1  # only the clean event scored
    assert r.health["n_incomplete_events"] == 1  # the voided event measured
    rec = scalar_bracket_sidecar_record(r)
    assert rec["n_incomplete_events"] == 1  # exclusion visible on the portal sidecar


def test_sidecar_is_rps_shaped_not_rank_ic():
    rows = _event("E1") + _event("E2")
    r = compute_scalar_bracket_scoreboard(
        rows, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    rec = scalar_bracket_sidecar_record(r)
    assert rec["metric_kind"] == "rps"
    assert rec["rps"] == pytest.approx(0.065)
    assert rec["ci_metric"] == "rps"
    assert rec["n_observations"] == 2  # EVENTS, not 6 bracket rows
    assert rec["rank_ic"] is None  # never fabricated for a partition
    assert rec["top1_baseline"] == pytest.approx(1 / 3)
