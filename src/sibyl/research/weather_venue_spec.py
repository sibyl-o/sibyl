"""The thresholds of weather bar v4 (``weather-venue-bar-v4``), as ONE committed value.

ADR-026, "Amendment 2026-10-19" is the normative spec. Every number here is decided
there (Open questions 1-11) and is copied, not chosen. The bar is NOT registered:
registration waits for the whole build list (the amendment's §Data requirements), and
:func:`registration_blockers` names what is still missing. Until then bar v3 is the only
weather bar, and nothing here is read by the weekly ``sibyl-tournament-round@weather``
run.

PURE and import-light on purpose: ``tournament.py`` imports :data:`VENUE_PNL_GATE_V1` to
name it in ``WEATHER_PROMOTION_BAR_V4``'s ``paired_gate`` text, as bar v3 names
``PAIRED_GATE_V1``. A new class, not a field on ``weather_paired_gate.PairedGateSpec``:
adding a field to that class would change ``PAIRED_GATE_V1``'s digest, and so bar v3's.

THE UNSET FIELDS. A value the amendment leaves to registration, or that needs a build
item that does not exist yet, is ``None`` here. A ``None`` field is a REFUSAL, never a
default: :func:`registration_blockers` lists it, and the scorer that reads it fails
closed (an unset design Δ never fires the look; an unset lag-1 cap never passes one).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

#: Bar v4's ``edge_claim``, verbatim from the amendment (§edge_claim). It names the
#: comparator only, so it is true of a FAIL record too, θ⁰'s included, and never says
#: "beats".
EDGE_CLAIM_V4 = (
    "compared_against_venue_net_of_costs: selection-only bar, unconfirmed; two-sided legs, "
    "one position per event, 1 contract, whole-cent taker fee, latency unpriced; paper"
)

#: The per-θ edge, written only by a confirmed look-1 (never by the bar). The amendment's
#: literal (§edge_claim): ``venue_edge = "beats_venue_net_of_costs"``.
VENUE_EDGE_CLAIM = "beats_venue_net_of_costs"


@dataclass(frozen=True)
class CopyDiagnosticThreshold:
    """The behavioural copy diagnostic's reclassification threshold (amendment §θ⁰).

    A challenger is reclassified a near-copy CONTROL when its mean |100·p_k − mid_k| over
    quotable legs is at most ``max_mean_abs_dev_cents``, OR the share of its traded
    events whose one position equals a near-copy control's is at least
    ``min_share_matching_near_copy``. Either trips it (fail-closed toward "control").
    Set from control data before registration (build item 2); until then the spec holds
    ``None`` and refuses registration."""

    max_mean_abs_dev_cents: float
    min_share_matching_near_copy: float


@dataclass(frozen=True)
class VenuePnlGateSpec:
    """Bar v4's gate thresholds. Its digest goes into ``WEATHER_PROMOTION_BAR_V4``'s
    ``paired_gate`` text, so the bar's digest covers every field here. A changed field is
    a new spec version (and a new registration, K carried forward), never an edit.

    Money is integer cents. ``alpha``, ``recorder_void_frac`` and the copy threshold's
    share are fractions. Exact rationals are spelled as strings (``"9/10"``) so the
    digest carries no float drift."""

    version: str
    # -- the statistic and its costs (§The paired statistic, §The costs)
    statistic: str
    comparator: str
    predictions: str
    delta_cents: int
    delta_rule: str
    margin_cents: int
    contracts: int
    edge_tol_cents: float
    fill_yes: str
    fill_no: str
    fee: str
    fee_schedule_sha256: str | None
    position_rule: str
    settlement: str
    # -- the legs (§Definitions, §Decision time and quotes)
    quotable_rule: str
    quote_strictly_before_decision: bool
    quote_max_age_s: int
    order_latency_s: int
    recorder_void_frac: float
    decision_time: str
    # -- the bounds (§Multiplicity, δ, the look, and the floors)
    alpha: float
    n_boot: int
    bootstrap: str
    seed_rule: str
    range_bound: str
    range_cents: int
    k_cum_start: int
    # -- the look and the floors
    look: str
    min_events: int
    min_dates: int
    min_events_per_city: int
    min_traded_events: int
    rare_trader_cutoff_events: int
    design_delta_cents: int | None
    rho1_cap: float | None
    rho1_basis: str
    climatology: str
    r2: str
    # -- eligibility (§θ⁰: price-only and near-copy controls)
    near_copy_market_weight: str
    near_copy_controls: tuple[str, ...]
    copy_diagnostic_threshold: CopyDiagnosticThreshold | None
    # -- frozen at registration
    city_set: tuple[str, ...] | None
    constructions_sha256: str | None

    def digest(self) -> str:
        """First 16 hex of sha256 over the sorted-key JSON of EVERY field."""
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


VENUE_PNL_GATE_V1 = VenuePnlGateSpec(
    version="venue-pnl-gate-v1",
    statistic="G = net P&L in cents of the event's ONE position; an event that trades nothing is 0",
    comparator="the venue at the decision-time tradable touch, net of fee; its score is 0",
    predictions="raw per-leg P(YES), no R1e rest-cell rescale (Open question 8)",
    delta_cents=0,
    delta_rule="strict lb > delta on BOTH bounds (Open question 3)",
    margin_cents=1,
    contracts=1,
    edge_tol_cents=1e-9,
    fill_yes="ask",
    fill_no="100 - bid",
    fee=(
        "kalshi_fee_cents(price, 1) = ceil(7*P*(100-P)/10000), whole cent, taker, on the "
        "traded price"
    ),
    fee_schedule_sha256=None,
    position_rule=(
        "one position per event: the tradable candidate with the largest net edge >= margin, "
        "ties to the lower ticker; an unfillable selection books 0, no fallback"
    ),
    settlement=(
        "y = the first decided venue_result of the traded leg (venue_result in {yes,no}, "
        "venue_status in {finalized,determined}); at most one YES per event, else void"
    ),
    quotable_rule="1 <= bid < ask <= 99, integer cents; two-sided legs only",
    quote_strictly_before_decision=True,
    quote_max_age_s=120,
    order_latency_s=2,
    recorder_void_frac=0.10,
    decision_time="the latest pass before 10:00 local on the target day (FORECAST_CUTOFF_LOCAL)",
    alpha=0.05,
    n_boot=10_000,
    bootstrap=(
        "date-cluster bootstrap-t of the pooled per-event mean; c = max(joint max-stat c over "
        "challengers with se > ZERO_SE_TOL, z at 1 - alpha/K_cum)"
    ),
    seed_rule="sha256(matrix_tag|look_at|date_set_sha256|spec_digest), first 16 hex",
    range_bound=(
        "Maurer-Pontil 2009 Thm 4 on X_d = (sum of G on date d)/C: "
        "Xbar - sqrt(2 V L / n) - 7 R L / (3 (n - 1)), L = ln(2 / (alpha / K_cum))"
    ),
    range_cents=200,
    k_cum_start=11,
    look=(
        "ONE pooled fixed-size look: fires once every floor is met AND the range term "
        "7 R L / (3 (n - 1)) <= design_delta_cents; inconclusive before that"
    ),
    min_events=150,
    min_dates=40,
    min_events_per_city=15,
    min_traded_events=100,
    rare_trader_cutoff_events=450,
    design_delta_cents=None,
    rho1_cap=None,
    rho1_basis="lag-1 autocorrelation of X_d over adjacent scored target dates in date order",
    climatology=(
        "event Brier of the raw per-leg P(YES) on quotable legs strictly below the in-sample "
        "constant c = mean over events of the event's YES fraction"
    ),
    r2="scorecard_R2/weather",
    near_copy_market_weight="9/10",
    near_copy_controls=("9/10", "19/20"),
    copy_diagnostic_threshold=None,
    city_set=None,
    constructions_sha256=None,
)

#: Build items of the amendment (§Data requirements) that no code satisfies yet. Each one
#: blocks registration on its own, whatever the spec's fields say.
UNBUILT_ITEMS: tuple[str, ...] = (
    "item 5: the book-recorder rebuild at an instant, the quote-agreement report, the fill "
    "check and the inter-host clock offset (fillable is a stub: every event "
    "recorder_unavailable)",
    "item 7: a venue-sourced strike-geometry record for every scored leg",
    "item 8: the grounding SQL and its outputs committed under docs/",
    "look-1: the shadow paper book that confirms a selection (venue_edge's only writer)",
    "control 4: zero-EV false-pass rates measured at <= alpha on the registered design delta",
)


def registration_blockers(spec: VenuePnlGateSpec) -> list[str]:
    """Why ``spec`` cannot register, or ``[]``. Every unset field, then every unbuilt
    item. Nothing here registers anything: an empty list is a precondition only."""
    out: list[str] = []
    if spec.fee_schedule_sha256 is None:
        out.append(
            "fee_schedule_sha256 unset: a fresh, operator-authorised fetch of the KXHIGH* fee "
            "schedule, parsed into f and reconciled with kalshi_fee_cents at every price 1-99"
        )
    if spec.design_delta_cents is None:
        out.append("design_delta_cents unset: the design Δ is fixed at registration")
    if spec.rho1_cap is None:
        out.append(
            "rho1_cap unset: the lag-1 cap ρ₁* is pinned from build item 4's simulations "
            "(research/weather_venue_bar_v4/results_2026-11-28.txt: of the candidates, 0.6 is "
            "the largest keeping every simulated design <= alpha/K_cum, 0.8 the largest <= alpha; "
            "the operator picks the level)"
        )
    if spec.copy_diagnostic_threshold is None:
        out.append("copy_diagnostic_threshold unset: set from control data before registration")
    if spec.city_set is None:
        out.append("city_set unset: the city set is frozen at registration")
    if spec.constructions_sha256 is None:
        out.append("constructions_sha256 unset: every challenger's declared construction")
    out.extend(UNBUILT_ITEMS)
    return out


class RegistrationRefused(RuntimeError):
    """Bar v4's spec is not registrable (:func:`registration_blockers` is non-empty)."""


def require_registrable(spec: VenuePnlGateSpec) -> None:
    """Raise :class:`RegistrationRefused` unless every blocker is cleared."""
    blockers = registration_blockers(spec)
    if blockers:
        raise RegistrationRefused(f"{spec.version} is not registrable: " + "; ".join(blockers))
