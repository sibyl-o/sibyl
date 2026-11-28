"""Bar v4 (``weather-venue-bar-v4``): the weather selection bar that beats the VENUE net of
costs. Build items 1-4 and 9 of ADR-026 "Amendment 2026-10-19"; the amendment is the
normative spec and every rule here cites it.

NOT REGISTERED AND NOT WIRED. Nothing runs this but ``scripts/weather_venue_bar_report.py``
(read-only, prints a report). The weekly ``sibyl-tournament-round@weather`` run judges
bar v3 and never imports this module: wiring bar v4 into v3's invocation would void v3's
round. :func:`sibyl.research.weather_venue_spec.registration_blockers` names what bar v4
still lacks.

THE STATISTIC (§The paired statistic). For one θ and one event, the θ's raw per-leg
P(YES) p_k (no R1e rest-cell rescale, Open question 8) on the event's QUOTABLE legs gives
candidate trades on its TRADABLE legs:

- YES at the ask a_k, net edge ``100·p_k − a_k − f(a_k)``;
- NO at ``100 − b_k``, net edge ``b_k − 100·p_k − f(100 − b_k)``;

each signalled if at least m = 1¢. :func:`select_position` takes ONE: the largest net
edge, ties to the lower ticker. That one function is shared with the shadow book of
look-1, so selection and confirmation book the same trade. A selected leg that proves
unfillable books 0, with no fallback. The realized P&L of one contract in cents is
``100·y − a − f(a)`` (YES) or ``b − 100·y − f(100 − b)`` (NO), f being
``kalshi_fee_cents(price, 1)``: whole cents, taker, on the TRADED price. The event's G is
that P&L, or 0 when it trades nothing. The venue scores 0.

THE LEGS (§Definitions). Quotable: ``1 <= bid < ask <= 99`` in integer cents. Tradable:
quotable, quote_observed_at strictly before the decision and at most 120 s older.
Fillable: tradable, and the book recorder (build item 5, NOT BUILT) shows a whole
contract at the price at the decision plus 2 s. Fillability is an injectable
:class:`Fillability`; this PR ships only :class:`RecorderNotBuilt`, which makes every
event ``recorder_unavailable``, so every look is VOID (> 10% excluded) and nothing can
PASS until item 5 lands.

THE CONTROLS (§θ⁰). θ⁰ predicts the touch mid and so trades nothing (it cannot: both
edges are < m at every one of the 4,851 integer quotes). It is scored in every run, and
a run where it trades, or is judged anything but FAIL, is VOID; so is a run where the
pure-market family point trades. Price-only θ (zero weight on the incumbent) and
near-copies (market weight >= 0.9) are controls: scored and recorded, never selected,
never in K_cum. Eligibility is fail-closed on the DECLARED construction
(:func:`classify`).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any, Protocol

import numpy as np

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import weather_predictor as wp
from sibyl.research.weather_fitness import (
    ProbabilityConventionError,
    _kalshi_event,
    _parse_event_key,
    _yes_mid,
    forecast_cutoff_utc,
)
from sibyl.research.weather_paired_gate import r2_permits
from sibyl.research.weather_venue_bounds import (
    ClusterBounds,
    Clustering,
    RangeBound,
    cluster_bootstrap_bounds,
    cluster_seed,
    clustering,
    eb_lower_bound,
    lag1_autocorr,
    range_term_cents,
    seeded_date_indices,
)
from sibyl.research.weather_venue_spec import (
    EDGE_CLAIM_V4,
    VENUE_EDGE_CLAIM,
    VENUE_PNL_GATE_V1,
    VenuePnlGateSpec,
    registration_blockers,
)

SPEC = VENUE_PNL_GATE_V1

# ---- leg reasons -----------------------------------------------------------------

QUOTE_MISSING = "quote_missing"
#: b = 0 or a = 100 is the absence of a side, not a quote.
QUOTE_ONE_SIDED = "quote_one_sided"
QUOTE_LOCKED_OR_CROSSED = "quote_locked_or_crossed"
QUOTE_OUT_OF_RANGE = "quote_out_of_range"
QUOTE_TIME_MISSING = "quote_time_missing"
QUOTE_AT_OR_AFTER_DECISION = "quote_at_or_after_decision"
QUOTE_TOO_OLD = "quote_older_than_max_age"

# ---- event exclusions (θ-independent, each counted X of N) -------------------------

EV_PRE_REGISTRATION = "predicted_before_registration"
EV_NO_DECISION_PASS = "no_decision_pass"
EV_LOOK_AHEAD = "decision_at_or_after_cutoff"
EV_MORE_THAN_ONE_YES = "more_than_one_yes"
EV_QUOTABLE_LEG_UNDECIDED = "quotable_leg_undecided"
EV_CITY_NOT_REGISTERED = "city_not_registered"
#: A recorder that cannot be rebuilt at the instant excludes the EVENT for every θ, never
#: a leg unfilled (§Decision time and quotes).
EV_RECORDER_UNAVAILABLE = "recorder_unavailable"
#: Raised by :func:`build_events` for rows it cannot form an event from.
EV_UNPARSEABLE = "unparseable_event"
EV_NO_TIMEZONE = "no_station_timezone"
EV_BAD_PROBABILITY = "bad_probability"
EV_DUPLICATE_LEG = "duplicate_leg_in_pass"
EV_SPANS_VENUE_EVENTS = "event_spans_venue_events"

#: Order matters only for which reason an event is counted under; every one is
#: θ-independent. The recorder check is LAST: the void rule's denominator is the
#: otherwise-eligible events (§Decision time and quotes).
EVENT_EXCLUSION_ORDER = (
    EV_NO_DECISION_PASS,
    EV_LOOK_AHEAD,
    EV_PRE_REGISTRATION,
    EV_CITY_NOT_REGISTERED,
    EV_MORE_THAN_ONE_YES,
    EV_QUOTABLE_LEG_UNDECIDED,
    EV_RECORDER_UNAVAILABLE,
)

# ---- verdicts ----------------------------------------------------------------------

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"
VOID = "VOID"
CONTROL = "CONTROL"

# Look codes.
LOOK_VOID_RECORDER = "look_void_recorder_unavailable"
LOOK_VOID_NO_PASSES = "look_void_no_decision_passes"
RUN_VOID_VENUE_IDENTITY = "run_void_venue_identity_defect"
RUN_VOID_PURE_MARKET_TRADES = "run_void_pure_market_trades"
FLOORS_UNMET = "floors_unmet"
AWAITING_TRADES = "awaiting_trades"
INSUFFICIENT_TRADES = "insufficient_trades"
NEVER_TRADED = "never_traded"
DESIGN_DELTA_UNSET = "design_delta_unset"
RANGE_TERM_ABOVE_DESIGN_DELTA = "range_term_above_design_delta"
ZERO_SE = "zero_se"
LB_T_NOT_ABOVE_DELTA = "bootstrap_t_lb_not_above_delta"
LB_EB_NOT_ABOVE_DELTA = "range_bound_lb_not_above_delta"
SERIAL_DEPENDENCE_ABOVE_CAP = "serial_dependence_above_cap"
RHO1_CAP_UNSET = "rho1_cap_unset"
RHO1_UNMEASURABLE = "rho1_unmeasurable"
CLIMATOLOGY_FLOOR = "climatology_floor"
PREDICTION_ERROR = "prediction_error"
BOTH_BOUNDS_ABOVE_DELTA = "both_bounds_above_delta"
#: A control's verdict when the full rule would pass it: for a price-only or near-copy
#: control that is a measured venue miscalibration (design data), never a PASS.
WOULD_PASS = "WOULD_PASS"
#: θ⁰'s record shows a trade, a nonzero G or a bound: the scorer is broken, the run void.
THETA0_DEFECT = "DEFECT"

# ---- roles -------------------------------------------------------------------------

CHALLENGER = "challenger"
CONTROL_VENUE_IDENTITY = "venue_identity"
CONTROL_PRICE_ONLY = "price_only"
CONTROL_NEAR_COPY = "near_copy"
CONTROL_FORCED_YES = "forced_yes"
CONTROL_FORCED_NO = "forced_no"
CONTROL_ORACLE = "oracle"
DECLARED_CONTROLS = frozenset(
    {CONTROL_VENUE_IDENTITY, CONTROL_FORCED_YES, CONTROL_FORCED_NO, CONTROL_ORACLE}
)

#: The inputs a construction may declare. ``yes_mid`` is the ONLY venue-quote input a
#: challenger may read, and only through a declared blend weight. Anything not listed
#: here could be a quote read in disguise, so it makes the θ a price-only control.
INPUT_INCUMBENT = "incumbent_p_yes"
INPUT_MID = "yes_mid"
KNOWN_INPUTS = frozenset({INPUT_INCUMBENT, INPUT_MID})

FAMILY_KIND = wp.FAMILY_TAG


# ---- the data ----------------------------------------------------------------------


@dataclass(frozen=True)
class Leg:
    """One leg of an event's decision pass, as the cohort RECORDED it."""

    ticker: str
    p_inc: float
    bid: int | None
    ask: int | None
    observed_at: datetime | None


