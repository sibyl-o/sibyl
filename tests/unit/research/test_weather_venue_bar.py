"""Bar v4 (``weather-venue-bar-v4``), build items 1-4 and 9 of ADR-026 Amendment 2026-10-19.

The amendment is the spec; each test names the rule it pins. The six required controls
of §θ⁰ are marked CONTROL 1-6 (control 4, the simulations, is in
``test_weather_venue_sim.py``). Bar v3 must not move: its tests are first.
"""

from __future__ import annotations

import dataclasses
import json
import math
import random
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import sibyl.research.tournament as T
import sibyl.research.weather_venue_bar as vb
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import weather_predictor as wp
from sibyl.research.weather_venue_bounds import (
    cluster_bootstrap_bounds,
    cluster_se,
    dates_needed,
    eb_lower_bound,
    lag1_autocorr,
    range_term_cents,
)
from sibyl.research.weather_venue_spec import (
    EDGE_CLAIM_V4,
    UNBUILT_ITEMS,
    VENUE_EDGE_CLAIM,
    VENUE_PNL_GATE_V1,
    CopyDiagnosticThreshold,
    RegistrationRefused,
    registration_blockers,
    require_registrable,
)

_REPO = Path(__file__).resolve().parents[3]
_FIXTURE = Path(__file__).parent / "fixtures" / "weather_venue_bar" / "cohort_sample.json"
SPEC = VENUE_PNL_GATE_V1
CITIES = ("CHI", "DEN", "LAX", "MIA", "NY")


class _AllFill:
    """A test double for build item 5: every event's recorder rebuilds, every fill fills."""

    def event_problem(self, event: vb.Event, at: datetime) -> str | None:
        return None

    def leg_fillable(self, event: vb.Event, position: vb.Position, at: datetime) -> bool:
        return True


class _NeverFill(_AllFill):
    def leg_fillable(self, event: vb.Event, position: vb.Position, at: datetime) -> bool:
        return False


def _leg(t: str, b: int | None, a: int | None, *, p: float = 0.2, age_s: float = 10.0,
         decided: datetime | None = None) -> vb.Leg:  # fmt: skip
    at = decided or D0
    return vb.Leg(t, p, b, a, at - timedelta(seconds=age_s))


D0 = datetime(2026, 10, 20, 13, 0, tzinfo=UTC)


def _event(
    day: date,
    city: str,
    legs: list[tuple[str, int, int, float]],
    yes: str | None,
    *,
    decided: datetime | None = None,
    extra_legs: tuple[str, ...] = (),
    results: dict[str, bool] | None = None,
) -> vb.Event:
    decided = decided or datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(
        hours=13
    )
    cutoff = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=15)
    lg = tuple(vb.Leg(t, p, b, a, decided - timedelta(seconds=10)) for t, b, a, p in sorted(legs))
    tickers = [t for t, *_ in legs] + list(extra_legs)
    res = results if results is not None else {t: t == yes for t in tickers}
    venue_event = tickers[0].rsplit("-", 1)[0]
    return vb.Event(
        key=f"WX:DAILY_HIGH:{day.isoformat()}:{city}", target_date=day, city=city,
        venue_event=venue_event, decided_at=decided, cutoff=cutoff, legs=lg,
        venue_legs=frozenset(tickers), results=res,
    )  # fmt: skip


# ---- bar v3 stays byte-identical ---------------------------------------------------


def test_bar_v3_digests_are_unchanged():
    """Bar v3, its paired gate, its state file and the S2' live gate's pin do not move."""
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    assert T.WEATHER_PROMOTION_BAR_V3.digest() == "046a5e7c3cbda2db"
    assert PAIRED_GATE_V1.digest() == "5df25b41a17be1b2"
    assert T.WEATHER_PROMOTION_BAR_V3.paired_gate.startswith("paired-gate-v1:5df25b41a17be1b2: ")
    assert T.WEATHER_PROMOTION_BAR is T.WEATHER_PROMOTION_BAR_V3
    assert T.WeatherTournament.PROMOTION_BAR is T.WEATHER_PROMOTION_BAR_V3
    assert T.paired_gate_spec(T.WEATHER_PROMOTION_BAR_V3) is PAIRED_GATE_V1
    assert T.WEATHER_VENUE_STATE_PATH == Path(
        "data/research/tournament_state_weather_venue_v3.json"
    )
    assert T.default_state_path("weather") == T.WEATHER_VENUE_STATE_PATH
    text = (_REPO / "scripts" / "check_v111_weather.py").read_text(encoding="utf-8")
    assert 'PINNED_BAR_DIGEST = "046a5e7c3cbda2db"' in text


def test_bar_v4_is_not_wired_into_any_run():
    """Bar v4 is library code plus a read-only report: the weekly weather round, the live
    gate, the tournament and every deploy unit leave it alone, and the tournament has no
    paired gate for it (a WeatherTournament handed bar v4 keeps the latch)."""
    import ast

    assert T.paired_gate_spec(T.WEATHER_PROMOTION_BAR_V4) is None

    def imported(rel: str) -> set[str]:
        tree = ast.parse((_REPO / rel).read_text(encoding="utf-8"))
        out: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                out.add(node.module)
                out |= {f"{node.module}.{a.name}" for a in node.names}
            elif isinstance(node, ast.Import):
                out |= {a.name for a in node.names}
        return {m for m in out if "weather_venue" in m}

    # The tournament imports only the spec's constants, to name bar v4; never the scorer.
    assert imported("src/sibyl/research/tournament.py") == {
        "sibyl.research.weather_venue_spec",
        "sibyl.research.weather_venue_spec.EDGE_CLAIM_V4",
        "sibyl.research.weather_venue_spec.VENUE_PNL_GATE_V1",
    }
    for rel in (
        "scripts/tournament_round.py",
        "src/sibyl/research/weather_live_gate.py",
        "src/sibyl/research/weather_fitness.py",
        "src/sibyl/research/weather_paired_gate.py",
        "src/sibyl/research/weather_predictor.py",
    ):
        assert imported(rel) == set(), rel
    hits = [
        p
        for p in (_REPO / "deploy").rglob("*")
        if p.is_file() and "weather_venue_bar" in p.read_text(encoding="utf-8", errors="ignore")
    ]
    assert hits == []


