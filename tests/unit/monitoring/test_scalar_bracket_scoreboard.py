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


def _bracket(
    eid, cid, prob, outcome, floor, cap, *, predicted_at=_T0, market_cents=None, side="yes"
):
    # `side` defaults to "yes" because these fixtures write `market_cents` as
    # canonical P(YES). Real ledger rows ALWAYS carry a side — verified on gmk:
    # 1,049,102 'no', 10,165 'yes', 0 NULL — and `canonical_market_p_yes_cents`
    # fails closed without one, because a missing side means the polarity is
    # UNKNOWN, not canonical.
    return {
        "scalar_bracket_event_id": eid,
        "contract_id": cid,
        "predicted_prob": prob,
        "outcome": outcome,
        "floor_strike": floor,
        "cap_strike": cap,
        "predicted_at": predicted_at,
        "market_price_cents": market_cents,
        "side": side,
    }


def _event(eid, *, probs=(0.2, 0.5, 0.3), realized=1, market_cents=(None, None, None)):
    # 3 ordered brackets: less[None,100], between[100,110], greater[110,None].
    edges = [(None, 100.0), (100.0, 110.0), (110.0, None)]
    return [
        _bracket(
            eid,
            f"{eid}-{i}",
            probs[i],
            (i == realized),
            edges[i][0],
            edges[i][1],
            market_cents=market_cents[i],
        )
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


def test_uncalibrated_partition_dropped_not_renormalized():
    # P0b Σp firewall: a COMPLETE partition (all settled, exactly one YES) whose
    # per-bracket probabilities do NOT sum to ~1 must be DROPPED, never scored —
    # ranked_probability_score would otherwise renormalize (p/total) an
    # un-normalized ladder into a fake distribution and emit a number that is not a
    # real RPS. Tracked in n_uncalibrated_events, SEPARATE from n_incomplete_events.
    over = _event("OVER", probs=(0.85, 0.5, 0.3))  # Σ=1.65, one YES, all settled
    under = _event("UNDER", probs=(0.05, 0.05, 0.05))  # Σ=0.15
    good = _event("G")  # Σ=1.0
    r = compute_scalar_bracket_scoreboard(
        over + under + good,
        model_id="crypto_v16b",
        model_version=1,
        domain="crypto",
        config=_CFG,
    )
    assert r.n_events == 1  # only the coherent partition scored
    assert r.health["n_uncalibrated_events"] == 2
    assert r.health["n_incomplete_events"] == 0  # NOT lumped with void/incomplete
    # The dropped partitions never reach the RPS, so the headline is the clean one.
    assert r.rps == pytest.approx(0.065)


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


# ── Market-relative baseline (migration 049, S3) ────────────────────────────
#
# Hand-computed fixtures (3 ordered brackets, realized = middle):
#   model  [.2,.5,.3]  → CDF [.2,.7]; obs [0,1] → RPS = (0.04 + 0.09)/2 = 0.065
#   market [10,60,30]¢ → probs [.1,.6,.3] → CDF [.1,.7] → RPS = (0.01+0.09)/2 = 0.05
#   skill = market_rps − model_rps = 0.05 − 0.065 = −0.015 (market beat the model)


def test_market_baseline_known_by_hand():
    rows = _event("E1", market_cents=(10, 60, 30))
    r = compute_scalar_bracket_scoreboard(
        rows, model_id="crypto_v16b", model_version=1, domain="crypto", config=_CFG
    )
    assert r.n_events == 1
    assert r.rps == pytest.approx(0.065)  # model score untouched by the sidecar
    assert r.n_market_events == 1
    assert r.market_rps == pytest.approx(0.05)
    assert r.rps_skill == pytest.approx(-0.015)  # positive would mean model beats market
    assert r.health["n_market_events"] == 1
    assert r.health["n_market_ineligible_events"] == 0


def test_market_ladder_normalized_identically_to_model():
    # Market cents [40,100,60] sum to 200¢; after the SAME Σp normalization the
    # RPS primitive applies to the model vector, the ladder is [.2,.5,.3] — the
    # exact model vector — so market RPS must equal model RPS and skill == 0.
    rows = _event("E1", market_cents=(40, 100, 60))
    r = compute_scalar_bracket_scoreboard(
        rows, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.market_rps == pytest.approx(r.rps)
    assert r.market_rps == pytest.approx(0.065)
    assert r.rps_skill == pytest.approx(0.0)


def test_a_bracket_at_50c_is_a_REAL_PRICE_and_stays_eligible():
    """50¢ used to mean "the daemon had no quote". It no longer does.

    This test asserted the opposite until 2026-08-02, and was right to: the paper
    daemon wrote 50 when it had no quote, so any event containing one was scored
    against a fabricated ladder. Two things changed. The writers now declare an
    absent quote explicitly (`MARKET_PRICE_UNKNOWN_KEY` → NULL) and the historical
    fabrications were quarantined — measured on live gmk, 1,227,172 rows carry NULL
    and exactly 487 non-quarantined rows sit at 50¢, which are the genuine 50¢
    quotes the quarantine deliberately preserved.

    So the screen had nothing left to catch and a real cost: 50¢ is a coin-flip
    bracket, i.e. precisely the near-the-money strike a market quotes most tightly.
    Screening it voided the best-quoted events. Absence is NULL; that contract is
    pinned by `test_null_market_price_excludes_event_from_baseline_not_model`.
    """
    e1 = _event("E1", market_cents=(10, 60, 30))
    e2 = _event("E2", market_cents=(20, 50, 30))
    r = compute_scalar_bracket_scoreboard(
        e1 + e2, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.n_events == 2
    assert r.rps == pytest.approx(0.065)
    # BOTH events now carry a market ladder. Derived by hand, not read off the run:
    #   E1 market (.10,.60,.30) → 0.050;  E2 market (.20,.50,.30) → 0.065
    assert r.n_market_events == 2
    assert r.market_rps == pytest.approx(0.0575)  # mean(0.050, 0.065)
    assert r.rps_skill == pytest.approx(-0.0075)  # paired mean of (market − model)
    assert r.health["n_market_ineligible_events"] == 0


def test_null_market_price_excludes_event_from_baseline_not_model():
    e1 = _event("E1", market_cents=(10, 60, 30))
    e2 = _event("E2", market_cents=(20, None, 30))  # a NULL market price
    r = compute_scalar_bracket_scoreboard(
        e1 + e2, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.n_events == 2
    assert r.n_market_events == 1
    assert r.market_rps == pytest.approx(0.05)
    assert r.health["n_market_ineligible_events"] == 1


def test_no_eligible_events_is_null_safe_never_zero():
    # Every event ineligible: the model series still scores; the market sidecar is
    # NULL — never a fabricated 0 (fail-soft measurement honesty).
    #
    # BOTH events are all-NULL now. The second used to carry a 50¢ bracket and
    # relied on the placeholder screen to be ineligible; 50¢ is a real price today
    # (see `test_a_bracket_at_50c_is_a_REAL_PRICE_and_stays_eligible`), so using it
    # here would have quietly made this test assert nothing about the NULL path.
    e1 = _event("E1")  # market_cents default (None, None, None)
    e2 = _event("E2")  # likewise — absence, not a coin-flip price
    r = compute_scalar_bracket_scoreboard(
        e1 + e2, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.n_events == 2
    assert r.rps == pytest.approx(0.065)
    assert r.n_market_events == 0
    assert r.market_rps is None
    assert r.rps_skill is None
    assert r.health["n_market_ineligible_events"] == 2
    rec = scalar_bracket_sidecar_record(r)
    assert rec["market_rps"] is None
    assert rec["rps_skill"] is None
    assert rec["n_market_events"] == 0


def test_sidecar_carries_market_fields():
    rows = _event("E1", market_cents=(10, 60, 30))
    r = compute_scalar_bracket_scoreboard(
        rows, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    rec = scalar_bracket_sidecar_record(r)
    assert rec["market_rps"] == pytest.approx(0.05)
    assert rec["rps_skill"] == pytest.approx(-0.015)
    assert rec["n_market_events"] == 1
    # The model-side headline keys are unchanged (portal reader compatibility).
    assert rec["metric_kind"] == "rps"
    assert rec["rps"] == pytest.approx(0.065)


def test_market_baseline_uses_price_order_not_row_order():
    # Shuffle the rows: the market ladder must be scored in PRICE order (the
    # same `_bracket_sort_key` order as the model vector), not input order.
    rows = _event("E1", market_cents=(10, 60, 30))
    shuffled = [rows[2], rows[0], rows[1]]
    r = compute_scalar_bracket_scoreboard(
        shuffled, model_id="m", model_version=1, domain="crypto", config=_CFG
    )
    assert r.market_rps == pytest.approx(0.05)
    assert r.rps_skill == pytest.approx(-0.015)