@dataclass(frozen=True)
class Event:
    """One weather event (``WX:DAILY_HIGH:<date>:<CITY>``) at its decision pass.

    ``results`` holds the FIRST decided ``venue_result`` per leg as of the look (y);
    a leg absent from it is undecided. ``later_disagreements`` are legs whose later
    decided fetch disagrees with the first: reported, never reopening a scored look.
    ``venue_legs`` is every leg the venue listed (captured), for the dropped-legs
    report."""

    key: str
    target_date: date
    city: str
    venue_event: str
    decided_at: datetime | None
    cutoff: datetime
    legs: tuple[Leg, ...]
    venue_legs: frozenset[str] = frozenset()
    results: Mapping[str, bool] = field(default_factory=dict)
    later_disagreements: frozenset[str] = frozenset()


# ---- per-leg rules (§Definitions) ----------------------------------------------------


def quote_problem(bid: Any, ask: Any) -> str | None:
    """Why a recorded quote is not QUOTABLE, or None. Quotable is ``1 <= b < a <= 99``
    in integer cents; ``b = 0`` or ``a = 100`` is the absence of a side."""
    if bid is None or ask is None:
        return QUOTE_MISSING
    if isinstance(bid, bool) or isinstance(ask, bool):
        return QUOTE_OUT_OF_RANGE
    if not isinstance(bid, int) or not isinstance(ask, int):
        return QUOTE_OUT_OF_RANGE
    if bid < 0 or ask > 100 or bid > 100 or ask < 0:
        return QUOTE_OUT_OF_RANGE
    if bid == 0 or ask == 100:
        return QUOTE_ONE_SIDED
    if bid >= ask:
        return QUOTE_LOCKED_OR_CROSSED
    return None


def is_quotable(leg: Leg) -> bool:
    return quote_problem(leg.bid, leg.ask) is None


def tradable_problem(leg: Leg, decided_at: datetime, spec: VenuePnlGateSpec = SPEC) -> str | None:
    """Why a leg is not TRADABLE at ``decided_at``, or None: quotable, and its RECORDED
    quote observed strictly before the decision and at most ``quote_max_age_s`` older.
    A quote at or after the decision is look-ahead, refused here whatever the writer
    allowed."""
    qp = quote_problem(leg.bid, leg.ask)
    if qp is not None:
        return qp
    if leg.observed_at is None:
        return QUOTE_TIME_MISSING
    if leg.observed_at >= decided_at:
        return QUOTE_AT_OR_AFTER_DECISION
    if decided_at - leg.observed_at > timedelta(seconds=spec.quote_max_age_s):
        return QUOTE_TOO_OLD
    return None


def fee_cents(price_cents: int, spec: VenuePnlGateSpec = SPEC) -> int:
    """The whole-cent taker fee on the TRADED price, one contract (§The costs)."""
    return kalshi_fee_cents(price_cents, spec.contracts)


def mid_cents(leg: Leg) -> float:
    """The touch mid of a quotable leg, in cents: ``(a + b)/2``."""
    assert leg.bid is not None and leg.ask is not None
    return (leg.bid + leg.ask) / 2.0


# ---- the position and its P&L (§The paired statistic) ------------------------------


@dataclass(frozen=True)
class Position:
    """One contract: YES at the ask, or NO at ``100 − bid``. ``price_cents`` is the
    TRADED price, which the fee is charged on."""

    ticker: str
    side: str
    price_cents: int
    fee_cents: int
    edge_cents: float


def yes_edge_cents(p: float, leg: Leg, spec: VenuePnlGateSpec = SPEC) -> float:
    assert leg.ask is not None
    return 100.0 * p - leg.ask - fee_cents(leg.ask, spec)


def no_edge_cents(p: float, leg: Leg, spec: VenuePnlGateSpec = SPEC) -> float:
    assert leg.bid is not None
    return leg.bid - 100.0 * p - fee_cents(100 - leg.bid, spec)


def candidates(
    legs: Sequence[Leg],
    probs: Mapping[str, float],
    decided_at: datetime,
    spec: VenuePnlGateSpec = SPEC,
) -> list[Position]:
    """Every SIGNALLED candidate: a tradable leg's YES or NO with net edge >= m (less
    the spec's float tolerance, so 100·p computed in binary cannot drop an edge of
    exactly m). Only a tradable leg is a candidate. Fillability is NOT a filter: it is
    the order's outcome, which the θ cannot know at the decision."""
    out: list[Position] = []
    floor = spec.margin_cents - spec.edge_tol_cents
    for leg in legs:
        if tradable_problem(leg, decided_at, spec) is not None:
            continue
        p = probs[leg.ticker]
        assert leg.bid is not None and leg.ask is not None
        ye = yes_edge_cents(p, leg, spec)
        if ye >= floor:
            out.append(Position(leg.ticker, "yes", leg.ask, fee_cents(leg.ask, spec), ye))
        ne = no_edge_cents(p, leg, spec)
        if ne >= floor:
            price = 100 - leg.bid
            out.append(Position(leg.ticker, "no", price, fee_cents(price, spec), ne))
    return out