def test_bar_v4_constant_names_its_spec_and_claim():
    bar = T.WEATHER_PROMOTION_BAR_V4
    assert bar.version == "weather-venue-bar-v4"
    assert bar.edge_claim == EDGE_CLAIM_V4
    assert bar.paired_gate.startswith(f"venue-pnl-gate-v1:{SPEC.digest()}: ")
    assert bar.digest() not in {"046a5e7c3cbda2db", T.WEATHER_PROMOTION_BAR_V2.digest()}


@pytest.mark.parametrize("name", [f.name for f in dataclasses.fields(vb.VenuePnlGateSpec)])
def test_bar_v4s_digest_moves_with_every_spec_field(name):
    old = getattr(SPEC, name)
    if old is None:
        new: Any = "x"
    elif isinstance(old, bool):
        new = not old
    elif isinstance(old, int):
        new = old + 1
    elif isinstance(old, float):
        new = old + 0.01
    elif isinstance(old, tuple):
        new = (*old, "x")
    else:
        new = old + "x"
    spec = dataclasses.replace(SPEC, **{name: new})
    assert spec.digest() != SPEC.digest()


def test_the_spec_carries_the_amendments_numbers():
    """Every number decided in the amendment, copied (Open questions 2-6, 10, 11)."""
    s = SPEC
    assert (s.delta_cents, s.margin_cents, s.contracts, s.alpha, s.n_boot) == (
        0,
        1,
        1,
        0.05,
        10_000,
    )
    assert (s.range_cents, s.k_cum_start) == (200, 11)
    assert (s.quote_max_age_s, s.order_latency_s, s.recorder_void_frac) == (120, 2, 0.10)
    assert s.quote_strictly_before_decision is True
    assert (s.min_events, s.min_dates, s.min_events_per_city, s.min_traded_events) == (
        150,
        40,
        15,
        100,
    )
    assert s.rare_trader_cutoff_events == 450 == 3 * s.min_events
    assert s.near_copy_market_weight == "9/10" and s.near_copy_controls == ("9/10", "19/20")


def test_unset_fields_refuse_registration():
    """The fee-schedule hash, design Δ, ρ₁*, copy threshold, city set and constructions are
    unset, and each one refuses registration on its own; so do the unbuilt items."""
    blockers = registration_blockers(SPEC)
    for word in (
        "fee_schedule_sha256", "design_delta_cents", "rho1_cap", "copy_diagnostic_threshold",
        "city_set", "constructions_sha256", "item 5", "item 7", "look-1",
    ):  # fmt: skip
        assert any(word in b for b in blockers), word
    with pytest.raises(RegistrationRefused):
        require_registrable(SPEC)
    full = dataclasses.replace(
        SPEC, fee_schedule_sha256="0" * 64, design_delta_cents=20, rho1_cap=0.3,
        copy_diagnostic_threshold=CopyDiagnosticThreshold(1.0, 0.5), city_set=CITIES,
        constructions_sha256="0" * 64,
    )  # fmt: skip
    assert registration_blockers(full) == list(UNBUILT_ITEMS)
    with pytest.raises(RegistrationRefused):
        require_registrable(full)


# ---- the costs ---------------------------------------------------------------------


def test_fee_is_mains_whole_cent_taker_fee_and_symmetric():
    for p in range(1, 100):
        assert vb.fee_cents(p) == kalshi_fee_cents(p, 1) == math.ceil(7 * p * (100 - p) / 10_000)
        assert vb.fee_cents(p) >= 1
        assert vb.fee_cents(100 - p) == vb.fee_cents(p)


# ---- quotable and tradable (§Definitions) ------------------------------------------


@pytest.mark.parametrize(
    ("bid", "ask", "why"),
    [
        (None, 50, vb.QUOTE_MISSING), (40, None, vb.QUOTE_MISSING),
        (0, 5, vb.QUOTE_ONE_SIDED), (95, 100, vb.QUOTE_ONE_SIDED),
        (50, 50, vb.QUOTE_LOCKED_OR_CROSSED), (51, 50, vb.QUOTE_LOCKED_OR_CROSSED),
        (-1, 5, vb.QUOTE_OUT_OF_RANGE), (5, 101, vb.QUOTE_OUT_OF_RANGE),
        (True, 5, vb.QUOTE_OUT_OF_RANGE), (4.0, 5, vb.QUOTE_OUT_OF_RANGE),
        (1, 2, None), (98, 99, None), (1, 99, None),
    ],
)  # fmt: skip
def test_quotable_is_two_sided_integer_cents(bid, ask, why):
    assert vb.quote_problem(bid, ask) == why


def test_tradable_needs_a_quote_strictly_before_and_at_most_120s_old():
    ok = _leg("K-B1", 40, 42, age_s=120)
    assert vb.tradable_problem(ok, D0) is None
    assert vb.tradable_problem(_leg("K-B1", 40, 42, age_s=120.001), D0) == vb.QUOTE_TOO_OLD
    assert vb.tradable_problem(_leg("K-B1", 40, 42, age_s=0), D0) == vb.QUOTE_AT_OR_AFTER_DECISION
    assert vb.tradable_problem(_leg("K-B1", 40, 42, age_s=-5), D0) == vb.QUOTE_AT_OR_AFTER_DECISION
    assert vb.tradable_problem(vb.Leg("K-B1", 0.2, 40, 42, None), D0) == vb.QUOTE_TIME_MISSING
    assert vb.tradable_problem(_leg("K-B1", 42, 42), D0) == vb.QUOTE_LOCKED_OR_CROSSED


def test_an_untradable_leg_never_becomes_the_position():
    """The amendment's unit test: a leg with quote_observed_at >= predicted_at, or older
    than 120 s, never becomes the position, however large its edge."""
    p = {"K-B1": 0.99, "K-B2": 0.99, "K-B3": 0.99}
    legs = [
        _leg("K-B1", 10, 12, age_s=0),  # at the decision: look-ahead
        _leg("K-B2", 10, 12, age_s=121),  # stale
        _leg("K-B3", 40, 42, age_s=30),  # tradable, smaller edge
    ]
    pos = vb.select_position(legs, p, D0)
    assert pos is not None and pos.ticker == "K-B3"
    assert vb.select_position(legs[:2], p, D0) is None


