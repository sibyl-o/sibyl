"""Cross-domain opportunity primitives.

Defines the unified ``EventOpportunity`` dataclass that every domain
scanner produces, the ``OpportunityScanner`` Protocol that the orchestrator
calls, and the season/status enums that feed the dashboard's status badges.

The intent is one renderer for all event-driven Kalshi domains. Sports
(NHL/MLB/NFL) plug in via this protocol with sportsbook consensus as
``reference_prob``; weather plugs in with GFS ensemble as ``reference_prob``;
economics plugs in with fed-funds futures / FRED consensus. The dashboard
doesn't need to know which.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Protocol


class SeasonStatus(StrEnum):
    """Where a sport sits in its annual cycle. Sports-only concept.

    Weather/economics use :class:`OpportunityStatus.ALWAYS_ACTIVE` instead
    because their underlying data sources are continuous.
    """

    OFFSEASON = "offseason"
    PRESEASON = "preseason"
    REGULAR_SEASON = "regular_season"
    PLAYOFFS = "playoffs"
    UNKNOWN = "unknown"


class OpportunityStatus(StrEnum):
    """Higher-level status that subsumes :class:`SeasonStatus` for sports
    and adds non-sport states (continuous, dormant)."""

    ALWAYS_ACTIVE = "always_active"  # weather, economics — no season concept
    OFFSEASON = "offseason"
    PRESEASON = "preseason"
    REGULAR_SEASON = "regular_season"
    PLAYOFFS = "playoffs"
    DORMANT = "dormant"  # configured but disabled / API key missing
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DomainStatus:
    """What the dashboard renders for a domain header.

    ``next_milestone`` is for offseason states ("Regular season · Sept 4");
    everything else is descriptive.
    """

    domain: str
    status: OpportunityStatus
    season_label: str  # human label, e.g. "Playoffs · Round 2"
    next_milestone: str | None = None  # for offseason
    notes: str | None = None


@dataclass(frozen=True)
class EventOpportunity:
    """One Kalshi contract paired with a model probability and (optionally)
    an external reference probability.

    Cents are integers (Kalshi convention). Probabilities are floats in [0, 1].
    Edges are signed cents: positive = model/reference believes the YES side
    is more likely than Kalshi's ask price implies.

    Domain-specific data lives in ``extras`` (home_team, city, indicator,
    strike, etc.) so the schema stays universal across NHL games, weather
    threshold contracts, and FOMC rate decisions.
    """

    # Identity
    domain: str
    contract_id: str
    event_id: str  # logical event grouping (game_key, fomc_meeting, weather_day_city)
    event_type: str  # "moneyline", "futures", "total", "puck_line", "fomc_decision", etc.
    title: str

    # Time window
    starts_at: datetime | None
    closes_at: datetime | None
    status: str  # "scheduled", "in_progress", "completed", "settled"

    # Kalshi pricing (cents, integers; 0–100)
    yes_ask_cents: int
    yes_bid_cents: int
    yes_last_cents: int
    volume: int
    open_interest: float

    # Model signal
    model_prob: float | None
    model_confidence: float | None
    model_prob_lower: float | None = None  # Venn-Abers / conformal lower
    model_prob_upper: float | None = None  # Venn-Abers / conformal upper
    model_notes: str | None = None

    # External reference (sportsbook consensus, GFS, fed-funds futures, etc.)
    reference_prob: float | None = None
    reference_label: str | None = None  # human source label
    reference_n_books: int | None = None
    reference_books: tuple[str, ...] = field(default_factory=tuple)
    reference_best_american: float | None = None
    reference_worst_american: float | None = None

    # Computed edges (cents). None = no signal.
    edge_vs_market_cents: float | None = None  # 100 * model_prob - yes_ask_cents
    edge_vs_reference_cents: float | None = None  # 100 * reference_prob - yes_ask_cents
    # Primary EV: vs reference if available, else vs model.
    ev_per_dollar: float | None = None

    # Domain-specific free-form fields the dashboard surfaces in extras column.
    extras: dict[str, Any] = field(default_factory=dict)

    @property
    def starts_at_ms(self) -> int | None:
        if self.starts_at is None:
            return None
        return int(self.starts_at.timestamp() * 1000)


def compute_edges(
    *,
    yes_ask_cents: int,
    model_prob: float | None,
    reference_prob: float | None,
) -> tuple[float | None, float | None, float | None]:
    """Compute (edge_vs_market_cents, edge_vs_reference_cents, ev_per_dollar).

    Edge convention: positive = the source thinks YES is more likely than
    Kalshi's ask implies (i.e. Kalshi is too cheap, take the YES).

    EV per dollar uses the *most authoritative* probability available:
    sportsbook consensus > model. This is intentional — operators ranking
    by EV want the consensus signal in front, with the model edge as
    secondary context.
    """
    edge_market: float | None = None
    edge_ref: float | None = None
    ev: float | None = None

    if yes_ask_cents <= 0 or yes_ask_cents >= 100:
        return None, None, None

    if model_prob is not None:
        edge_market = 100.0 * model_prob - yes_ask_cents

    if reference_prob is not None:
        edge_ref = 100.0 * reference_prob - yes_ask_cents

    p_market = yes_ask_cents / 100.0
    primary_p = reference_prob if reference_prob is not None else model_prob
    if primary_p is not None and p_market > 0:
        ev = (primary_p - p_market) / p_market

    return edge_market, edge_ref, ev


# Binary game event types where both contracts (one per outcome) settle the same
# event — NO on A == YES on B. The scanners intentionally emit BOTH sides; the
# dashboard must collapse them to one (highest-edge) so it doesn't present the
# Kalshi correlated-bet trap (.claude/rules/kalshi-betting.md). Multi-outcome
# types (futures with 8+ teams, fomc strikes) are NOT deduped — different
# strikes are genuinely independent.
_BINARY_GAME_EVENT_TYPES = frozenset(
    {"moneyline", "win", "puck_line", "spread", "total"}
)


def _opp_edge(o: EventOpportunity) -> float:
    """Best available edge for ranking — reference (consensus) first, then model."""
    if o.edge_vs_reference_cents is not None:
        return o.edge_vs_reference_cents
    if o.edge_vs_market_cents is not None:
        return o.edge_vs_market_cents
    return float("-inf")


def dedupe_event_opportunities(
    opps: list[EventOpportunity],
) -> list[EventOpportunity]:
    """Collapse both sides of each binary game to the single highest-edge side.

    Keyed on ``(event_type, event_id, line)`` so the two outcomes of one game/
    total (which share an event_id and settle identically) become one row, while
    distinct strikes/lines and multi-outcome futures pass through untouched.
    """
    best: dict[tuple[Any, ...], EventOpportunity] = {}
    passthrough: list[EventOpportunity] = []
    for o in opps:
        if o.event_type not in _BINARY_GAME_EVENT_TYPES:
            passthrough.append(o)
            continue
        key = (o.event_type, o.event_id, o.extras.get("line"))
        cur = best.get(key)
        if cur is None or _opp_edge(o) > _opp_edge(cur):
            best[key] = o
    return passthrough + list(best.values())


class OpportunityScanner(Protocol):
    """Per-domain scanner that produces a list of opportunities.

    Concrete implementations live next to the domain-specific data
    sources (e.g. ``opportunities.nhl.NHLOpportunityScanner``). They own:

    - Discovering active Kalshi contracts via the per-domain market scanner
    - Loading the production model
    - Optionally consulting a reference source (sportsbook, GFS, FRED)
    - Returning a clean list of :class:`EventOpportunity` records

    Errors should be caught internally — return an empty list rather
    than raising so the orchestrator can keep running other domains.
    """

    domain: str

    async def status(self, today: date | None = None) -> DomainStatus: ...

    async def scan(self) -> list[EventOpportunity]: ...