def select_position(
    legs: Sequence[Leg],
    probs: Mapping[str, float],
    decided_at: datetime,
    spec: VenuePnlGateSpec = SPEC,
) -> Position | None:
    """THE one-position-per-event function, shared by the scorer and the shadow book.

    Of the event's signalled candidates, the ONE with the largest net edge, ties to the
    lower ticker within the float tolerance (then YES before NO, which cannot both be
    signalled on one leg: YES needs 100·p >= a + f + m, NO needs 100·p <= b − f − m < a).
    None when nothing is
    signalled. An event's legs are a mutually exclusive partition, so two trades on one
    event would pay two spreads and two fees on overlapping exposure."""
    cands = candidates(legs, probs, decided_at, spec)
    if not cands:
        return None
    # A tie is within the spec's float tolerance: 100·p in binary can put two equal edges
    # 1e-14 apart, and the larger would then win over the lower ticker.
    best = max(c.edge_cents for c in cands)
    tied = [c for c in cands if c.edge_cents >= best - spec.edge_tol_cents]
    return min(tied, key=lambda c: (c.ticker, c.side != "yes"))


def pnl_cents(position: Position, y: bool) -> int:
    """The realized P&L of one contract, in integer cents (§The paired statistic):
    YES at a: ``100·y − a − f(a)``; NO at ``100 − b``: ``b − 100·y − f(100 − b)``."""
    yi = 1 if y else 0
    if position.side == "yes":
        return 100 * yi - position.price_cents - position.fee_cents
    if position.side == "no":
        bid = 100 - position.price_cents
        return bid - 100 * yi - position.fee_cents
    raise ValueError(f"unknown side {position.side!r}")


# ---- fillability (build item 5 is NOT built) --------------------------------------


class Fillability(Protocol):
    """The fill check. ``event_problem`` is θ-INDEPENDENT (a recorder that cannot be
    rebuilt at the instant excludes the event for every θ); ``leg_fillable`` is the
    order's outcome for the one selected position at the decision plus latency."""

    def event_problem(self, event: Event, at: datetime) -> str | None: ...

    def leg_fillable(self, event: Event, position: Position, at: datetime) -> bool: ...


class RecorderNotBuilt:
    """The only fill check this PR ships: the book-recorder rebuild (build item 5) does
    not exist, so every event is ``recorder_unavailable``. Every look is then VOID, and
    nothing can PASS until item 5 lands."""

    def event_problem(self, event: Event, at: datetime) -> str | None:
        return EV_RECORDER_UNAVAILABLE

    def leg_fillable(self, event: Event, position: Position, at: datetime) -> bool:
        return False


# ---- θ and its declared construction (§θ⁰) -----------------------------------------


@dataclass(frozen=True)
class Construction:
    """What a θ DECLARES at registration: its inputs, and its weight on the market if it
    blends one (exact rationals as strings). ``params`` are the numbers its predictor
    runs, so a declaration that disagrees with them is detected."""

    kind: str
    inputs: tuple[str, ...]
    market_weight: str | None = None
    sharpness: str | None = None
    params: tuple[tuple[str, float], ...] = ()


Predictor = Callable[[Event, Leg], float]


@dataclass(frozen=True)
class Theta:
    name: str
    construction: Construction
    predict: Predictor = field(compare=False, repr=False)
    #: For θ⁰, θ⁺ and the oracle: the control it is, declared. Never set on a challenger.
    declared_control: str | None = None
    #: The family's (w, s), when it is a family point.
    grid: tuple[Fraction, Fraction] | None = None


def _fraction(text: str | None) -> Fraction | None:
    if text is None:
        return None
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None


def classify(theta: Theta, spec: VenuePnlGateSpec = SPEC) -> tuple[str, str]:
    """``(role, reason)`` from the DECLARED construction, fail-closed (§θ⁰):

    - a declared control is that control;
    - an input outside :data:`KNOWN_INPUTS` could be a quote read, so: price-only;
    - no incumbent input, or a market weight of 1 (zero weight on the incumbent):
      price-only;
    - a market input whose weight is undeclared, unparseable, outside [0, 1], or that
      disagrees with the predictor's own parameters: price-only (it reads the venue's
      quotes other than through a declared blend weight);
    - a market weight >= ``near_copy_market_weight`` (0.9): near-copy;
    - otherwise a challenger."""
    if theta.declared_control is not None:
        if theta.declared_control not in DECLARED_CONTROLS:
            return CONTROL_PRICE_ONLY, f"unknown declared control {theta.declared_control!r}"
        return theta.declared_control, "declared control"
    c = theta.construction
    unknown = sorted(set(c.inputs) - KNOWN_INPUTS)
    if unknown:
        return CONTROL_PRICE_ONLY, f"undeclared inputs {unknown}: a quote read is not ruled out"
    if INPUT_INCUMBENT not in c.inputs:
        return CONTROL_PRICE_ONLY, "no incumbent input: a function of the venue's quotes alone"
    w = _fraction(c.market_weight)
    if INPUT_MID not in c.inputs:
        if c.market_weight is not None:
            return CONTROL_PRICE_ONLY, "declares a market weight but no market input"
        return CHALLENGER, "no venue-quote input"
    if w is None:
        return CONTROL_PRICE_ONLY, "reads the mid with no determinable market weight"
    if not 0 <= w <= 1:
        return CONTROL_PRICE_ONLY, f"market weight {w} outside [0, 1]"
    if c.kind == FAMILY_KIND:
        s = _fraction(c.sharpness)
        params = dict(c.params)
        if s is None or set(params) != {"a", "b"}:
            return CONTROL_PRICE_ONLY, "family point without its sharpness or (a, b)"
        if wp.theta_from_grid(w, s) != (params["a"], params["b"]):
            return CONTROL_PRICE_ONLY, "declared (w, s) disagrees with the predictor's (a, b)"
    if w == 1:
        return CONTROL_PRICE_ONLY, "market weight 1: zero weight on the incumbent"
    near = _fraction(spec.near_copy_market_weight)
    assert near is not None
    if w >= near:
        return CONTROL_NEAR_COPY, f"market weight {w} >= {near}"
    return CHALLENGER, f"market weight {w} < {near}"


def _raw_blend(a: float, b: float) -> Predictor:
    """The family's RAW per-leg prediction ``σ(a·logit_ε(p) + b·logit_ε(mid) + c)``, with
    no R1e rescale (Open question 8): the per-cell term of ``predict_event`` before its
    normalisation, from the same ``_sigmoid``/``_logit``/ε."""

    def predict(event: Event, leg: Leg) -> float:
        mid = _yes_mid(leg.bid, leg.ask)
        assert mid is not None
        return wp._sigmoid(
            a * wp._logit(leg.p_inc, wp.EPS) + b * wp._logit(mid, wp.EPS) + wp.C_FIXED
        )

    return predict


def family_theta(w: Fraction, s: Fraction, *, name: str | None = None) -> Theta:
    """A ``weather_logit_blend`` v1 point at grid (w, s), scored raw. A family grid point
    is named as bar v3 names it (from its v3 predictor digest)."""
    a, b = wp.theta_from_grid(w, s)
    canon = wp.canonical_predictor(a, b)
    if name is None:
        name = wp.challenger_name(wp.predictor_digest(canon))
    return Theta(
        name=name,
        construction=Construction(
            kind=FAMILY_KIND,
            inputs=(INPUT_INCUMBENT, INPUT_MID),
            market_weight=str(w),
            sharpness=str(s),
            params=(("a", a), ("b", b)),
        ),
        predict=_raw_blend(a, b),
        grid=(w, s),
    )


def family_thetas() -> list[Theta]:
    """The v3 family's 12 points (``FAMILY_GRID_V1``), scored raw under bar v4."""
    return [family_theta(w, s) for w, s in wp.FAMILY_GRID_V1]


#: The pure-market family point: (w, s) = (1, 1), (a, b) = (0, 1).
PURE_MARKET_GRID = (Fraction(1), Fraction(1))