# ---- the one position and its P&L (§The paired statistic) --------------------------


def test_one_position_largest_edge_ties_to_the_lower_ticker():
    legs = [_leg("K-B2", 30, 32), _leg("K-B1", 30, 32), _leg("K-B3", 60, 62)]
    probs = {"K-B1": 0.40, "K-B2": 0.40, "K-B3": 0.40}
    # YES on B1/B2: 40 - 32 - f(32)=2 -> 6. NO on B3 at 100 - 60 = 40: 60 - 40 - f(40)=2 -> 18.
    pos = vb.select_position(legs, probs, D0)
    assert (pos.ticker, pos.side, pos.price_cents, pos.fee_cents) == ("K-B3", "no", 40, 2)
    probs["K-B3"] = 0.61  # no NO edge, no YES edge at 61 vs 62
    pos = vb.select_position(legs, probs, D0)
    assert (pos.ticker, pos.side) == ("K-B1", "yes"), "a tie goes to the lower ticker"


def test_the_margin_is_one_cent_net_of_fee():
    leg = _leg("K-B1", 40, 42)
    f = vb.fee_cents(42)
    assert vb.select_position([leg], {"K-B1": (42 + f + 1) / 100}, D0) is not None
    assert vb.select_position([leg], {"K-B1": (42 + f + 0.99) / 100}, D0) is None


def test_pnl_formulas():
    yes = vb.Position("K", "yes", 42, vb.fee_cents(42), 3.0)
    no = vb.Position("K", "no", 58, vb.fee_cents(58), 3.0)  # bid 42
    assert vb.pnl_cents(yes, True) == 100 - 42 - 2 and vb.pnl_cents(yes, False) == -44
    assert vb.pnl_cents(no, False) == 42 - 0 - 2 and vb.pnl_cents(no, True) == 42 - 100 - 2
    assert isinstance(vb.pnl_cents(no, True), int)


def test_an_unfillable_selection_books_zero_with_no_fallback():
    day = date(2026, 10, 20)
    ev = _event(day, "NY", [("K-B1", 30, 32, 0.5), ("K-B2", 50, 52, 0.62)], "K-B1")
    theta = vb.family_theta(Fraction(0), Fraction(1))
    sc = vb.score_event(theta, ev, _NeverFill())
    assert sc.position is not None and sc.position.ticker == "K-B1"  # edge 50-32-2 = 16
    assert sc.filled is False and sc.g_cents == 0
    filled = vb.score_event(theta, ev, _AllFill())
    assert filled.g_cents == 100 - 32 - 2


# ---- settlement and event eligibility ----------------------------------------------


def _pop(events, **kw):
    return vb.population(events, registered_at=None, city_set=None, fill=_AllFill(), **kw)


def test_at_most_one_yes_per_event_and_an_all_no_event_is_scored():
    day = date(2026, 10, 20)
    legs = [("K-B1", 30, 32, 0.3), ("K-B2", 40, 42, 0.3)]
    two = _event(day, "NY", legs, None, results={"K-B1": True, "K-B2": True})
    none = _event(day, "CHI", legs, None, results={"K-B1": False, "K-B2": False})
    pop = _pop([two, none])
    assert pop.excluded == {vb.EV_MORE_THAN_ONE_YES: 1}
    assert [e.key for e in pop.scored] == [none.key]


def test_a_yes_on_a_listed_leg_outside_the_pass_still_counts():
    day = date(2026, 10, 20)
    ev = _event(
        day, "NY", [("K-B1", 30, 32, 0.3)], None, extra_legs=("K-T9",),
        results={"K-B1": True, "K-T9": True},
    )  # fmt: skip
    assert _pop([ev]).excluded == {vb.EV_MORE_THAN_ONE_YES: 1}


def test_an_undecided_quotable_leg_excludes_the_event_for_every_theta():
    day = date(2026, 10, 20)
    ev = _event(day, "NY", [("K-B1", 30, 32, 0.3), ("K-B2", 40, 42, 0.3)], None,
                results={"K-B1": False})  # fmt: skip
    assert _pop([ev]).excluded == {vb.EV_QUOTABLE_LEG_UNDECIDED: 1}
    # An undecided NON-quotable leg does not: it can never be traded.
    ev2 = _event(day, "NY", [("K-B1", 30, 32, 0.3), ("K-B2", 0, 42, 0.3)], None,
                 results={"K-B1": False})  # fmt: skip
    assert len(_pop([ev2]).scored) == 1


def test_an_event_with_no_tradable_leg_is_scored_at_zero():
    day = date(2026, 10, 20)
    ev = _event(day, "NY", [("K-B1", 0, 32, 0.9), ("K-B2", 42, 42, 0.9)], None,
                results={"K-B1": False, "K-B2": False})  # fmt: skip
    pop = _pop([ev])
    assert len(pop.scored) == 1
    assert vb.score_event(vb.family_theta(Fraction(0), Fraction(1)), ev, _AllFill()).g_cents == 0


def test_first_decided_result_wins_and_a_later_disagreement_is_reported():
    t0 = datetime(2026, 10, 21, tzinfo=UTC)
    rows = [
        {"ticker": "K-B1", "venue_result": "", "venue_status": "active", "fetched_at": t0},
        {"ticker": "K-B1", "venue_result": "yes", "venue_status": "determined", "fetched_at": t0 + timedelta(hours=1)},
        {"ticker": "K-B1", "venue_result": "no", "venue_status": "finalized", "fetched_at": t0 + timedelta(hours=2)},
        {"ticker": "K-B2", "venue_result": "no", "venue_status": "disputed", "fetched_at": t0},
        {"ticker": "K-B3", "venue_result": "scalar", "venue_status": "finalized", "fetched_at": t0},
        {"ticker": "K-B4", "venue_result": "YES", "venue_status": "Finalized", "fetched_at": t0 + timedelta(days=9)},
    ]  # fmt: skip
    first, disagree = vb.first_decided_results(rows, as_of=t0 + timedelta(days=1))
    assert first == {"K-B1": True}
    assert disagree == frozenset({"K-B1"})
    first, _ = vb.first_decided_results(rows, as_of=None)
    assert first["K-B4"] is True