def near_copy_controls(spec: VenuePnlGateSpec = SPEC) -> list[Theta]:
    """The two near-copy blends the amendment registers as controls (market weight 0.9
    and 0.95, s = 1; not points of ``FAMILY_GRID_V1``)."""
    out = []
    for text in spec.near_copy_controls:
        w = Fraction(text)
        name = f"venue_near_copy_w{w.numerator}_{w.denominator}"
        out.append(family_theta(w, Fraction(1), name=name))
    return out


def venue_identity() -> Theta:
    """θ⁰: predicts the touch mid of each quotable leg, ``100·p = (a + b)/2``."""

    def predict(event: Event, leg: Leg) -> float:
        return mid_cents(leg) / 100.0

    return Theta(
        name="venue_identity_theta0",
        construction=Construction(kind="venue_mid", inputs=(INPUT_MID,), market_weight="1"),
        predict=predict,
        declared_control=CONTROL_VENUE_IDENTITY,
    )


def forced_yes(spec: VenuePnlGateSpec = SPEC) -> Theta:
    """θ⁺_YES: ``100·p = a + f(a) + 1`` where that is <= 99, else the mid."""

    def predict(event: Event, leg: Leg) -> float:
        assert leg.ask is not None
        target = leg.ask + fee_cents(leg.ask, spec) + 1
        return target / 100.0 if target <= 99 else mid_cents(leg) / 100.0

    return Theta(
        name="forced_yes",
        construction=Construction(kind="forced_yes", inputs=(INPUT_MID,)),
        predict=predict,
        declared_control=CONTROL_FORCED_YES,
    )


def forced_no(spec: VenuePnlGateSpec = SPEC) -> Theta:
    """θ⁺_NO: ``100·p = b − f(100 − b) − 1`` where that is >= 1, else the mid."""

    def predict(event: Event, leg: Leg) -> float:
        assert leg.bid is not None
        target = leg.bid - fee_cents(100 - leg.bid, spec) - 1
        return target / 100.0 if target >= 1 else mid_cents(leg) / 100.0

    return Theta(
        name="forced_no",
        construction=Construction(kind="forced_no", inputs=(INPUT_MID,)),
        predict=predict,
        declared_control=CONTROL_FORCED_NO,
    )


def oracle() -> Theta:
    """The must-pass control: knows each leg's venue verdict (P(YES) = 1 or 0). Only for a
    synthetic round: on real rows it reads the outcome, which nothing else may."""

    def predict(event: Event, leg: Leg) -> float:
        y = event.results.get(leg.ticker)
        if y is None:
            return mid_cents(leg) / 100.0
        return 1.0 if y else 0.0

    return Theta(
        name="oracle",
        construction=Construction(kind="oracle", inputs=("venue_result",)),
        predict=predict,
        declared_control=CONTROL_ORACLE,
    )


def weekly_thetas(spec: VenuePnlGateSpec = SPEC) -> list[Theta]:
    """What every weekly bar-v4 run scores: θ⁰ (control 6), the v3 family's 12 points
    raw, and the two near-copy controls."""
    return [venue_identity(), *family_thetas(), *near_copy_controls(spec)]


# ---- the population ------------------------------------------------------------------


@dataclass
class Population:
    """The scored events and every exclusion, as X of N candidate events."""

    n_candidates: int
    scored: list[Event]
    #: Events excluded ONLY for recorder unavailability, i.e. otherwise eligible.
    recorder_unavailable: list[Event]
    excluded: Counter[str]
    build_excluded: Counter[str] = field(default_factory=Counter)

    @property
    def n_otherwise_eligible(self) -> int:
        return len(self.scored) + len(self.recorder_unavailable)


def event_problem(
    ev: Event,
    *,
    registered_at: datetime | None,
    city_set: frozenset[str] | None,
    fill: Fillability,
    spec: VenuePnlGateSpec = SPEC,
) -> str | None:
    """Why an event is excluded for EVERY θ, or None (§Decision time and quotes: event
    eligibility is the same for every θ, and no exclusion depends on which legs a θ
    chose to trade). Checked in :data:`EVENT_EXCLUSION_ORDER`."""
    if ev.decided_at is None:
        return EV_NO_DECISION_PASS
    if ev.decided_at >= ev.cutoff:
        return EV_LOOK_AHEAD
    if registered_at is not None and ev.decided_at < registered_at:
        return EV_PRE_REGISTRATION
    if city_set is not None and ev.city not in city_set:
        return EV_CITY_NOT_REGISTERED
    known = set(ev.venue_legs) | {leg.ticker for leg in ev.legs}
    if sum(1 for t in known if ev.results.get(t) is True) > 1:
        return EV_MORE_THAN_ONE_YES
    if any(is_quotable(leg) and leg.ticker not in ev.results for leg in ev.legs):
        return EV_QUOTABLE_LEG_UNDECIDED
    at = ev.decided_at + timedelta(seconds=spec.order_latency_s)
    return fill.event_problem(ev, at)


def population(
    events: Iterable[Event],
    *,
    registered_at: datetime | None,
    city_set: frozenset[str] | None,
    fill: Fillability,
    spec: VenuePnlGateSpec = SPEC,
) -> Population:
    evs = sorted(events, key=lambda e: e.key)
    scored: list[Event] = []
    recorder: list[Event] = []
    excluded: Counter[str] = Counter()
    for ev in evs:
        why = event_problem(
            ev, registered_at=registered_at, city_set=city_set, fill=fill, spec=spec
        )
        if why is None:
            scored.append(ev)
            continue
        excluded[why] += 1
        if why == EV_RECORDER_UNAVAILABLE:
            recorder.append(ev)
    return Population(len(evs), scored, recorder, excluded)


@dataclass(frozen=True)
class LegCounts:
    """The leg report over a set of events, each as X of N venue legs."""

    venue_legs: int
    pass_legs: int
    quotable: int
    not_quotable: Mapping[str, int]
    not_tradable: Mapping[str, int]
    dropped_venue_legs: int
    later_disagreements: int


def leg_counts(events: Sequence[Event], spec: VenuePnlGateSpec = SPEC) -> LegCounts:
    venue = pass_n = quotable = dropped = disagree = 0
    nq: Counter[str] = Counter()
    nt: Counter[str] = Counter()
    for ev in events:
        known = set(ev.venue_legs) | {leg.ticker for leg in ev.legs}
        venue += len(known)
        pass_n += len(ev.legs)
        q = {leg.ticker for leg in ev.legs if is_quotable(leg)}
        quotable += len(q)
        dropped += len(known - q)
        disagree += len(ev.later_disagreements)
        for leg in ev.legs:
            qp = quote_problem(leg.bid, leg.ask)
            if qp is not None:
                nq[qp] += 1
            elif ev.decided_at is not None:
                tp = tradable_problem(leg, ev.decided_at, spec)
                if tp is not None:
                    nt[tp] += 1
    return LegCounts(venue, pass_n, quotable, dict(nq), dict(nt), dropped, disagree)


# ---- scoring one θ -----------------------------------------------------------------


class PredictionError(ValueError):
    """A θ produced something that is not a probability on a quotable leg."""