def test_the_recorder_stub_voids_every_look():
    """Build item 5 is not built: every event is recorder_unavailable, the look is VOID
    (more than 10% of otherwise-eligible events), and nothing can PASS."""
    events = _oracle_round(45)
    rep = vb.score_run(
        events, [vb.venue_identity(), *_perfect_challengers()], fill=vb.RecorderNotBuilt(),
        look_at="2026-12-07T07:41:00+00:00", matrix_tag="t", registered_at=None,
        r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    assert rep.look_status == vb.VOID and rep.look_code == vb.LOOK_VOID_RECORDER
    assert rep.pop.excluded == {vb.EV_RECORDER_UNAVAILABLE: len(events)}
    assert all(r.status != vb.PASS for r in rep.records)
    assert vb.theta0_control_holds(rep)


def test_recorder_void_threshold_is_strictly_above_ten_percent():
    events = _oracle_round(45)
    keys = sorted(e.key for e in events)

    class _Some(_AllFill):
        def __init__(self, n: int) -> None:
            self.bad = set(keys[:n])

        def event_problem(self, event, at):
            return vb.EV_RECORDER_UNAVAILABLE if event.key in self.bad else None

    n = len(events)
    at10 = int(n * 0.10)
    spec = _firing_spec()

    def look(k):
        return vb.score_run(
            events, [vb.venue_identity()], fill=_Some(k), look_at="x", matrix_tag="t",
            registered_at=None, r2_verdict="PASS", spec=spec,
        ).look_code  # fmt: skip

    assert look(at10) != vb.LOOK_VOID_RECORDER
    assert look(at10 + 1) == vb.LOOK_VOID_RECORDER


# ---- eligibility (§θ⁰: price-only and near-copy controls) --------------------------


def test_the_family_points_classify_by_declared_construction():
    """w = 1 puts zero weight on the incumbent: price-only, whatever s. The amendment's
    Q6 premise counted 11 non-control family points; by its own definition 3 of 12 have
    a = 0 (w = 1 at s = 3/4, 1, 5/4), so 9 of 12 are challengers. K_cum's default start
    stays the decided 11, which only widens every bound."""
    roles = {th.grid: vb.classify(th)[0] for th in vb.family_thetas()}
    price_only = {g for g, r in roles.items() if r == vb.CONTROL_PRICE_ONLY}
    assert price_only == {
        (Fraction(1), Fraction(3, 4)), (Fraction(1), Fraction(1)), (Fraction(1), Fraction(5, 4)),
    }  # fmt: skip
    assert sum(1 for r in roles.values() if r == vb.CHALLENGER) == 9
    assert roles[(Fraction(5, 6), Fraction(1))] == vb.CHALLENGER, "w = 5/6 stays a challenger"
    assert vb.k_cum() == 11 and vb.k_cum(extra_challengers=2) == 13


def test_the_near_copy_controls_and_the_line():
    ncs = vb.near_copy_controls()
    assert [vb.classify(t)[0] for t in ncs] == [vb.CONTROL_NEAR_COPY] * 2
    assert [t.construction.market_weight for t in ncs] == ["9/10", "19/20"]
    assert not {t.grid for t in ncs} & set(wp.FAMILY_GRID_V1)
    almost = vb.family_theta(Fraction(89, 100), Fraction(1), name="x")
    assert vb.classify(almost)[0] == vb.CHALLENGER


def _th(**kw: Any) -> vb.Theta:
    base = vb.family_theta(Fraction(1, 2), Fraction(1))
    return dataclasses.replace(base, construction=dataclasses.replace(base.construction, **kw))


@pytest.mark.parametrize(
    "kw",
    [
        {"inputs": ("incumbent_p_yes", "yes_mid", "yes_ask")},  # an undeclared quote read
        {"inputs": ("yes_mid",)},  # no incumbent
        {"market_weight": None},  # mid read, weight undeterminable
        {"market_weight": "not-a-number"},
        {"market_weight": "3/2"},
        {"market_weight": "1/3"},  # disagrees with the predictor's (a, b)
        {"sharpness": None},
        {"params": ()},
    ],
)
def test_eligibility_is_fail_closed_on_the_declared_construction(kw):
    assert vb.classify(_th(**kw))[0] == vb.CONTROL_PRICE_ONLY
    assert vb.classify(_th())[0] == vb.CHALLENGER


def test_a_construction_without_a_quote_input_is_a_challenger():
    th = vb.Theta("inc", vb.Construction("x", ("incumbent_p_yes",)), lambda e, leg: leg.p_inc)
    assert vb.classify(th)[0] == vb.CHALLENGER
    th2 = dataclasses.replace(th, construction=vb.Construction("x", ("incumbent_p_yes",), "1/2"))
    assert vb.classify(th2)[0] == vb.CONTROL_PRICE_ONLY


def test_raw_predictions_have_no_r1e_rescale():
    """Open question 8: the pure-market point predicts the mid itself on every quotable
    leg (it IS θ⁰), so it cannot trade; under R1e it bought the favourite."""
    pure = vb.family_theta(Fraction(1), Fraction(1))
    ev = _event(date(2026, 10, 20), "NY", [("K-B1", 84, 86, 0.9), ("K-B2", 9, 11, 0.05)], "K-B1")
    probs = vb.predictions(pure, ev)
    assert probs["K-B1"] == pytest.approx(0.85, abs=1e-12)
    assert probs["K-B2"] == pytest.approx(0.10, abs=1e-12)
    assert vb.select_position(ev.legs, probs, ev.decided_at) is None
    rescaled = {k: v / 0.85 * 0.95 for k, v in {"K-B1": 0.85}.items()}  # R1e, S=0.85, r=0.05
    assert vb.select_position(ev.legs[:1], rescaled, ev.decided_at).side == "yes"


# ---- CONTROL 1: θ⁰ trades nothing ----------------------------------------------------


def test_control1_theta0_edges_are_below_m_on_all_4851_quotes():
    theta0 = vb.venue_identity()
    n = 0
    for a in range(2, 100):
        for b in range(1, a):
            leg = _leg("K-B1", b, a)
            p = theta0.predict(None, leg)  # type: ignore[arg-type]
            assert 0.0 <= p <= 1.0
            assert vb.yes_edge_cents(p, leg) < SPEC.margin_cents - SPEC.edge_tol_cents
            assert vb.no_edge_cents(p, leg) < SPEC.margin_cents - SPEC.edge_tol_cents
            assert vb.select_position([leg], {"K-B1": p}, D0) is None
            n += 1
    assert n == 4851


def _fixture_events() -> list[vb.Event]:
    raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))

    def ts(v: str | None) -> datetime | None:
        return None if v is None else datetime.fromisoformat(v)

    cohort = [
        {
            **r,
            "predicted_at": ts(r["predicted_at"]),
            "quote_observed_at": ts(r["quote_observed_at"]),
        }
        for r in raw["cohort"]
    ]
    dets = [{**d, "fetched_at": ts(d["fetched_at"])} for d in raw["determinations"]]
    legs: dict[str, set[str]] = {}
    for t in raw["legs"]:
        legs.setdefault(t.rsplit("-", 1)[0], set()).add(t)
    events, excluded = vb.build_events(cohort, venue_legs=legs, determinations=dets, as_of=None)
    assert not excluded
    return events


def test_control1_theta0_on_recorded_cohort_rows_trades_nothing_and_fails():
    """θ⁰ through the production scorer on RECORDED cohort rows (gmk, read-only,
    2026-11-28; 20 events, 4 target dates): 0 trades, G ≡ 0, control verdict FAIL."""
    events = _fixture_events()
    rep = vb.score_run(
        events, vb.weekly_thetas(), fill=_AllFill(), look_at="2026-11-28T15:38:27+00:00",
        matrix_tag="fixture", registered_at=None, r2_verdict=None,
    )  # fmt: skip
    assert len(rep.pop.scored) >= 15, rep.pop.excluded
    t0 = next(r for r in rep.records if r.role == vb.CONTROL_VENUE_IDENTITY)
    assert (t0.n_selected_eligible, t0.n_selected, t0.n_traded, t0.sum_g_cents) == (0, 0, 0, 0)
    assert t0.n_events == len(rep.pop.scored)
    assert t0.mean_cents == 0.0 and t0.se_cents == 0.0 and t0.lb_t is None
    assert t0.status == vb.CONTROL and t0.control_verdict == vb.FAIL
    assert rep.run_void is None and vb.theta0_control_holds(rep)
    pure = next(r for r in rep.records if r.name == vb.family_theta(*vb.PURE_MARKET_GRID).name)
    assert pure.role == vb.CONTROL_PRICE_ONLY and pure.n_selected_eligible == 0
    # The recorded legs include every rejection reason the funnel names.
    assert (
        rep.legs_eligible.quotable > 0
        and rep.legs_eligible.venue_legs >= rep.legs_eligible.pass_legs
    )


# ---- CONTROL 2: an oracle passes a synthetic round --------------------------------


def _oracle_round(n_dates: int, *, seed: int = 7) -> list[vb.Event]:
    """``n_dates`` x 5 cities, 4 legs each, one YES; cheap asks (5-15¢), so a θ that knows
    the verdict earns 84-94¢ an event."""
    rng = random.Random(seed)
    out = []
    for d in range(n_dates):
        day = date(2027, 1, 1) + timedelta(days=d)
        for c, city in enumerate(CITIES):
            yes_k = rng.randrange(4)
            legs = []
            for k in range(4):
                ask = rng.randint(5, 15)
                legs.append(
                    (f"KX{city}-{day:%y%b%d}-B{k}", ask - 1, ask, 1.0 if k == yes_k else 0.0)
                )
            out.append(_event(day, city, legs, legs[yes_k][0]))
    return out


def _perfect_challengers() -> list[vb.Theta]:
    """The family's identity point (w = 0) over an incumbent that knows the verdict: a
    CHALLENGER that should pass."""
    return [vb.family_theta(Fraction(0), Fraction(1))]


def _firing_spec(**kw: Any) -> vb.VenuePnlGateSpec:
    """A TEST spec whose look fires at 45 dates (range term 64.56¢ at K_cum 11)."""
    fields: dict[str, Any] = {"design_delta_cents": 65, "rho1_cap": 0.9, "city_set": CITIES}
    return dataclasses.replace(SPEC, **(fields | kw))


def test_control2_the_oracle_must_pass():
    events = _oracle_round(45)
    spec = _firing_spec()
    assert range_term_cents(45, 11, spec) == pytest.approx(64.56, abs=0.01)
    rep = vb.score_run(
        events, [vb.venue_identity(), vb.oracle(), *_perfect_challengers()], fill=_AllFill(),
        look_at="2027-02-15T00:00:00+00:00", matrix_tag="synthetic", registered_at=None,
        r2_verdict="PASS", spec=spec,
    )  # fmt: skip
    assert rep.look_status == vb.PASS, rep.look_detail
    rec = {r.name: r for r in rep.records}
    assert rec["oracle"].control_verdict == vb.WOULD_PASS
    ch = rec[_perfect_challengers()[0].name]
    assert ch.role == vb.CHALLENGER and ch.status == vb.PASS, (ch.code, ch.detail)
    assert ch.n_traded == 225 and ch.lb_t > 0 and ch.lb_eb > 0
    assert ch.venue_edge is None, "a selection PASS never writes venue_edge"
    assert rec["venue_identity_theta0"].control_verdict == vb.FAIL
    # The gate is not broken, so θ⁰'s FAIL means something; with R2 unmeasured nothing passes.
    rep2 = vb.score_run(
        events, [vb.venue_identity(), *_perfect_challengers()], fill=_AllFill(), look_at="x",
        matrix_tag="synthetic", registered_at=None, r2_verdict=None, spec=spec,
    )  # fmt: skip
    assert rep2.look_code == "r2_unmeasured"
    assert all(r.status != vb.PASS for r in rep2.records)


# ---- CONTROL 3: forced traders, exact P&L sums ------------------------------------


def _forced_round() -> list[vb.Event]:
    """Events whose legs include quotes where f(a) != f(100 - b) (e.g. bid 10, ask 20:
    f(90) = 1, f(20) = 2), at every outcome."""
    rng = random.Random(11)
    out = []
    for d in range(12):
        day = date(2027, 3, 1) + timedelta(days=d)
        for city in CITIES:
            legs = []
            for k in range(5):
                b = rng.randint(1, 90)
                a = rng.randint(b + 1, min(b + 12, 99))
                legs.append((f"KX{city}-{day:%y%b%d}-B{k}", b, a, 0.2))
            yes = rng.choice([leg[0] for leg in legs] + [None])
            out.append(_event(day, city, legs, yes))
    return out