def predictions(theta: Theta, ev: Event) -> dict[str, float]:
    """θ's raw P(YES) on every QUOTABLE leg of the event; every one must be in [0, 1]."""
    out: dict[str, float] = {}
    for leg in ev.legs:
        if not is_quotable(leg):
            continue
        p = theta.predict(ev, leg)
        if isinstance(p, bool) or not isinstance(p, int | float) or not math.isfinite(p):
            raise PredictionError(f"{theta.name}: {leg.ticker} -> {p!r}")
        if not 0.0 <= p <= 1.0:
            raise PredictionError(f"{theta.name}: {leg.ticker} -> {p!r} outside [0, 1]")
        out[leg.ticker] = float(p)
    return out


@dataclass(frozen=True)
class EventScore:
    key: str
    target_date: date
    city: str
    position: Position | None
    filled: bool
    g_cents: int


@dataclass(frozen=True)
class Selection:
    """One θ's outcome-free selection on one event: its position (or None) and the sum of
    |100·p − mid| over the event's quotable legs, for the copy diagnostic."""

    key: str
    position: Position | None
    abs_dev_sum: float
    n_quotable: int


def select_for_event(theta: Theta, ev: Event, spec: VenuePnlGateSpec = SPEC) -> Selection:
    assert ev.decided_at is not None
    probs = predictions(theta, ev)
    legs = {leg.ticker: leg for leg in ev.legs}
    dev = sum(abs(100.0 * p - mid_cents(legs[t])) for t, p in probs.items())
    pos = select_position(ev.legs, probs, ev.decided_at, spec)
    return Selection(ev.key, pos, dev, len(probs))


def score_event(
    theta: Theta, ev: Event, fill: Fillability, spec: VenuePnlGateSpec = SPEC
) -> EventScore:
    """G for one θ on one SCORED event. y is the traded leg's own first decided result;
    an unfillable selection books 0."""
    sel = select_for_event(theta, ev, spec)
    pos = sel.position
    if pos is None:
        return EventScore(ev.key, ev.target_date, ev.city, None, False, 0)
    assert ev.decided_at is not None
    at = ev.decided_at + timedelta(seconds=spec.order_latency_s)
    if not fill.leg_fillable(ev, pos, at):
        return EventScore(ev.key, ev.target_date, ev.city, pos, False, 0)
    y = ev.results[pos.ticker]
    return EventScore(ev.key, ev.target_date, ev.city, pos, True, pnl_cents(pos, y))


def event_brier_cells(theta: Theta, ev: Event) -> list[tuple[float, bool]]:
    """θ's (p, y) cells on the event's quotable legs, for the climatology floor."""
    probs = predictions(theta, ev)
    return [(p, ev.results[t]) for t, p in sorted(probs.items())]


def climatology(
    cells_by_event: Sequence[Sequence[tuple[float, bool]]],
) -> tuple[float, float] | None:
    """``(θ's event Brier, the in-sample constant's)``: the mean over events of the mean
    cell Brier, and the same for the constant ``c`` = mean over events of the event's YES
    fraction (bar v3's G5 estimator, which equals ``mean(1/n_e)`` when each event has
    one YES). Events with no quotable leg have no cell and are left out. None when no
    event has a cell."""
    evs = [list(c) for c in cells_by_event if c]
    if not evs:
        return None

    def brier(cells: list[tuple[float, bool]], q: float | None = None) -> float:
        total = sum(((p if q is None else q) - (1.0 if y else 0.0)) ** 2 for p, y in cells)
        return total / len(cells)

    c = sum(sum(1 for _, y in e if y) / len(e) for e in evs) / len(evs)
    return sum(brier(e) for e in evs) / len(evs), sum(brier(e, c) for e in evs) / len(evs)


# ---- the run -------------------------------------------------------------------------


@dataclass
class ThetaRecord:
    """One θ's record in a run: its role, its outcome-free selection diagnostics on the
    otherwise-eligible events, its P&L statistics on the scored events, and its look.
    ``venue_edge`` is always None here: only a confirmed look-1 writes it."""

    name: str
    role: str
    role_reason: str
    construction: Construction
    status: str = INCONCLUSIVE
    code: str = ""
    detail: str = ""
    control_verdict: str | None = None
    # outcome-free (otherwise-eligible events)
    n_selected_eligible: int = 0
    mean_abs_dev_cents: float | None = None
    share_matching_near_copy: float | None = None
    # P&L (scored events)
    n_events: int = 0
    n_dates: int = 0
    n_selected: int = 0
    n_traded: int = 0
    n_unfilled: int = 0
    n_yes: int = 0
    n_no: int = 0
    sum_g_cents: int = 0
    mean_cents: float | None = None
    se_cents: float | None = None
    crit: float | None = None
    lb_t: float | None = None
    eb: RangeBound | None = None
    lag1: float | None = None
    clust: Clustering | None = None
    brier: float | None = None
    clim_brier: float | None = None
    venue_edge: str | None = None
    edge_claim: str = EDGE_CLAIM_V4
    error: str | None = None

    @property
    def lb_eb(self) -> float | None:
        return None if self.eb is None else self.eb.lb


@dataclass
class RunReport:
    spec_version: str
    spec_digest: str
    registrable: bool
    blockers: list[str]
    look_at: str
    k_cum: int
    pop: Population
    legs_scored: LegCounts
    legs_eligible: LegCounts
    n_dates: int
    city_counts: dict[str, int]
    look_status: str
    look_code: str
    look_detail: str
    run_void: str | None
    records: list[ThetaRecord]
    range_term: float | None
    bounds: ClusterBounds | None = None


def k_cum(spec: VenuePnlGateSpec = SPEC, extra_challengers: int = 0) -> int:
    """K_cum: the default start (the v3 family's 11 non-control points, Open question 6)
    plus every further bar-v4 challenger ever registered. Never reset; controls never
    counted."""
    if extra_challengers < 0:
        raise ValueError("a challenger count cannot be negative")
    return spec.k_cum_start + extra_challengers


def _look_preconditions(
    pop: Population,
    *,
    n_dates: int,
    city_counts: Mapping[str, int],
    city_set: frozenset[str] | None,
    k: int,
    r2_verdict: str | None,
    spec: VenuePnlGateSpec,
) -> tuple[str, str, str]:
    """The θ-INDEPENDENT half of the look: ``(status, code, detail)`` with status VOID,
    INCONCLUSIVE, or PASS meaning "the sample floors are met and the look may fire"."""
    if (
        pop.n_candidates
        and all(e == EV_NO_DECISION_PASS for e in pop.excluded.elements())
        and not pop.scored
        and not pop.recorder_unavailable
    ):
        return VOID, LOOK_VOID_NO_PASSES, "the run has no decision pass at all"
    elig = pop.n_otherwise_eligible
    n_rec = len(pop.recorder_unavailable)
    if elig and n_rec / elig > spec.recorder_void_frac:
        return (
            VOID,
            LOOK_VOID_RECORDER,
            (
                f"recorder_unavailable {n_rec} of {elig} otherwise-eligible events "
                f"> {spec.recorder_void_frac:.0%}: void, not failed"
            ),
        )
    n = len(pop.scored)
    cities = sorted(city_set) if city_set is not None else sorted(city_counts)
    thin = [c for c in cities if city_counts.get(c, 0) < spec.min_events_per_city]
    floors = (
        f"{n} events (floor {spec.min_events}), {n_dates} target dates (floor "
        f"{spec.min_dates}), {len(cities) - len(thin)} of {len(cities)} cities with >= "
        f"{spec.min_events_per_city}"
    )
    if city_set is None or n < spec.min_events or n_dates < spec.min_dates or thin:
        why = "" if city_set is not None else "; city_set unset (frozen at registration)"
        return INCONCLUSIVE, FLOORS_UNMET, floors + why
    code, r2 = r2_permits(r2_verdict)
    if code is not None:
        return INCONCLUSIVE, code, f"{floors}; {r2}"
    return PASS, "", floors


def _range_fires(n_dates: int, k: int, spec: VenuePnlGateSpec) -> tuple[bool, str, str]:
    rt = range_term_cents(n_dates, k, spec)
    if spec.design_delta_cents is None:
        return (
            False,
            DESIGN_DELTA_UNSET,
            (
                f"range term {rt if rt is None else round(rt, 2)}¢ at n={n_dates}, K_cum={k}; "
                "design Δ unset: the look cannot fire"
            ),
        )
    if rt is None or rt > spec.design_delta_cents:
        return (
            False,
            RANGE_TERM_ABOVE_DESIGN_DELTA,
            (
                f"range term {rt if rt is None else round(rt, 2)}¢ > design Δ "
                f"{spec.design_delta_cents}¢ at n={n_dates}, K_cum={k}"
            ),
        )
    return True, "", f"range term {rt:.2f}¢ <= design Δ {spec.design_delta_cents}¢"


def _judge(
    rec: ThetaRecord,
    *,
    pre: tuple[str, str, str],
    fires: tuple[bool, str, str],
    n_events: int,
    spec: VenuePnlGateSpec,
) -> tuple[str, str, str]:
    """One θ's look (the challenger path; controls reuse it for their control verdict)."""
    status, code, detail = pre
    if status != PASS:
        return status, code, detail
    if rec.n_traded < spec.min_traded_events:
        cut = n_events >= spec.rare_trader_cutoff_events
        if not cut:
            return (
                INCONCLUSIVE,
                AWAITING_TRADES,
                (
                    f"{rec.n_traded} traded events < {spec.min_traded_events}; waits to "
                    f"{spec.rare_trader_cutoff_events} eligible events ({n_events} now)"
                ),
            )
        if rec.n_traded == 0:
            return (
                FAIL,
                NEVER_TRADED,
                (f"0 traded events at {n_events} eligible events: G ≡ 0, NO-GO; counts in K_cum"),
            )
        return (
            FAIL,
            INSUFFICIENT_TRADES,
            (
                f"NO-GO: {rec.n_traded} traded events < {spec.min_traded_events} at "
                f"{n_events} >= {spec.rare_trader_cutoff_events} eligible events; counts in K_cum"
            ),
        )
    ok, fcode, fdetail = fires
    if not ok:
        return INCONCLUSIVE, fcode, fdetail
    if rec.lb_t is None:
        return FAIL, ZERO_SE, "se <= ZERO_SE_TOL: no bootstrap-t pass, so the conjunction fails"
    d = spec.delta_cents
    if not rec.lb_t > d:
        return FAIL, LB_T_NOT_ABOVE_DELTA, f"bootstrap-t LB {rec.lb_t:.3f}¢ <= δ {d}¢"
    if rec.lb_eb is None or not rec.lb_eb > d:
        return FAIL, LB_EB_NOT_ABOVE_DELTA, f"range-bound LB {rec.lb_eb}¢ <= δ {d}¢"
    if spec.rho1_cap is None:
        return FAIL, RHO1_CAP_UNSET, "ρ₁* unset: serial dependence cannot be shown under the cap"
    if rec.lag1 is None:
        return FAIL, RHO1_UNMEASURABLE, "lag-1 date autocorrelation unmeasurable"
    if rec.lag1 > spec.rho1_cap:
        return (
            FAIL,
            SERIAL_DEPENDENCE_ABOVE_CAP,
            (f"serial dependence above cap: lag-1 {rec.lag1:.3f} > ρ₁* {spec.rho1_cap}"),
        )
    if rec.brier is None or rec.clim_brier is None or not rec.brier < rec.clim_brier:
        return FAIL, CLIMATOLOGY_FLOOR, f"Brier {rec.brier} vs climatology {rec.clim_brier}"
    return (
        PASS,
        BOTH_BOUNDS_ABOVE_DELTA,
        (f"bootstrap-t LB {rec.lb_t:.3f}¢ and range-bound LB {rec.lb_eb:.3f}¢ > δ {d}¢; {fdetail}"),
    )


def _positions_equal(a: Position | None, b: Position | None) -> bool:
    return a is not None and b is not None and (a.ticker, a.side) == (b.ticker, b.side)