def _expected_forced(
    events: list[vb.Event], side: str
) -> tuple[list[tuple[str, str]], int, list[tuple[vb.Leg, bool]]]:
    """Independently of the scorer: per event the forced legs, the lowest ticker taken
    (every forced edge is exactly 1¢), and Σ of the amendment's formula over them."""
    picks, total, trades = [], 0, []
    for ev in sorted(events, key=lambda e: e.key):
        forced = []
        for leg in ev.legs:
            a, b = leg.ask, leg.bid
            if side == "yes" and a + kalshi_fee_cents(a, 1) + 1 <= 99:
                forced.append(leg)
            if side == "no" and b - kalshi_fee_cents(100 - b, 1) - 1 >= 1:
                forced.append(leg)
        if not forced:
            continue
        leg = min(forced, key=lambda x: x.ticker)
        y = ev.results[leg.ticker]
        if side == "yes":
            total += 100 * y - leg.ask - kalshi_fee_cents(leg.ask, 1)
        else:
            total += leg.bid - 100 * y - kalshi_fee_cents(100 - leg.bid, 1)
        picks.append((ev.key, leg.ticker))
        trades.append((leg, y))
    return picks, total, trades


@pytest.mark.parametrize("side", ["yes", "no"])
def test_control3_forced_traders_book_the_exact_sum(side):
    events = _forced_round()
    theta = vb.forced_yes() if side == "yes" else vb.forced_no()
    for ev in events:
        for p in vb.predictions(theta, ev).values():
            assert 0.0 <= p <= 1.0
    scores = [vb.score_event(theta, ev, _AllFill()) for ev in sorted(events, key=lambda e: e.key)]
    picks, expected, trades = _expected_forced(events, side)
    got = [(s.key, s.position.ticker) for s in scores if s.position is not None]
    assert got == picks
    assert all(s.position.side == side for s in scores if s.position is not None)
    assert sum(s.g_cents for s in scores) == expected
    assert len(trades) > 20 and any(y for _, y in trades) and not all(y for _, y in trades)
    if side == "no":
        assert any(
            kalshi_fee_cents(leg.ask, 1) != kalshi_fee_cents(100 - leg.bid, 1) for leg, _ in trades
        )

    f = lambda p: kalshi_fee_cents(p, 1)  # noqa: E731
    mutants: dict[str, Any] = {
        "mid_fill": lambda leg, y: 100 * y - (leg.ask + leg.bid) / 2 - f(round((leg.ask + leg.bid) / 2))
        if side == "yes" else (100 - (leg.ask + leg.bid) / 2) - 100 * y - f(round(100 - (leg.ask + leg.bid) / 2)),
        "no_fee": lambda leg, y: 100 * y - leg.ask if side == "yes" else leg.bid - 100 * y,
    }  # fmt: skip
    if side == "no":
        mutants |= {
            "no_cost_at_bid": lambda leg, y: 100 * (1 - y) - leg.bid - f(100 - leg.bid),
            "no_payoff_at_100y": lambda leg, y: 100 * y - (100 - leg.bid) - f(100 - leg.bid),
            "no_fee_on_yes_ask": lambda leg, y: leg.bid - 100 * y - f(leg.ask),
        }
    for name, mutant in mutants.items():
        assert sum(mutant(leg, y) for leg, y in trades) != expected, f"{name} survives"


# ---- CONTROL 5: θ⁰'s record never says beats_venue ---------------------------------


def test_control5_theta0_record_has_no_beats_venue():
    rep = vb.score_run(
        _fixture_events(), vb.weekly_thetas(), fill=_AllFill(), look_at="x", matrix_tag="t",
        registered_at=None, r2_verdict=None,
    )  # fmt: skip
    t0 = next(r for r in rep.records if r.role == vb.CONTROL_VENUE_IDENTITY)
    text = json.dumps(dataclasses.asdict(t0), default=str)
    assert "beats_venue" not in text
    assert "beats" not in EDGE_CLAIM_V4 and t0.edge_claim == EDGE_CLAIM_V4
    for field_text in dataclasses.asdict(T.WEATHER_PROMOTION_BAR_V4).values():
        assert "beats_venue" not in str(field_text)


# ---- CONTROL 6: the per-run θ⁰ void rule ------------------------------------------


def test_control6_a_run_without_theta0_is_refused():
    with pytest.raises(ValueError, match="θ⁰"):
        vb.score_run(
            _oracle_round(3), _perfect_challengers(), fill=_AllFill(), look_at="x",
            matrix_tag="t", registered_at=None, r2_verdict=None,
        )  # fmt: skip