def score_run(
    events: Iterable[Event],
    thetas: Sequence[Theta],
    *,
    fill: Fillability,
    look_at: str,
    matrix_tag: str,
    registered_at: datetime | None,
    r2_verdict: str | None,
    extra_challengers: int = 0,
    spec: VenuePnlGateSpec = SPEC,
    idx_fn: Callable[[int, int, int], np.ndarray] = seeded_date_indices,
) -> RunReport:
    """One bar-v4 run over a decision time's events: the population, every θ's record,
    and the look. Every θ is scored every run, as a report.

    ``extra_challengers`` is the cumulative count of bar-v4 challengers beyond the default
    start (K_cum = 11 + it). ``idx_fn(seed, n_dates, n_boot)`` makes the date resample;
    production uses the seeded stream."""
    city_set = None if spec.city_set is None else frozenset(spec.city_set)
    pop = population(events, registered_at=registered_at, city_set=city_set, fill=fill, spec=spec)
    k = k_cum(spec, extra_challengers)
    eligible = sorted([*pop.scored, *pop.recorder_unavailable], key=lambda e: e.key)
    dates = sorted({e.target_date for e in pop.scored})
    city_counts = dict(Counter(e.city for e in pop.scored))
    n_dates = len(dates)

    if not any(t.declared_control == CONTROL_VENUE_IDENTITY for t in thetas):
        raise ValueError("every bar-v4 run scores θ⁰ (control 6): it is missing")

    records: list[ThetaRecord] = []
    selections: dict[str, list[Selection]] = {}
    scores: dict[str, list[EventScore]] = {}
    cells: dict[str, list[list[tuple[float, bool]]]] = {}
    for theta in thetas:
        role, why = classify(theta, spec)
        rec = ThetaRecord(theta.name, role, why, theta.construction)
        records.append(rec)
        try:
            sels = [select_for_event(theta, ev, spec) for ev in eligible]
            scs = [score_event(theta, ev, fill, spec) for ev in pop.scored]
            cls = [event_brier_cells(theta, ev) for ev in pop.scored]
        except PredictionError as exc:
            rec.error = str(exc)
            rec.status, rec.code, rec.detail = FAIL, PREDICTION_ERROR, str(exc)
            continue
        selections[theta.name], scores[theta.name], cells[theta.name] = sels, scs, cls

    # Outcome-free diagnostics on the otherwise-eligible events.
    by_name = {t.name: t for t in thetas}
    near = [r.name for r in records if r.role == CONTROL_NEAR_COPY and r.name in selections]
    for rec in records:
        if rec.name not in selections:
            continue
        sels = selections[rec.name]
        rec.n_selected_eligible = sum(1 for s in sels if s.position is not None)
        nq = sum(s.n_quotable for s in sels)
        rec.mean_abs_dev_cents = sum(s.abs_dev_sum for s in sels) / nq if nq else None
        traded = [i for i, s in enumerate(sels) if s.position is not None]
        # Against the near-copy controls OTHER than itself: a control matches itself.
        others = [n for n in near if n != rec.name]
        if traded and others:
            same = sum(
                1
                for i in traded
                if any(
                    _positions_equal(sels[i].position, selections[n][i].position) for n in others
                )
            )
            rec.share_matching_near_copy = same / len(traded)

    # Control 6, part 1: under raw scoring the pure-market point IS θ⁰, so it never selects.
    run_void: str | None = None
    for rec in records:
        if by_name[rec.name].grid == PURE_MARKET_GRID and (
            rec.error is not None or rec.n_selected_eligible > 0
        ):
            run_void = RUN_VOID_PURE_MARKET_TRADES

    # Behavioural reclassification, once the threshold is pinned.
    thr = spec.copy_diagnostic_threshold
    if thr is not None:
        for rec in records:
            if rec.role != CHALLENGER:
                continue
            dev = rec.mean_abs_dev_cents
            dev_hit = dev is not None and dev <= thr.max_mean_abs_dev_cents
            share_hit = (
                rec.share_matching_near_copy is not None
                and rec.share_matching_near_copy >= thr.min_share_matching_near_copy
            )
            if dev_hit or share_hit:
                rec.role = CONTROL_NEAR_COPY
                rec.role_reason = "reclassified by the behavioural copy diagnostic"

    # P&L statistics on the scored events.
    date_ix = {d: i for i, d in enumerate(dates)}
    sizes = np.zeros(n_dates, dtype=np.float64)
    for ev in pop.scored:
        sizes[date_ix[ev.target_date]] += 1.0
    n_cities = len(city_set) if city_set is not None else max(len(city_counts), 1)
    sums: dict[str, np.ndarray] = {}
    for rec in records:
        if rec.name not in scores:
            continue
        scs = scores[rec.name]
        rec.n_events, rec.n_dates = len(scs), n_dates
        rec.n_selected = sum(1 for s in scs if s.position is not None)
        rec.n_traded = sum(1 for s in scs if s.filled)
        rec.n_unfilled = rec.n_selected - rec.n_traded
        rec.n_yes = sum(1 for s in scs if s.filled and s.position and s.position.side == "yes")
        rec.n_no = rec.n_traded - rec.n_yes
        rec.sum_g_cents = sum(s.g_cents for s in scs)
        clim = climatology(cells[rec.name])
        if clim is not None:
            rec.brier, rec.clim_brier = clim
        if not scs or n_dates < 2:
            continue
        s = np.zeros(n_dates, dtype=np.float64)
        for sc in scs:
            s[date_ix[sc.target_date]] += sc.g_cents
        sums[rec.name] = s
        x = s / n_cities
        rec.eb = eb_lower_bound(x, k, spec)
        rec.lag1 = lag1_autocorr(x)
        rec.clust = clustering(np.asarray([sc.g_cents for sc in scs], dtype=np.float64), s, sizes)

    bounds: ClusterBounds | None = None
    if sums:
        joint = [r.name for r in records if r.role == CHALLENGER and r.name in sums]
        seed = cluster_seed(matrix_tag, look_at, [d.isoformat() for d in dates], spec)
        idx = idx_fn(seed, n_dates, spec.n_boot)
        bounds = cluster_bootstrap_bounds(sums, sizes, idx, joint=joint, alpha=spec.alpha, k_cum=k)
        for rec in records:
            if rec.name in sums:
                rec.mean_cents = bounds.means[rec.name]
                rec.se_cents = bounds.ses[rec.name]
                rec.lb_t = bounds.lbs[rec.name]
                rec.crit = bounds.crit.get(rec.name)
    elif pop.scored:
        for rec in records:
            if rec.name in scores:
                rec.mean_cents = rec.sum_g_cents / len(pop.scored)

    # Control 6, part 2: θ⁰ selected nothing, booked G ≡ 0, has no bootstrap-t bound (se 0)
    # and no range bound above δ. Its control verdict is FAIL; anything else is a defect.
    for rec in records:
        if by_name[rec.name].declared_control != CONTROL_VENUE_IDENTITY:
            continue
        clean = (
            rec.error is None
            and rec.n_selected_eligible == 0
            and rec.n_selected == 0
            and rec.sum_g_cents == 0
            and rec.lb_t is None
            and (rec.lb_eb is None or not rec.lb_eb > spec.delta_cents)
        )
        rec.control_verdict = FAIL if clean else THETA0_DEFECT
        if not clean:
            run_void = RUN_VOID_VENUE_IDENTITY

    pre = _look_preconditions(
        pop, n_dates=n_dates, city_counts=city_counts, city_set=city_set, k=k,
        r2_verdict=r2_verdict, spec=spec,
    )  # fmt: skip
    if run_void is not None:
        pre = (VOID, run_void, "a control that cannot trade traded: pipeline defect")
    fires = _range_fires(n_dates, k, spec)
    look_status, look_code, look_detail = pre
    if look_status == PASS:
        look_status, look_code, look_detail = (
            (PASS, "", fires[2]) if fires[0] else (INCONCLUSIVE, fires[1], fires[2])
        )

    for rec in records:
        if rec.error is not None and rec.role == CHALLENGER:
            continue
        status, code, detail = _judge(
            rec, pre=pre, fires=fires, n_events=len(pop.scored), spec=spec
        )
        if rec.role == CHALLENGER:
            rec.status, rec.code, rec.detail = status, code, detail
            continue
        # The control path: always recorded, never selected, out of the max and K_cum.
        rec.status = CONTROL
        if rec.error is None:
            rec.code, rec.detail = code, detail
        if by_name[rec.name].declared_control != CONTROL_VENUE_IDENTITY:
            rec.control_verdict = WOULD_PASS if status == PASS and rec.error is None else FAIL

    blockers = registration_blockers(spec)
    return RunReport(
        spec_version=spec.version,
        spec_digest=spec.digest(),
        registrable=not blockers,
        blockers=blockers,
        look_at=look_at,
        k_cum=k,
        pop=pop,
        legs_scored=leg_counts(pop.scored, spec),
        legs_eligible=leg_counts(eligible, spec),
        n_dates=n_dates,
        city_counts=city_counts,
        look_status=look_status,
        look_code=look_code,
        look_detail=look_detail,
        run_void=run_void,
        records=records,
        range_term=range_term_cents(n_dates, k, spec),
        bounds=bounds,
    )


def theta0_control_holds(report: RunReport) -> bool:
    """Control 6: θ⁰ is present, selected nothing, and its control verdict is FAIL."""
    recs = [r for r in report.records if r.role == CONTROL_VENUE_IDENTITY]
    return (
        len(recs) == 1
        and recs[0].error is None
        and recs[0].n_selected_eligible == 0
        and recs[0].n_selected == 0
        and recs[0].sum_g_cents == 0
        and recs[0].control_verdict == FAIL
    )


# ---- building events from recorded rows --------------------------------------------

#: The decided rule (§The paired statistic, the settlement).
DECIDED_RESULTS = frozenset({"yes", "no"})
DECIDED_STATUSES = frozenset({"finalized", "determined"})


def first_decided_results(
    rows: Iterable[Mapping[str, Any]], *, as_of: datetime | None
) -> tuple[dict[str, bool], frozenset[str]]:
    """``(ticker -> y, tickers whose later decided fetch disagrees)``: y is the FIRST
    decided ``venue_result`` by ``fetched_at`` among captures at or before ``as_of``."""
    decided: dict[str, list[tuple[datetime, bool]]] = {}
    for r in rows:
        res = str(r.get("venue_result") or "").lower()
        status = str(r.get("venue_status") or "").lower()
        at = r.get("fetched_at")
        if res not in DECIDED_RESULTS or status not in DECIDED_STATUSES or at is None:
            continue
        if as_of is not None and at > as_of:
            continue
        decided.setdefault(str(r["ticker"]), []).append((at, res == "yes"))
    first: dict[str, bool] = {}
    disagree: set[str] = set()
    for t, hits in decided.items():
        hits.sort(key=lambda h: h[0])
        first[t] = hits[0][1]
        if any(y != hits[0][1] for _, y in hits[1:]):
            disagree.add(t)
    return first, frozenset(disagree)


def _int_or_none(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def build_events(
    cohort: Iterable[Mapping[str, Any]],
    *,
    venue_legs: Mapping[str, Iterable[str]],
    determinations: Iterable[Mapping[str, Any]],
    as_of: datetime | None,
) -> tuple[list[Event], Counter[str]]:
    """Events at their decision pass from recorded cohort rows (``alpha_event_ledger``,
    ``weather_baseline``), the venue's listed legs per venue event, and the
    ``venue_determination`` captures. Returns the events and the rows' build-time
    exclusions.

    The decision pass is bar v3's default: the latest pass predicted before 10:00 local
    on the target day (``forecast_cutoff_utc``). An event with rows but no pass before
    its cutoff is kept with ``decided_at=None`` (excluded later, for every θ, as
    ``no_decision_pass``). Raises :class:`ProbabilityConventionError` if a row is not
    P(YES)."""
    excluded: Counter[str] = Counter()
    by_event: dict[str, list[Mapping[str, Any]]] = {}
    for r in cohort:
        if r.get("side") != "yes":
            raise ProbabilityConventionError(
                f"{r.get('contract_id')!r} carries side={r.get('side')!r}; bar v4 reads P(YES)"
            )
        by_event.setdefault(str(r.get("event_ticker") or ""), []).append(r)
    results, disagree = first_decided_results(determinations, as_of=as_of)
    events: list[Event] = []
    for key in sorted(by_event):
        rows = by_event[key]
        parsed = _parse_event_key(key)
        if parsed is None:
            excluded[EV_UNPARSEABLE] += 1
            continue
        target, city = parsed
        cutoff = forecast_cutoff_utc(target, city)
        if cutoff is None:
            excluded[EV_NO_TIMEZONE] += 1
            continue
        pre = [r for r in rows if r["predicted_at"] < cutoff]
        venue_events = {_kalshi_event(str(r["contract_id"])) for r in rows}
        if len(venue_events) != 1:
            excluded[EV_SPANS_VENUE_EVENTS] += 1
            continue
        venue_event = next(iter(venue_events))
        listed = frozenset(str(t) for t in venue_legs.get(venue_event, ()))
        if not pre:
            events.append(
                Event(key, target, city, venue_event, None, cutoff, (), listed, {}, frozenset())
            )
            continue
        decided_at = max(r["predicted_at"] for r in pre)
        at_pass = [r for r in pre if r["predicted_at"] == decided_at]
        tickers = [str(r["contract_id"]) for r in at_pass]
        if len(set(tickers)) != len(tickers):
            excluded[EV_DUPLICATE_LEG] += 1
            continue
        legs: list[Leg] = []
        bad = False
        for r in sorted(at_pass, key=lambda r: str(r["contract_id"])):
            p = r.get("predicted_prob")
            if isinstance(p, bool) or not isinstance(p, int | float) or not 0.0 <= float(p) <= 1.0:
                bad = True
                break
            legs.append(
                Leg(
                    str(r["contract_id"]),
                    float(p),
                    _int_or_none(r.get("quote_bid_cents")),
                    _int_or_none(r.get("quote_ask_cents")),
                    r.get("quote_observed_at"),
                )
            )
        if bad:
            excluded[EV_BAD_PROBABILITY] += 1
            continue
        known = listed | set(tickers)
        events.append(
            Event(
                key, target, city, venue_event, decided_at, cutoff, tuple(legs), listed,
                {t: results[t] for t in known if t in results},
                frozenset(t for t in known if t in disagree),
            )
        )  # fmt: skip
    return events, excluded


# ---- venue_edge: the per-θ edge, written only by a confirmed look-1 (build item 9) ---

_LOOK1_TOKEN = object()


class Look1NotBuilt(RuntimeError):
    """Look-1 (the shadow paper book, §Measurement) does not exist yet."""


@dataclass(frozen=True)
class Look1Confirmation:
    """A confirmed look-1 for one θ: >= 150 post-selection events on >= 40 dates, >= 100
    traded, disjoint from selection, K = 1, BOTH bounds > 0. Only
    :func:`confirm_look1` may construct one; anything else raises."""

    theta_name: str
    role: str
    n_events: int
    n_dates: int
    n_traded: int
    lb_t: float
    lb_eb: float
    token: object = field(repr=False, compare=False, default=None)

    def __post_init__(self) -> None:
        if self.token is not _LOOK1_TOKEN:
            raise TypeError("a Look1Confirmation is made only by confirm_look1")


def confirm_look1(*_: Any, **__: Any) -> Look1Confirmation:
    """THE stub for look-1. Nothing can confirm until the shadow book and its fill check
    (build item 5) exist, so this always raises."""
    raise Look1NotBuilt(
        "look-1 (ADR-026 Amendment 2026-10-19 §Measurement) is not built: the shadow paper "
        "book and its recorder fill check (build item 5) do not exist"
    )


def venue_edge_for(confirmation: Look1Confirmation, spec: VenuePnlGateSpec = SPEC) -> str:
    """The ``venue_edge`` value a confirmed look-1 earns, or ValueError. Only a challenger
    can carry it: a price-only or near-copy θ can never reach look-1."""
    if not isinstance(confirmation, Look1Confirmation) or confirmation.token is not _LOOK1_TOKEN:
        raise ValueError("venue_edge is written only from a confirmed look-1")
    c = confirmation
    if c.role != CHALLENGER:
        raise ValueError(f"{c.theta_name} is a {c.role} control: it can never carry venue_edge")
    if not (
        c.n_events >= spec.min_events
        and c.n_dates >= spec.min_dates
        and c.n_traded >= spec.min_traded_events
        and c.lb_t > spec.delta_cents
        and c.lb_eb > spec.delta_cents
    ):
        raise ValueError(f"{c.theta_name}: the look-1 record misses look-1's floors or bounds")
    return VENUE_EDGE_CLAIM


def write_venue_edge(record: ThetaRecord, confirmation: Look1Confirmation) -> ThetaRecord:
    """THE writer of ``venue_edge``: a copy of ``record`` carrying it, only from a
    confirmed look-1 of the same θ. A selection PASS never writes it."""
    if confirmation.theta_name != record.name:
        raise ValueError(f"look-1 of {confirmation.theta_name!r} cannot confirm {record.name!r}")
    if record.role != CHALLENGER:
        raise ValueError(f"{record.name} is a {record.role} control: it can never carry venue_edge")
    return replace(record, venue_edge=venue_edge_for(confirmation))