def test_control6_a_theta0_that_trades_voids_the_run():
    broken = dataclasses.replace(
        vb.venue_identity(), predict=lambda e, leg: min(1.0, leg.ask / 100 + 0.05)
    )
    rep = vb.score_run(
        _oracle_round(45), [broken, *_perfect_challengers()], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    assert rep.run_void == vb.RUN_VOID_VENUE_IDENTITY and rep.look_status == vb.VOID
    assert all(r.status != vb.PASS for r in rep.records)
    assert not vb.theta0_control_holds(rep)


def test_control6_the_pure_market_point_trading_voids_the_run():
    pure = vb.family_theta(*vb.PURE_MARKET_GRID)
    broken = dataclasses.replace(pure, predict=lambda e, leg: min(1.0, leg.ask / 100 + 0.05))
    rep = vb.score_run(
        _oracle_round(45), [vb.venue_identity(), broken, *_perfect_challengers()],
        fill=_AllFill(), look_at="x", matrix_tag="t", registered_at=None, r2_verdict="PASS",
        spec=_firing_spec(),
    )  # fmt: skip
    assert rep.run_void == vb.RUN_VOID_PURE_MARKET_TRADES
    assert all(r.status != vb.PASS for r in rep.records)


# ---- the three verdict paths --------------------------------------------------------


def test_controls_stay_out_of_the_joint_max():
    events = _oracle_round(45)
    rep = vb.score_run(
        events, [vb.venue_identity(), vb.oracle(), *_perfect_challengers()], fill=_AllFill(),
        look_at="x", matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    assert rep.bounds is not None and rep.bounds.n_live == 1
    assert rep.bounds.c_joint is not None
    assert all(c >= rep.bounds.z for c in rep.bounds.crit.values())


def test_a_never_trading_challenger_fails_at_the_cutoff_and_waits_before_it():
    never = vb.Theta(
        "never",
        vb.Construction("x", ("incumbent_p_yes",)),
        lambda e, leg: (leg.bid + leg.ask) / 200,
    )
    spec = _firing_spec()
    small = vb.score_run(
        _oracle_round(45), [vb.venue_identity(), never], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=spec,
    )  # fmt: skip
    rec = next(r for r in small.records if r.name == "never")
    assert (rec.status, rec.code) == (vb.INCONCLUSIVE, vb.AWAITING_TRADES)
    big = vb.score_run(
        _oracle_round(90), [vb.venue_identity(), never], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=spec,
    )  # fmt: skip
    rec = next(r for r in big.records if r.name == "never")
    assert (rec.status, rec.code) == (vb.FAIL, vb.NEVER_TRADED)
    assert rec.sum_g_cents == 0 and rec.lb_t is None


def test_a_rare_trader_is_no_go_at_450_events():
    def rare(e: vb.Event, leg: vb.Leg) -> float:
        hit = e.target_date.day % 3 == 0 and e.city == "NY"
        return leg.p_inc if hit else (leg.bid + leg.ask) / 200

    th = vb.Theta("rare", vb.Construction("x", ("incumbent_p_yes",)), rare)
    rep = vb.score_run(
        _oracle_round(90), [vb.venue_identity(), th], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    rec = next(r for r in rep.records if r.name == "rare")
    assert 0 < rec.n_traded < 100
    assert (rec.status, rec.code) == (vb.FAIL, vb.INSUFFICIENT_TRADES)


def test_a_challenger_that_trades_with_zero_se_fails():
    """All wins of one size: se 0, no bootstrap-t pass, so the conjunction fails."""
    events = []
    for d in range(45):
        day = date(2027, 1, 1) + timedelta(days=d)
        for city in CITIES:
            t = f"KX{city}-{day:%y%b%d}-B0"
            events.append(_event(day, city, [(t, 9, 10, 1.0)], t))
    rep = vb.score_run(
        events, [vb.venue_identity(), *_perfect_challengers()], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    ch = next(r for r in rep.records if r.role == vb.CHALLENGER)
    assert ch.n_traded == 225 and ch.se_cents == 0.0
    assert (ch.status, ch.code) == (vb.FAIL, vb.ZERO_SE)


def test_serial_dependence_above_the_cap_fails_and_an_unset_cap_cannot_pass():
    events = _oracle_round(45)
    tight = _firing_spec(rho1_cap=-1.0)
    rep = vb.score_run(
        events, [vb.venue_identity(), *_perfect_challengers()], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=tight,
    )  # fmt: skip
    ch = next(r for r in rep.records if r.role == vb.CHALLENGER)
    assert (ch.status, ch.code) == (vb.FAIL, vb.SERIAL_DEPENDENCE_ABOVE_CAP)
    unset = dataclasses.replace(_firing_spec(), rho1_cap=None)
    rep = vb.score_run(
        events, [vb.venue_identity(), *_perfect_challengers()], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=unset,
    )  # fmt: skip
    ch = next(r for r in rep.records if r.role == vb.CHALLENGER)
    assert (ch.status, ch.code) == (vb.FAIL, vb.RHO1_CAP_UNSET)


def test_the_look_waits_on_the_design_delta_and_the_floors():
    events = _oracle_round(45)
    for spec, code in (
        (dataclasses.replace(_firing_spec(), design_delta_cents=None), vb.DESIGN_DELTA_UNSET),
        (_firing_spec(design_delta_cents=20), vb.RANGE_TERM_ABOVE_DESIGN_DELTA),
        (dataclasses.replace(_firing_spec(), city_set=None), vb.FLOORS_UNMET),
        (_firing_spec(min_dates=46), vb.FLOORS_UNMET),
    ):
        rep = vb.score_run(
            events, [vb.venue_identity(), *_perfect_challengers()], fill=_AllFill(), look_at="x",
            matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=spec,
        )  # fmt: skip
        ch = next(r for r in rep.records if r.role == vb.CHALLENGER)
        assert (ch.status, ch.code) == (vb.INCONCLUSIVE, code)


def test_the_copy_diagnostic_is_reported_and_reclassifies_once_pinned():
    events = _oracle_round(45)
    nc_like = vb.family_theta(Fraction(89, 100), Fraction(1), name="nearish")
    thetas = [vb.venue_identity(), *vb.near_copy_controls(), nc_like, *_perfect_challengers()]
    rep = vb.score_run(
        events, thetas, fill=_AllFill(), look_at="x", matrix_tag="t", registered_at=None,
        r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    rec = {r.name: r for r in rep.records}
    assert rec["nearish"].role == vb.CHALLENGER and rec["nearish"].mean_abs_dev_cents is not None
    assert rec["nearish"].share_matching_near_copy == 1.0
    # A near-copy control is compared with the OTHER near-copy, never with itself.
    one = vb.score_run(
        events, [vb.venue_identity(), vb.near_copy_controls()[0]], fill=_AllFill(), look_at="x",
        matrix_tag="t", registered_at=None, r2_verdict="PASS", spec=_firing_spec(),
    )  # fmt: skip
    assert one.records[1].n_selected_eligible > 0
    assert one.records[1].share_matching_near_copy is None
    pinned = _firing_spec(copy_diagnostic_threshold=CopyDiagnosticThreshold(0.0, 0.0))
    rep = vb.score_run(
        events, thetas, fill=_AllFill(), look_at="x", matrix_tag="t", registered_at=None,
        r2_verdict="PASS", spec=pinned,
    )  # fmt: skip
    rec = {r.name: r for r in rep.records}
    assert rec["nearish"].share_matching_near_copy is not None
    assert rec["nearish"].role == vb.CONTROL_NEAR_COPY
    assert rec["nearish"].role_reason == "reclassified by the behavioural copy diagnostic"


# ---- the bounds -------------------------------------------------------------------


def test_dates_needed_and_range_terms_match_the_amendment():
    assert dates_needed(20, 11, SPEC) == 144 and dates_needed(20, 12, SPEC) == 146
    assert range_term_cents(40, 11, SPEC) == pytest.approx(72.8, abs=0.05)
    assert range_term_cents(40, 1, SPEC) == pytest.approx(44.1, abs=0.05)
    assert range_term_cents(1, 11, SPEC) is None
    assert range_term_cents(144, 11, SPEC) <= 20 < range_term_cents(143, 11, SPEC)


def test_the_range_bound_formula():
    x = np.asarray([10.0, -20.0, 30.0, 5.0, 0.0])
    rb = eb_lower_bound(x, 11, SPEC)
    big_l = math.log(2 / (0.05 / 11))
    n = 5
    want = x.mean() - math.sqrt(2 * x.var(ddof=1) * big_l / n) - 7 * 200 * big_l / (3 * (n - 1))
    assert rb.lb == pytest.approx(want, rel=1e-12)
    with pytest.raises(ValueError):
        eb_lower_bound(np.asarray([0.0, 100.5]), 11, SPEC)


def test_cluster_se_with_one_event_a_date_is_the_iid_se():
    g = np.asarray([3.0, -1.0, 4.0, 1.0, -5.0, 9.0])
    m, se = cluster_se(g, np.ones(6))
    assert m == pytest.approx(g.mean()) and se == pytest.approx(g.std(ddof=1) / math.sqrt(6))


def test_the_cluster_bootstrap_resamples_dates_jointly_and_floors_c_at_z():
    rng = np.random.default_rng(1)
    sizes = np.full(50, 5.0)
    sums = {"a": rng.normal(10, 30, 50), "b": rng.normal(5, 30, 50), "ctl": rng.normal(0, 30, 50)}
    idx = rng.integers(0, 50, size=(2000, 50))
    b = cluster_bootstrap_bounds(sums, sizes, idx, joint=["a", "b"], alpha=0.05, k_cum=11)
    assert b.n_live == 2 and b.crit["a"] == b.crit["b"] >= b.z
    assert b.crit["ctl"] >= b.z
    for k in ("a", "b", "ctl"):
        assert b.lbs[k] == pytest.approx(b.means[k] - b.crit[k] * b.ses[k])
    zero = cluster_bootstrap_bounds(
        {"z": np.zeros(50)}, sizes, idx, joint=["z"], alpha=0.05, k_cum=11
    )
    assert zero.lbs["z"] is None and zero.n_live == 0


def test_lag1_autocorrelation():
    assert lag1_autocorr(np.asarray([1.0, 2.0])) is None
    assert lag1_autocorr(np.zeros(10)) is None
    alt = np.asarray([1.0, -1.0] * 20)
    assert lag1_autocorr(alt) < -0.9
    trend = np.arange(40, dtype=float)
    assert lag1_autocorr(trend) > 0.9


# ---- building events from recorded rows -------------------------------------------


def test_build_events_takes_the_latest_pass_before_the_cutoff():
    events = _fixture_events()
    raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    for ev in events:
        assert ev.decided_at is None or ev.decided_at < ev.cutoff
        later = [
            r for r in raw["cohort"]
            if r["event_ticker"] == ev.key
            and ev.decided_at is not None
            and ev.decided_at < datetime.fromisoformat(r["predicted_at"]) < ev.cutoff
        ]  # fmt: skip
        assert later == []


def test_build_events_refuses_a_row_that_is_not_p_yes():
    row = {"contract_id": "KXHIGHNY-26OCT20-B1", "event_ticker": "WX:DAILY_HIGH:2026-10-20:NY",
           "predicted_at": D0, "predicted_prob": 0.3, "side": "no", "quote_bid_cents": 1,
           "quote_ask_cents": 2, "quote_observed_at": D0}  # fmt: skip
    with pytest.raises(vb.ProbabilityConventionError):
        vb.build_events([row], venue_legs={}, determinations=[], as_of=None)


def test_build_events_keeps_an_event_with_no_pre_cutoff_pass_as_no_decision_pass():
    late = datetime(2026, 10, 20, 23, 0, tzinfo=UTC)
    row = {"contract_id": "KXHIGHNY-26OCT20-B1", "event_ticker": "WX:DAILY_HIGH:2026-10-20:NY",
           "predicted_at": late, "predicted_prob": 0.3, "side": "yes", "quote_bid_cents": 1,
           "quote_ask_cents": 2, "quote_observed_at": late}  # fmt: skip
    events, _ = vb.build_events([row], venue_legs={}, determinations=[], as_of=None)
    assert len(events) == 1 and events[0].decided_at is None
    assert _pop(events).excluded == {vb.EV_NO_DECISION_PASS: 1}


# ---- venue_edge: only a confirmed look-1 writes it (build item 9) -----------------


def test_venue_edge_is_written_only_from_a_confirmed_look1():
    with pytest.raises(vb.Look1NotBuilt):
        vb.confirm_look1()
    with pytest.raises(TypeError):
        vb.Look1Confirmation("x", vb.CHALLENGER, 200, 50, 150, 1.0, 1.0)
    rec = vb.ThetaRecord("x", vb.CHALLENGER, "", vb.Construction("k", ()))
    assert rec.venue_edge is None
    ok = vb.Look1Confirmation("x", vb.CHALLENGER, 200, 50, 150, 1.0, 1.0, token=vb._LOOK1_TOKEN)
    assert vb.write_venue_edge(rec, ok).venue_edge == VENUE_EDGE_CLAIM == "beats_venue_net_of_costs"
    ctl = dataclasses.replace(rec, role=vb.CONTROL_NEAR_COPY)
    with pytest.raises(ValueError):
        vb.write_venue_edge(ctl, ok)
    weak = dataclasses.replace(ok, lb_eb=0.0)
    with pytest.raises(ValueError):
        vb.write_venue_edge(rec, weak)
    other = dataclasses.replace(ok, theta_name="y")
    with pytest.raises(ValueError):
        vb.write_venue_edge(rec, other)
