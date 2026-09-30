"""Observe-only measurement-health invariants for the ADR-021 scoreboard.

The ADR-021 measurement-first scoreboard turns settled predictions into a
falsifiable per-``(model_id, model_version, domain)`` quality series
(``alpha_event_ledger`` → ``model_performance_series``). The series is only as
trustworthy as the plumbing that fills it — and that plumbing has SILENT failure
modes we have hit in production and found ONLY by hand-running SQL:

* **Re-emission bloat** (PR #1133): a held bet is re-scored every paper-daemon
  scan, so ``record_prediction`` mints a fresh ledger row each cycle. One bet
  left 85 settled rows for a crypto bracket / 13 for an mlb contract; the binary
  scoreboard counted each as an independent observation (inflated ``n``, a
  falsely-tight CI, a frozen metric). #1133 deduped at SCORE time, so the SERIES
  ``n`` is now ≈ distinct contracts — but the LEDGER still carries the bloat,
  which this module surfaces so a regression is visible.
* **Identity gap** (unmatched settlements): a settled row that carries no
  ``model_id``/``model_version`` can never be attributed to a series — it is
  silently un-scored.
* **Incomplete partitions** (crypto void/expire): a scalar-bracket event with
  some-but-not-all legs settled is a partial partition that the RPS completeness
  gate drops PERPETUALLY — a non-random exclusion that never scores.
* **Stale-open predictions** (the other side of the unmatched-settlement gap): a
  prediction RECORDED in ``alpha_event_ledger`` (``settled_at IS NULL``) whose
  event has almost certainly resolved by now — its ``predicted_at`` is older than
  the domain's conservative resolution window — but whose settlement never
  arrived/back-filled. The row ages OPEN forever, so that prediction is NEVER
  scored. PG-derivable directly here (``predicted_at`` + a per-domain window;
  NOT ``time_to_resolution_hours``, which is NULL until settlement).
* **Un-costed net P&L** (the tautological-check class, audit 2026-08-01 theme
  T8): the ledger promises ``realized_pnl_cents = gross_pnl_cents -
  cost_cents``, but ``cost_cents`` is NULL on every settled row, so a check of
  the form "count rows where realized ≠ gross − cost" returns 0 **because its
  precondition never holds** — a green verdict that CANNOT go red, while
  ``realized_return_after_costs`` is NULL on ~1.1M rows. ``cost_accounting``
  splits that into three honest states: the invariant ran and held (pass), ran
  and BROKE (fail), or COULD NOT RUN (warn/info — never pass).
* **Maturity**: a folding/low-``n`` series is not yet trustworthy (honest "not
  enough data yet", not a defect).
* **Staleness**: a series that stopped advancing (settlement stream starved).
* **Dead producer** (2026-08-01 control_1n RCA, carry-forwards #3/#4): every
  check above counts rows that ARRIVED; none asks whether the thing writing them
  is still alive. A sleeve whose NAV is frozen keeps emitting ``0.0`` returns
  forever — ``freshness`` passes (``computed_at`` is current), ``maturity``
  passes as ``n`` grows — so an accrual-only panel reads green on a corpse.
  ``producer_liveness`` attests the OTHER half: zero mark-delta AND zero orders
  over ``DEAD_PRODUCER_WINDOW_BDAYS``. It FLAGS (``warn``) and never acts — a
  reboot mimics producer death and stopping a campaign is not reversible, so the
  ruling stays human (panel amendment 2026-08-01). (This originally cited a "§8
  termination"; retracted 2026-08-17 — the frozen protocol defines no such
  branch. The reboot ambiguity is the real reason, and it stands on its own.)

This module makes all of those LOUDLY OBSERVABLE via DB-derived invariant
checks + counters, WITHOUT ever touching the ledger/series or a trade/risk path.

Design (mirrors ``feature_starvation.py``, the observe-only tripwire template):
- **Read-only**: every query is a SELECT; nothing is mutated.
- **Fail-soft**: a missing DB / failed query degrades to a partial report with
  an ``errors`` note — it NEVER raises. ``measurement_health(None)`` is a valid
  degraded report.
- **Not on the hot path**: computed on demand for the operator portal
  (``/api/portal/measurement-health``), never inside settle/score/risk.
- **Honest, not alarmist**: maturity + ledger re-emission are INFO/WARN
  (informational); only an un-attributable identity gap, a broken open/settled
  accounting, or a broken gross-vs-net accounting is a FAIL.
- **An un-run check is never a pass**: where a check's precondition does not
  hold, it reports INFO/WARN saying so. Collapsing "not applicable" into "pass"
  is how a measurement instrument comes to read green forever.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

# ``settle_reason`` values meaning "settled but NEVER TRADED" — the forecast sweep
# and the M5 reconciler's back-fills, which zero gross/realized and write
# ``cost_cents=NULL`` because there was no position, hence no fee. Re-exported
# from the module that WRITES those reasons (single source of truth); used here to
# exclude them from the executed cohort the cost-accounting invariant judges, so a
# forecast-only domain never ambers for a fee it did not incur. The import is
# safe at module scope: ``alpha_event_ledger`` pulls only stdlib eagerly.
from sibyl.learning.alpha_event_ledger import FORECAST_SETTLE_REASONS

logger = logging.getLogger(__name__)

# ── Named thresholds (panel order: knobs are explicit, not buried) ──────────

# Ledger re-emission ratio (settled_rows / distinct settled contracts) above
# which the ledger is flagged as bloated. Post-#1133 the SCOREBOARD dedups, so a
# high ledger ratio is INFORMATIONAL (WARN), not a defect — but a regression of
# the score-time dedup would show up as a series ``n`` that tracks this ratio.
REEMISSION_RATIO_WARN = 2.0

# Cardinality cross-check (the real #1133 regression guard): the series ``n`` must
# not EXCEED the distinct settled predictions that exist in the ledger. The
# windowed series n is a SUBSET of the all-time distinct count, so n > distinct is
# impossible unless the score-time dedup regressed (re-emissions re-counted as
# independent obs). A tiny slack absorbs a settle-vs-read race (a settlement
# landing between the series compute and this read); beyond it is a real FAIL.
# (The reverse — n far BELOW distinct — is window-confounded, so not checked here.)
CARDINALITY_EXCESS_SLACK = 1

# Metric families whose series ``n`` IS a count of ledger-settled predictions, so
# the #1133 cardinality cross-check (series n <= distinct settled units) is
# meaningful: ``brier`` (binary IC/Brier, one obs per settled CONTRACT), ``rps``
# and ``crps`` (scalar-bracket / weather-ladder, one obs per settled EVENT). Every
# OTHER metric_kind is NOT ledger-backed — ``composite_rank_ic`` is dual-written
# straight into model_performance_series from festina_composite_stats (equities
# has ZERO alpha_event_ledger rows; its n = the scored universe size per rebalance),
# and the strategy-PnL family (``psr``/``expectancy``/``cvar_reduction``) counts
# trading days/trades, not ledger predictions. For those the ledger cross-check is
# structurally N/A: applying it produced the equities_v7 spurious FAIL (series
# n=298 universe names vs 0 equities ledger contracts) that painted the Pulse/Live/
# Risk heroes red (2026-07-13). Routed to ``expected_distinct=None`` → cardinality
# emits INFO, not a bogus FAIL.
_LEDGER_BACKED_METRIC_KINDS = frozenset({"brier", "rps", "crps"})

# Minimum settled observations before a series point is treated as trustworthy.
# Below this the maturity check is INFO ("not enough data yet"), never WARN/FAIL.
MIN_OBSERVATIONS_TRUSTWORTHY = 30

# Per-domain freshness cadence (HOURS). A series whose latest ``computed_at`` is
# older than its domain's cadence is WARN (the settlement stream may be starved).
# Deliberately GENEROUS — a weekly/offseason domain must not amber on a normal
# gap. The default covers domains not enumerated.
DEFAULT_STALENESS_WARN_HOURS = 24 * 14  # 14 days
DOMAIN_STALENESS_WARN_HOURS: dict[str, int] = {
    "nfl": 24 * 21,  # weekly in-season + a long offseason
    "mlb": 24 * 7,  # near-daily in-season
    "nhl": 24 * 21,
    "crypto": 24 * 3,  # hourly/daily partitions resolve constantly
    "weather": 24 * 7,
    "economics": 24 * 45,  # monthly-ish releases
    "equities": 24 * 14,  # weekly rebalance
    "futures": 24 * 14,
}

# Scalar-bracket (mutually-exclusive ORDERED partition) domains — the
# incomplete-partition (void/expire) exclusion only applies to these. Kept in
# sync with ``ScoreboardConfig.scalar_bracket_domains`` (crypto today; weather
# follows once its ladder geometry is stamped).
SCALAR_BRACKET_DOMAINS: frozenset[str] = frozenset({"crypto", "weather"})

# Per-domain STALE-OPEN window (HOURS). An OPEN ledger row (``settled_at IS
# NULL``) whose ``predicted_at`` is older than its domain's window is "aged-open":
# the event has almost certainly resolved, but no settlement ever arrived, so the
# prediction will never be scored. Each window is a CONSERVATIVE upper bound on
# the domain's expected resolution latency PLUS a generous grace, so a NORMAL
# in-flight open row NEVER trips. The default covers domains not enumerated.
DEFAULT_STALE_OPEN_THRESHOLD_HOURS = 24 * 30  # 30 days
STALE_OPEN_THRESHOLD_HOURS: dict[str, int] = {
    "mlb": 48,  # a game resolves same-day; 2d grace
    "nfl": 48,  # weekly games resolve within hours of kickoff; 2d grace
    "nhl": 48,
    # weather: NOT "daily settlement, 2d grace" — that read the metric and not the
    # ledger. Measured on the live gmk rows (2026-08-29, 4,516 settled — the rows
    # with a measurable predicted_at→settled_at interval; the 4,575 cited in
    # `weather/baseline_observations.py` is the same day's calibration census over
    # every settled row, a different population of one snapshot): time to
    # resolution is p25 19.4h / median 33.1h / **p95 304.7h**, because the scanned
    # universe spans a 7-day horizon (`domains/weather/contract_generator.py`,
    # horizon_days = 7) — a strike for a target date a week out is open BY DESIGN
    # for that week before its event even happens. At 48h the check therefore ages
    # the majority of CORRECT rows, which violates the contract stated above; it
    # simply had too few weather rows to trip past STALE_OPEN_FAIL_COUNT.
    #
    # The unselected baseline (`weather/baseline_observations.py`) records the
    # WHOLE scanned ladder rather than the few strikes that clear min_edge_cents,
    # so it would have pushed the count decisively over and turned the surface red
    # with the wrong diagnosis — "a settlement-stream drop" for events that have
    # not occurred yet. Derivation, not a guess: p95 304.7h + ~1d grace.
    #
    # Since #2395 a record-only row with no venue verdict stays open, correctly, up to
    # VENUE_SETTLEMENT_BOUND (10 days) past its target day's UTC end. A row predicted a
    # week ahead can therefore be legitimately open for ~18 days and count here as
    # stale. That is rare (17 of 3,415 archived events settled more than 24h late), and
    # the check needs STALE_OPEN_FAIL_COUNT AND STALE_OPEN_FAIL_FRACTION to fail, so the
    # window is unchanged. A weather stale_open warn is worth reading against that
    # bound before it is read as a settlement-stream drop.
    "weather": 336,  # 14d
    "crypto": 24 * 21,  # covers the ">7d" horizon bucket + a wide grace (21d)
    "economics": 24 * 60,  # monthly-ish FRED/Fed releases; 60d grace
    # equities: a paper-decision SLATE row (execution/equities_slate_ledger.py)
    # is open BY DESIGN for the whole production forward horizon, so the 30d
    # default would age EVERY correct row and turn this surface red on correct
    # behaviour. Derivation, not a guess:
    #   90d  the production forward horizon — `festina backtest-ic
    #        --horizon-days` defaults to 90 and `_persist_equities_series`
    #        stamps that as the horizon_bucket;
    #   + 5d `forward_returns.excess_forward_return` snaps T+H FORWARD by up to
    #        `max_slippage_days=5` calendar days to land on a trading bar, so
    #        95d is the earliest a correct row can settle at all;
    #   +25d grace for the daily price ingest, the settler sweep's cadence and
    #        a long holiday stretch. Same ABSOLUTE grace the NFL season-futures
    #        class override allows on its 215d open-by-design window (240d).
    # ⇒ 120d. Still a BOUND, not an exemption: a slate row open past 120d is a
    # genuine settler drop and still pages.
    "equities": 24 * 120,
}

# Per-(domain, contract-class) stale-open OVERRIDES. Some contract CLASSES are
# open-by-DESIGN far longer than their domain's window — e.g. NFL season-long
# futures (``KXNFL-26-WIN-KC``: champion markets recorded in July that resolve
# at the Super Bowl in February). EXCLUDING them would blind the invariant, so
# instead each class gets its OWN conservative window and still pages when its
# real resolution date passes (a WIN future still open in March is a genuine
# settlement-stream drop). First matching SQL ``LIKE`` pattern wins; rows
# matching no pattern use the domain window. Game contracts are a different
# series (``KXNFLGAME-…``) and never match ``KXNFL-%``.
STALE_OPEN_CLASS_OVERRIDES: dict[str, tuple[tuple[str, int], ...]] = {
    # KXNFL-<yy>-… season futures: predicted pre-season (Jul), champion resolves
    # early Feb (~215d open by design) + grace ⇒ 240d.
    "nfl": (("KXNFL-%", 24 * 240),),
}

# Stale-open WARN→FAIL escalation. A handful of aged-open rows is plausibly
# benign (a void/no-settle that legitimately never resolves), so >0 is WARN. A
# large ABSOLUTE count, OR a meaningful RATE relative to the domain's settled
# count, is unambiguously a settlement-stream drop, so it escalates to FAIL.
STALE_OPEN_FAIL_COUNT = 10
STALE_OPEN_FAIL_FRACTION = 0.05  # 5% of the domain's settled predictions
# The RATE rule only AUGMENTS the absolute-count rule once a series has enough
# settled history for a proportion to be meaningful. Without this floor, 5% of a
# tiny denominator (e.g. 0.05 × 15 = 0.75) would let a SINGLE benign void FAIL a
# brand-new low-volume model — contradicting the honest-not-alarmist contract
# (a single stale row must stay WARN). Below the floor, only the absolute count
# (> STALE_OPEN_FAIL_COUNT) can escalate to FAIL.
MIN_SETTLED_FOR_RATE = 20

# Producer-liveness window (BUSINESS DAYS). The options-sleeve producer appends
# exactly one NAV point per business day (``scripts/write_options_sleeve_returns
# .py``), so the window has to survive one legitimately missed run — a market
# holiday butted against a weekend, or the boot-window DNS failure of 2026-08-01
# — while still catching death inside a single trading week, i.e. before it burns
# more than ~1/6 of a 30-observation-day accrual clock unnoticed.
#
# MUST equal ``incident_digest._DEAD_PRODUCER_BDAYS``: the 9am digest and this
# panel judge the SAME producers on the same signal, and two hand-maintained
# windows for one signal is precisely the drift class ``aged_open_predicate``
# was consolidated to kill. Pinned by test rather than by import —
# ``incident_digest`` pulls ``sibyl.db`` at module scope, and a DB import must
# not become a dependency of a health module.
DEAD_PRODUCER_WINDOW_BDAYS = 5

# Sleeve NAV histories + the per-strategy options trade log, relative to the data
# dir. These are the ONLY two artifacts the liveness check reads, and it reads
# them without writing: nothing under ``data/sleeves/`` may be repaired,
# back-filled or rotated by a measurement instrument.
_SLEEVES_SUBDIR = "sleeves"
_OPTIONS_TRADE_LOG_NAME = "options_trades.jsonl"

# Repo root resolution mirrors ``scoreboard.py``/``ops_dashboard`` (parents[3]),
# so the default data dir is the same ``<repo>/data`` the rest of the fleet uses.
_REPO_ROOT = Path(__file__).resolve().parents[3]

# Status severity ordering — the overall status is the WORST per-series status.
_STATUS_ORDER = {"pass": 0, "info": 1, "warn": 2, "fail": 3}


def _worst(statuses: list[str]) -> str:
    """Worst (highest-severity) status in the list; ``pass`` for an empty list."""
    worst = "pass"
    for s in statuses:
        if _STATUS_ORDER.get(s, 0) > _STATUS_ORDER.get(worst, 0):
            worst = s
    return worst


class _DbLike(Protocol):
    """The read-only slice of ``SibylDatabase`` this module needs."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class InvariantCheck:
    """One PASS/INFO/WARN/FAIL invariant + a human message."""

    name: str
    status: str  # pass | info | warn | fail
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "message": self.message}


@dataclass(frozen=True)
class SeriesHealth:
    """Measurement health for one ``(model_id, model_version, domain)`` series.

    Carries the latest series point (metric + n + CI + staleness) plus the
    per-domain ledger-health counters and the invariant verdicts. ``status`` is
    the worst of ``checks``.
    """

    model_id: str
    model_version: int
    domain: str
    metric_kind: str | None
    n: int | None
    metric_value: float | None
    ci_low: float | None
    ci_high: float | None
    low_sample: bool | None
    computed_at: str | None  # isoformat
    staleness_hours: float | None
    # Per-(model,version,domain) ledger-derived counters.
    settled_rows: int
    open_rows: int
    total_rows: int
    distinct_contracts: int
    distinct_events: int
    reemission_ratio: float | None
    n_incomplete_events: int
    # Stale-open: open ledger rows aged past the domain's resolution window
    # (never-settled → never-scored) + the oldest such row's age in hours.
    aged_open: int
    oldest_open_age_hours: float | None
    # Cost accounting (gross-vs-net). ``n_executed_settled`` is the settled rows
    # that were actually TRADED (a forecast/reconciler/record_only settle is
    # excluded — no position, no fee); ``n_costed`` is how many of those carry a
    # non-NULL ``cost_cents``. The two are reported SEPARATELY on purpose: a
    # single "violations" number cannot distinguish "0 broken rows" from "0 rows
    # the check could even look at".
    n_executed_settled: int
    n_costed: int
    n_cost_inconsistent: int
    n_cost_negative: int
    checks: list[InvariantCheck]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "domain": self.domain,
            "metric_kind": self.metric_kind,
            "n": self.n,
            "metric_value": self.metric_value,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "low_sample": self.low_sample,
            "computed_at": self.computed_at,
            "staleness_hours": self.staleness_hours,
            "settled_rows": self.settled_rows,
            "open_rows": self.open_rows,
            "total_rows": self.total_rows,
            "distinct_contracts": self.distinct_contracts,
            "distinct_events": self.distinct_events,
            "reemission_ratio": self.reemission_ratio,
            "n_incomplete_events": self.n_incomplete_events,
            "aged_open": self.aged_open,
            "oldest_open_age_hours": self.oldest_open_age_hours,
            "n_executed_settled": self.n_executed_settled,
            "n_costed": self.n_costed,
            "n_cost_inconsistent": self.n_cost_inconsistent,
            "n_cost_negative": self.n_cost_negative,
            "checks": [c.to_dict() for c in self.checks],
            "status": self.status,
        }


@dataclass(frozen=True)
class UnscoredDomain:
    """A domain with settled ledger rows but NO ``model_performance_series``
    point — settlements arriving but nothing scored (the silent measurement gap
    #7 exists to surface). INFO, not a hard fail: equities/futures are scored by
    other paths and a brand-new domain legitimately has no series yet."""

    domain: str
    settled_rows: int
    distinct_contracts: int
    n_incomplete_events: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "settled_rows": self.settled_rows,
            "distinct_contracts": self.distinct_contracts,
            "n_incomplete_events": self.n_incomplete_events,
        }


@dataclass(frozen=True)
class DomainCoverage:
    """Per-domain measurement FUNNEL: recorded → settled → scored.

    Closes the blind spot the series-anchored report misses. The series loop is
    keyed on ``model_performance_series`` rows and the :class:`UnscoredDomain`
    check needs ``settled_rows > 0``, so a domain that RECORDS predictions but
    never settles (e.g. crypto: 547 recorded / 0 settled / 0 series) has neither a
    series row nor settled rows and was previously invisible — the worst starvation
    case fell through the one report meant to catch it.

    ``status``: ``pass`` (scored) / ``info`` (settled rows but no series — scored by
    another path or a brand-new domain; OR recorded-but-still-in-flight) / ``warn``
    (recorded, 0 settled, AND open rows aged past the domain's resolution window —
    a genuine settlement stall). The aged-open gate is what keeps a domain whose
    predictions are merely still in-flight (no event has resolved yet) from
    false-alarming. Observe-only.
    """

    domain: str
    recorded: int  # total production ledger rows (settled + open)
    settled: int
    open_rows: int  # recorded, awaiting settlement
    aged_open: int  # open rows past the domain's resolution window (should have settled)
    scored: bool  # has ≥1 model_performance_series point
    settlement_rate: float  # settled / recorded (0.0 when recorded == 0)
    status: str  # pass | info | warn
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "recorded": self.recorded,
            "settled": self.settled,
            "open_rows": self.open_rows,
            "aged_open": self.aged_open,
            "scored": self.scored,
            "settlement_rate": self.settlement_rate,
            "status": self.status,
            "note": self.note,
        }


@dataclass(frozen=True)
class BracketCoherence:
    """Per-domain scalar-bracket EMISSION coherence (ADR-021 #21, observe-only).

    For a scalar-bracket domain (e.g. crypto), the brackets of ONE event are a
    mutually-exclusive PARTITION — their recorded ``predicted_prob`` must sum to ~1
    (EXACTLY ONE settles YES). When the per-bracket probabilities sum far from 1 the
    recorded values are NOT calibrated YES-forecasts (e.g. direction-adjusted
    bet-confidence is recorded instead), so the event-level RPS scoreboard is
    computed on incoherent inputs and is untrustworthy. This is a READ-ONLY tripwire
    that SURFACES the defect — it does not (and cannot) repair the recorded rows; the
    repair is a record-path fix that emits a coherent sum-to-1 ladder.
    """

    domain: str
    n_partition_events: int  # events with >=2 recorded brackets (a partition)
    n_incoherent: int  # of those, how many have sum_p outside [low, high]
    worst_sum_p: float | None  # the most extreme Σp observed (e.g. 21.2)
    mean_sum_p: float | None
    status: str  # pass | info | warn | fail
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "n_partition_events": self.n_partition_events,
            "n_incoherent": self.n_incoherent,
            "worst_sum_p": self.worst_sum_p,
            "mean_sum_p": self.mean_sum_p,
            "status": self.status,
            "note": self.note,
        }


@dataclass(frozen=True)
class ProducerLiveness:
    """Is the thing that WRITES a measurement series still alive? (RCA #3/#4.)

    Every other invariant in this module reads rows that arrived. A producer can
    die while its series keeps accruing: a frozen NAV still yields a ``0.0``
    return for every business-day pair, so ``n`` climbs, ``computed_at`` stays
    current, and an accrual-only panel attests a corpse.

    "Dead" needs BOTH signals the RCA names — zero mark-delta AND zero orders in
    the window — so a sleeve that is legitimately flat but still trading, or
    holding a position it does not re-trade, is never called dead.

    ``status`` is ``pass`` | ``info`` | ``warn`` and is NEVER ``fail``: a reboot
    mimics producer death and stopping a campaign is not reversible, so this is a
    flag a human reads, not a verdict that acts. (The "§8 termination" phrasing
    this once cited was retracted 2026-08-17 — no such branch exists.) Every raw
    value the verdict was derived from is carried alongside it.
    """

    producer: str
    nav_points_in_window: int
    nav_delta_cents: int | None  # None = no parseable history, NOT "flat"
    orders_in_window: int | None  # None = trade log unreadable, NOT "no orders"
    last_nav_date: str | None
    window_start: str
    status: str  # pass | info | warn (never fail)
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "producer": self.producer,
            "nav_points_in_window": self.nav_points_in_window,
            "nav_delta_cents": self.nav_delta_cents,
            "orders_in_window": self.orders_in_window,
            "last_nav_date": self.last_nav_date,
            "window_start": self.window_start,
            "status": self.status,
            "note": self.note,
        }


@dataclass(frozen=True)
class MeasurementHealthReport:
    """Top-level observe-only measurement-health report."""

    status: str  # worst of all series + unscored + coverage + coherence + liveness
    generated_at: str
    series: list[SeriesHealth] = field(default_factory=list)
    unscored_ledger_domains: list[UnscoredDomain] = field(default_factory=list)
    coverage: list[DomainCoverage] = field(default_factory=list)
    bracket_coherence: list[BracketCoherence] = field(default_factory=list)
    producer_liveness: list[ProducerLiveness] = field(default_factory=list)
    degraded: bool = False
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "generated_at": self.generated_at,
            "series": [s.to_dict() for s in self.series],
            "unscored_ledger_domains": [u.to_dict() for u in self.unscored_ledger_domains],
            "coverage": [c.to_dict() for c in self.coverage],
            "bracket_coherence": [b.to_dict() for b in self.bracket_coherence],
            "producer_liveness": [p.to_dict() for p in self.producer_liveness],
            "degraded": self.degraded,
            "errors": list(self.errors),
        }


# ── SQL (read-only) ─────────────────────────────────────────────────────────

# Latest series point per (model_id, model_version, domain). DISTINCT ON +
# ORDER BY computed_at DESC keeps the most recently computed longitudinal point.
_LATEST_SERIES_SELECT = (
    "SELECT DISTINCT ON (model_id, model_version, domain) "
    "model_id, model_version, domain, metric_kind, n_observations, n_events, "
    "rank_ic, brier, rps, "
    "rank_ic_ci_low, rank_ic_ci_high, brier_ci_low, brier_ci_high, "
    "rps_ci_low, rps_ci_high, low_sample, computed_at "
    "FROM model_performance_series "
    "ORDER BY model_id, model_version, domain, computed_at DESC"
)

# Per-(model_id, model_version, domain) ledger health (production rows only).
# Grouped per-model — NOT per-domain — so it joins to the per-(model,version,
# domain) series row for the cardinality cross-check (the real #1133
# score-time-dedup regression guard: series n must not exceed the distinct
# settled predictions that actually exist). ``distinct_contracts`` is the
# binary/IC unit (one obs per held contract); ``distinct_events`` is the RPS unit
# (one obs per scalar-bracket EVENT, since many brackets share an event_ticker).
# The identity-gap (NULL model_id/version) check was REMOVED: those columns are
# NOT NULL by schema, so it was an always-zero placebo that read PASS forever and
# could never detect the real unmatched-settlement class (a settlement with NO
# open prediction row leaves NO ledger row — it lives only in daemon-memory
# counters, surfaced in a follow-up that persists them to PG).
_LEDGER_HEALTH_SELECT = (
    "SELECT model_id, model_version, domain, "
    "COUNT(*) AS total_rows, "
    "COUNT(*) FILTER (WHERE settled_at IS NOT NULL) AS settled_rows, "
    "COUNT(*) FILTER (WHERE settled_at IS NULL) AS open_rows, "
    "COUNT(DISTINCT contract_id) FILTER (WHERE settled_at IS NOT NULL) "
    "  AS distinct_contracts, "
    "COUNT(DISTINCT event_ticker) FILTER (WHERE settled_at IS NOT NULL "
    "  AND event_ticker IS NOT NULL) AS distinct_events "
    "FROM alpha_event_ledger "
    # Quarantined rows (lookahead-contaminated OR unresolvable_instrument, e.g.
    # the 2026-06-30 dup-flood's fictional event-level ids) are excluded from
    # ALL health accounting — mirroring the scoreboard readers. Without this,
    # permanently-unsettleable quarantined rows trip stale_open forever.
    "WHERE COALESCE(is_backtest, FALSE) = FALSE "
    "AND COALESCE(quarantined, FALSE) = FALSE "
    "GROUP BY model_id, model_version, domain"
)

# Per-(model_id, model_version, domain) COST-ACCOUNTING coverage + violations —
# the falsifiability repair for the gross-vs-net invariant (audit 2026-08-01, T8).
#
# The ledger's contract is ``realized_pnl_cents = gross_pnl_cents - cost_cents``
# with a NULL cost as the explicit "un-costed / gross" flag. Asking only "how many
# rows break that equation" is TAUTOLOGICAL while nothing produces a cost: the
# comparison's precondition (``cost_cents IS NOT NULL``) never holds, so it
# returns 0 on all 1,127,392 settled rows and the panel reads a green check that
# CANNOT go red. So this query returns the DENOMINATOR alongside the violations:
#
#   n_executed          settled rows that were actually traded (the cohort a fee
#                       could apply to) — forecast/reconciler/record_only settles
#                       are excluded (no position ⇒ no fee ⇒ NULL is correct), and
#                       ``gross_pnl_cents IS NOT NULL`` is required.
#   n_costed            of those, how many carry a cost at all.
#   n_cost_inconsistent of the COSTED subset, how many break realized = gross-cost.
#                       (A NULL ``realized_pnl_cents`` against a known cost counts
#                       as broken — ``IS DISTINCT FROM`` is NULL-safe on purpose.)
#   n_cost_negative     a fee is a DEBIT; a negative cost silently INFLATES net.
#
# Python then reports three DISTINCT states instead of collapsing them to "pass"
# (see ``evaluate_series_invariants`` check (g)). Reason literals are rendered
# from ``FORECAST_SETTLE_REASONS`` (module constants, no injection surface) rather
# than bound as params so the whole read stays a single no-parameter SELECT — a
# literal ``%`` (e.g. ``LIKE 'reconciler%'``) would break psycopg interpolation.
_COST_ACCOUNTING_SELECT = (
    "SELECT model_id, model_version, domain, "
    "COUNT(*) AS n_executed, "
    "COUNT(cost_cents) AS n_costed, "
    "COUNT(*) FILTER (WHERE cost_cents IS NOT NULL AND cost_cents < 0) "
    "  AS n_cost_negative, "
    "COUNT(*) FILTER (WHERE cost_cents IS NOT NULL "
    "  AND realized_pnl_cents IS DISTINCT FROM gross_pnl_cents - cost_cents) "
    "  AS n_cost_inconsistent "
    "FROM alpha_event_ledger "
    "WHERE COALESCE(is_backtest, FALSE) = FALSE "
    "AND COALESCE(quarantined, FALSE) = FALSE "
    "AND settled_at IS NOT NULL "
    "AND gross_pnl_cents IS NOT NULL "
    "AND COALESCE(record_only, FALSE) = FALSE "
    "AND COALESCE(settle_reason, '') NOT IN ("
    + ", ".join(f"'{r}'" for r in sorted(FORECAST_SETTLE_REASONS))
    + ") GROUP BY model_id, model_version, domain"
)

# Per-domain count of INCOMPLETE partitions: events with at least one settled
# AND at least one still-open leg — a partial scalar-bracket partition that the
# RPS completeness gate drops (and keeps dropping if a leg never resolves).
_INCOMPLETE_EVENTS_SELECT = (
    "SELECT domain, COUNT(*) AS n_incomplete_events FROM ( "
    "  SELECT domain, event_ticker "
    "  FROM alpha_event_ledger "
    "  WHERE COALESCE(is_backtest, FALSE) = FALSE AND event_ticker IS NOT NULL "
    "  AND COALESCE(quarantined, FALSE) = FALSE "
    # Weather ONLY (PR #2014): count the population the scoreboard's completeness
    # gate actually counts — it excludes the record_only observation rows (see
    # ``scoreboard._EVENT_PARTITION_SETTLED``); every crypto row is record_only.
    "  AND (domain <> 'weather' OR COALESCE(record_only, FALSE) = FALSE) "
    "  GROUP BY domain, event_ticker "
    "  HAVING COUNT(*) FILTER (WHERE settled_at IS NOT NULL) > 0 "
    "     AND COUNT(*) FILTER (WHERE settled_at IS NULL) > 0 "
    ") t GROUP BY domain"
)

# Scalar-bracket EMISSION coherence (ADR-021 #21). Domains whose per-event brackets
# form a mutually-exclusive PARTITION (Σ predicted_prob ≈ 1). Crypto today; weather
# scalar contracts could join. Outside this set the Σp≈1 invariant does NOT hold
# (binary domains: one deduped row per event; continuous: no partition), so they are
# not coherence-checked.
_BRACKET_PARTITION_DOMAINS: frozenset[str] = frozenset({"crypto"})
# An event's recorded bracket probabilities are COHERENT when their sum is within
# [low, high] of 1. band_probabilities allows ~1 ± isotonic slack, so the band is
# generous; the live defect (Σp up to ~21) blows past it by an order of magnitude.
_COHERENT_SUM_LOW = 0.80
_COHERENT_SUM_HIGH = 1.25

# Per (domain, event, MODEL) recorded-probability SUM over the brackets of one
# event, for partitions with >=2 recorded brackets. Read-only; the Python side
# aggregates per-domain + assigns status (so the tolerance stays out of SQL and the
# check is unit-testable with a fake row list).
# Dedup to ONE row per (event, MODEL, contract) at decision-time BEFORE summing the
# partition (2026-07-13): the crypto record-path re-emits every bracket each
# poll cycle (#1133 bloat), so a naive SUM(predicted_prob) GROUP BY event_ticker
# counted a 10-bracket partition ~6-80x over and reported Σp=17-806 for a
# partition that, deduped, sums to ~1.066 (coherent) — a false systemic-FAIL
# that reddened the whole measurement hero. The inner DISTINCT ON mirrors the
# scoring path's #1133 dedup (earliest predicted_at per contract).
# GROUP BY MODEL too (P0, 2026-07-13): a crypto event carries legs from MULTIPLE
# identities — production `directional`/`signal_ensemble` (crypto_v16b) AND the
# ADR-023 in-process `shadow_forecaster` (a distinct model_id) — all under one
# event_ticker. Summing across them builds a Frankenstein partition (model A's
# leg 1 + model B's leg 2) that can't sum to 1. The RPS scorer + the paired
# comparator BOTH key per (model_id, model_version); this groups the check on the
# SAME KEY they score (401/614 crypto events are multi-model; per-model grouping
# moved 338->462 partitions into the [0.80,1.25] band). NOTE the TOLERANCE still
# differs on purpose: this check is a coarse observe-only tripwire on the loose
# _COHERENT_SUM_LOW/HIGH band (catches gross Σp≈2-800 mixing / re-emission bloat),
# NOT the scorer's tight ε=0.01 partition-validity firewall
# (scoreboard_metrics.partition_sum_coherent). So a partition can read pass/warn
# HERE yet be DROPPED by the scorer — a coherence verdict is not a scoreability
# guarantee. HAVING >= 2 distinct brackets keeps a lone-leg event out.
_BRACKET_COHERENCE_SELECT = (
    "SELECT domain, event_ticker, model_id, model_version, "
    "SUM(predicted_prob) AS sum_p, COUNT(*) AS n_legs "
    "FROM ("
    "  SELECT DISTINCT ON (domain, event_ticker, model_id, model_version, contract_id) "
    "    domain, event_ticker, model_id, model_version, contract_id, predicted_prob "
    "  FROM alpha_event_ledger "
    "  WHERE COALESCE(is_backtest, FALSE) = FALSE AND event_ticker IS NOT NULL "
    # Excluding quarantined legs here is deliberate CONSISTENCY, not hiding:
    # the RPS scorer's readers also exclude quarantined rows, so the coherence
    # tripwire must judge the SAME partition view the scorer scores. A
    # quarantined leg's predicted_prob is untrustworthy by definition — summing
    # it would manufacture incoherence from known-bad data. (Today no crypto
    # rows are quarantined; this is forward-proofing.)
    "  AND COALESCE(quarantined, FALSE) = FALSE "
    "  AND contract_id IS NOT NULL AND predicted_prob IS NOT NULL "
    # prediction_id (NOT-NULL uuid) is the total-ordering tiebreaker: without it
    # two rows sharing (contract_id, predicted_at) let DISTINCT ON pick a
    # non-deterministic winner, making the coherence verdict flaky across planner
    # runs. NULL contract_ids are excluded above so they can't collapse into one
    # synthetic leg and distort the per-event Σp / n_legs.
    "  ORDER BY domain, event_ticker, model_id, model_version, contract_id, "
    "  predicted_at ASC, prediction_id ASC"
    ") d "
    "GROUP BY domain, event_ticker, model_id, model_version HAVING COUNT(*) >= 2"
)


def _build_bracket_coherence(rows: list[dict[str, Any]]) -> list[BracketCoherence]:
    """Aggregate per-event Σp rows into per-domain coherence verdicts (pure).

    Only ``_BRACKET_PARTITION_DOMAINS`` are judged. Status:
    ``info`` no partition events · ``pass`` all coherent · ``warn`` some incoherent ·
    ``fail`` systemic (a majority incoherent) — the live crypto defect lands here, a
    loud honest signal that its RPS series is computed on non-partition inputs.
    """
    by_domain: dict[str, list[float]] = {}
    for r in rows:
        dom = str(r.get("domain") or "").lower()
        if dom not in _BRACKET_PARTITION_DOMAINS:
            continue
        sp = r.get("sum_p")
        if sp is None:
            continue
        by_domain.setdefault(dom, []).append(float(sp))

    out: list[BracketCoherence] = []
    for dom in sorted(_BRACKET_PARTITION_DOMAINS):
        sums = by_domain.get(dom, [])
        n = len(sums)
        if n == 0:
            # No partition events recorded → no incoherence to report. PASS (not info)
            # so an absent crypto stream never degrades an otherwise-healthy rollup.
            out.append(
                BracketCoherence(dom, 0, 0, None, None, "pass", "no partition events recorded")
            )
            continue
        incoherent = [s for s in sums if s < _COHERENT_SUM_LOW or s > _COHERENT_SUM_HIGH]
        n_inc = len(incoherent)
        worst = max(sums, key=lambda s: abs(s - 1.0))
        mean_sp = sum(sums) / n
        if n_inc == 0:
            status = "pass"
            note = f"{n} partition events, all Σp∈[{_COHERENT_SUM_LOW},{_COHERENT_SUM_HIGH}]"
        else:
            frac = n_inc / n
            status = "fail" if frac > 0.5 else "warn"
            note = (
                f"{n_inc}/{n} events INCOHERENT: recorded bracket probs Σp∉"
                f"[{_COHERENT_SUM_LOW},{_COHERENT_SUM_HIGH}] (worst Σp={worst:.2f}, "
                f"mean={mean_sp:.2f}) — a partition must sum to ~1; these are not "
                f"calibrated YES-forecasts, so the {dom} event-RPS is untrustworthy "
                f"until the record-path emits a coherent ladder"
            )
        out.append(
            BracketCoherence(dom, n, n_inc, round(worst, 3), round(mean_sp, 3), status, note)
        )
    return out


# Per-(model_id, model_version, domain) STALE-OPEN counts for ONE domain
# (production rows only). ``aged_open`` is open rows whose ``predicted_at`` is
# older than the per-domain cutoff (passed as ``%s`` so the threshold stays in
# Python, NOT baked into SQL); ``oldest_open`` is the oldest open ``predicted_at``
# for the age message. Run ONCE PER DOMAIN with that domain's cutoff. Uses
# ``predicted_at`` (set at record time) NOT ``time_to_resolution_hours`` (NULL
# until settlement). Same group key as ``_LEDGER_HEALTH_SELECT`` so it joins the
# series row. (Param order: cutoff timestamp, then domain.)
#
# ``settled_at IS NULL`` is in the WHERE clause (not a per-aggregate FILTER) so
# PG restricts to the SMALL open subset BEFORE grouping — eligible for the
# ``(contract_id) WHERE settled_at IS NULL`` partial index — instead of scanning
# every historical settled row for the domain on each health read. Models with
# zero open rows simply don't return a group; the Python join defaults them to
# ``aged_open=0`` → PASS, so the optimization is behaviour-neutral.
_STALE_OPEN_SELECT = (
    "SELECT model_id, model_version, domain, "
    "COUNT(*) AS open_rows, "
    "COUNT(*) FILTER (WHERE predicted_at < %s) AS aged_open, "
    "MIN(predicted_at) AS oldest_open "
    "FROM alpha_event_ledger "
    "WHERE COALESCE(is_backtest, FALSE) = FALSE AND domain = %s AND settled_at IS NULL "
    "AND COALESCE(quarantined, FALSE) = FALSE "
    "GROUP BY model_id, model_version, domain"
)


def aged_open_predicate(domain: str, now: datetime) -> tuple[str, tuple[Any, ...]]:
    """SQL predicate (fragment, params) deciding whether an OPEN row is *aged*.

    The SINGLE source of truth for both the ``stale_open`` invariant and the M5
    settlement reconciler's discovery query (``learning/settlement_reconciler``)
    — class overrides included, so the reconciler acts on exactly the set this
    invariant pages about, and a future exclusion added here reaches both
    consumers (panel finding: two hand-maintained copies silently drift).

    Plain domains → ``"predicted_at < %s"`` with one cutoff param. Domains with
    ``STALE_OPEN_CLASS_OVERRIDES`` → a CASE expression: rows whose
    ``contract_id`` matches an override pattern age against that class's
    window; all other rows age against the domain window. Patterns are bound
    as parameters (never interpolated).
    """
    window_h = STALE_OPEN_THRESHOLD_HOURS.get(domain, DEFAULT_STALE_OPEN_THRESHOLD_HOURS)
    default_cutoff = now - timedelta(hours=window_h)
    overrides = STALE_OPEN_CLASS_OVERRIDES.get(domain, ())
    if not overrides:
        return "predicted_at < %s", (default_cutoff,)
    params: list[Any] = []
    case_parts: list[str] = []
    for pattern, hours in overrides:
        case_parts.append("WHEN contract_id LIKE %s THEN predicted_at < %s")
        params.extend([pattern, now - timedelta(hours=hours)])
    case_sql = "CASE " + " ".join(case_parts) + " ELSE predicted_at < %s END"
    params.append(default_cutoff)
    return case_sql, tuple(params)


def _stale_open_query(domain: str, now: datetime) -> tuple[str, tuple[Any, ...]]:
    """Build the stale-open query + params for one domain.

    Domains without class overrides get the static ``_STALE_OPEN_SELECT`` with a
    single domain-window cutoff; override domains get the CASE predicate from
    ``aged_open_predicate`` inlined into the aged-open FILTER.
    """
    predicate, pred_params = aged_open_predicate(domain, now)
    if predicate == "predicted_at < %s":
        return _STALE_OPEN_SELECT, (*pred_params, domain)
    sql = (
        "SELECT model_id, model_version, domain, "
        "COUNT(*) AS open_rows, "
        f"COUNT(*) FILTER (WHERE {predicate}) AS aged_open, "
        "MIN(predicted_at) AS oldest_open "
        "FROM alpha_event_ledger "
        "WHERE COALESCE(is_backtest, FALSE) = FALSE AND domain = %s AND settled_at IS NULL "
        "AND COALESCE(quarantined, FALSE) = FALSE "
        "GROUP BY model_id, model_version, domain"
    )
    return sql, (*pred_params, domain)


# ── Pure invariant evaluation (DB-free, unit-testable) ──────────────────────


def _metric_for_kind(row: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """(metric_value, ci_low, ci_high) for the row's authoritative metric_kind.

    * ``brier`` → Brier + its CI (binary domains; lower is better).
    * ``rps``   → mean per-event RPS + its CI (scalar-bracket; lower is better).
    * ``rank_ic`` → rank IC + its CI (equities cross-section / binary IC).
    Unknown kinds fall back to (None, None, None) so a new metric never crashes.
    """
    kind = row.get("metric_kind")
    if kind == "brier":
        return row.get("brier"), row.get("brier_ci_low"), row.get("brier_ci_high")
    if kind == "rps":
        return row.get("rps"), row.get("rps_ci_low"), row.get("rps_ci_high")
    if kind == "rank_ic":
        return row.get("rank_ic"), row.get("rank_ic_ci_low"), row.get("rank_ic_ci_high")
    return None, None, None


def _n_for_kind(row: dict[str, Any]) -> int | None:
    """The honest observation count for the row. For ``rps`` the RPS denominator
    is EVENTS (``n_events``), not bracket rows; everything else uses
    ``n_observations``."""
    if row.get("metric_kind") == "rps":
        n = row.get("n_events")
        if n is not None:
            return int(n)
    n = row.get("n_observations")
    return int(n) if n is not None else None


def _staleness_hours(computed_at: Any, now: datetime) -> float | None:
    """Age of ``computed_at`` in hours; None if absent/unparseable."""
    if not isinstance(computed_at, datetime):
        return None
    ts = computed_at if computed_at.tzinfo else computed_at.replace(tzinfo=UTC)
    return max(0.0, (now - ts).total_seconds() / 3600.0)


def evaluate_series_invariants(
    *,
    domain: str,
    n: int | None,
    low_sample: bool | None,
    staleness_hours: float | None,
    settled_rows: int,
    open_rows: int,
    total_rows: int,
    distinct_contracts: int,
    expected_distinct: int | None,
    cardinality_unit: str,
    n_incomplete_events: int,
    aged_open: int = 0,
    oldest_open_age_hours: float | None = None,
    n_executed_settled: int = 0,
    n_costed: int = 0,
    n_cost_inconsistent: int = 0,
    n_cost_negative: int = 0,
) -> tuple[list[InvariantCheck], float | None]:
    """Run the ADR-021 measurement invariants over one series + its per-model
    ledger counters. ``expected_distinct`` is the ledger's distinct settled-unit
    count to cross-check the series ``n`` against (distinct contracts for
    binary/IC, distinct events for RPS); ``cardinality_unit`` is its label.
    ``aged_open`` is the count of open ledger rows whose ``predicted_at`` is older
    than the domain's resolution window (never-settled predictions);
    ``oldest_open_age_hours`` is the age of the oldest such row, for the message.
    ``n_executed_settled`` / ``n_costed`` / ``n_cost_inconsistent`` /
    ``n_cost_negative`` are the cost-accounting counters from
    ``_COST_ACCOUNTING_SELECT`` (see check (g)).
    Returns ``(checks, reemission_ratio)``. Pure, never raises.
    """
    checks: list[InvariantCheck] = []

    # (a) Re-emission — INFORMATIONAL. Post-#1133 the score-time dedup makes the
    # series n ≈ distinct contracts, but the ledger keeps every re-emitted row;
    # a high ledger ratio is bloat to be aware of, not a defect.
    reemission_ratio: float | None = None
    if distinct_contracts > 0:
        reemission_ratio = settled_rows / distinct_contracts
        if reemission_ratio >= REEMISSION_RATIO_WARN:
            checks.append(
                InvariantCheck(
                    "reemission",
                    "warn",
                    f"ledger has {reemission_ratio:.1f}x re-emitted settled rows per "
                    f"contract ({settled_rows} rows / {distinct_contracts} contracts) — "
                    "informational; the scoreboard dedups to one prediction per contract "
                    "(#1133), so a series n that tracks this ratio would mean the dedup "
                    "regressed.",
                )
            )
        else:
            checks.append(
                InvariantCheck(
                    "reemission",
                    "pass",
                    f"{settled_rows} settled rows / {distinct_contracts} contracts "
                    f"(ratio {reemission_ratio:.2f}) — no ledger bloat.",
                )
            )
    else:
        checks.append(
            InvariantCheck(
                "reemission",
                "pass",
                "no settled contracts yet — re-emission ratio not applicable.",
            )
        )

    # (b) Cardinality cross-check — the real #1133 score-time-dedup regression
    # guard (replaces the always-zero NULL-identity placebo). The windowed series
    # n is a SUBSET of the all-time distinct settled predictions in the ledger, so
    # n > distinct is impossible unless the dedup regressed (re-emissions counted
    # as independent observations again). A tiny slack absorbs a settle-vs-read
    # race. The reverse (n far below distinct) is window-confounded → not checked.
    if n is not None and expected_distinct is not None:
        if n > expected_distinct + CARDINALITY_EXCESS_SLACK:
            checks.append(
                InvariantCheck(
                    "cardinality",
                    "fail",
                    f"series n={n} EXCEEDS the {expected_distinct} distinct settled "
                    f"{cardinality_unit} in the ledger — the score-time dedup (#1133) "
                    "regressed; re-emissions are being scored as independent observations.",
                )
            )
        else:
            checks.append(
                InvariantCheck(
                    "cardinality",
                    "pass",
                    f"series n={n} <= {expected_distinct} distinct settled "
                    f"{cardinality_unit} (one obs per prediction; dedup intact).",
                )
            )
    else:
        checks.append(
            InvariantCheck(
                "cardinality",
                "info",
                "series n is not cross-checkable against ledger settled-prediction "
                "counts here — either a non-ledger-backed series family "
                "(composite_rank_ic / strategy-PnL, scored outside alpha_event_ledger) "
                "or no settled predictions in the ledger yet.",
            )
        )

    # (c) Accounting — FAIL on a broken open/settled partition or negative counts.
    if settled_rows < 0 or open_rows < 0 or total_rows < 0:
        checks.append(
            InvariantCheck(
                "accounting",
                "fail",
                f"negative ledger count(s): settled={settled_rows} open={open_rows} "
                f"total={total_rows}.",
            )
        )
    elif settled_rows + open_rows != total_rows:
        checks.append(
            InvariantCheck(
                "accounting",
                "fail",
                f"settled ({settled_rows}) + open ({open_rows}) != total ({total_rows}) — "
                "orphaned/uncounted ledger rows.",
            )
        )
    else:
        checks.append(
            InvariantCheck(
                "accounting",
                "pass",
                f"settled ({settled_rows}) + open ({open_rows}) = total ({total_rows}).",
            )
        )

    # (g) Cost accounting (gross-vs-net) — the FALSIFIABILITY repair.
    #
    # The ledger promises ``realized_pnl_cents = gross_pnl_cents - cost_cents``,
    # with a NULL cost the explicit "un-costed / gross" flag ("never trust gross
    # as net" — alpha_event_ledger §"Gross vs net"). Asking ONLY "how many rows
    # break that equation" is a tautology while no producer writes a cost: the
    # comparison's precondition never holds, so it answers 0 on 1.1M rows and
    # reads PASS forever — an instrument that cannot go red (audit 2026-08-01,
    # theme T8). Three states are therefore reported SEPARATELY:
    #
    #   (a) costed + consistent            → pass  (the invariant ran and held)
    #   (b) costed + INCONSISTENT/negative → fail  (the invariant ran and BROKE)
    #   (c) cost absent or partial         → warn  (the invariant DID NOT RUN)
    #       …and with no traded rows at all → info (nothing to cost; N/A)
    #
    # (c) is deliberately NOT ``pass``: reporting an un-run check as green is
    # exactly the defect. Rows settled before a cost producer existed keep
    # ``cost_cents IS NULL`` permanently and are never back-filled with a
    # computed fee — a retro-fee would fabricate a charge the venue never made,
    # so this check DISCLOSES the un-costed history rather than papering it over.
    if n_executed_settled <= 0:
        checks.append(
            InvariantCheck(
                "cost_accounting",
                "info",
                "no executed (traded) settled rows for this series — there is no fee "
                "to measure, so the gross-vs-net invariant (realized = gross - cost) "
                "is NOT APPLICABLE. It was not asserted; this is not a pass.",
            )
        )
    elif n_cost_inconsistent > 0 or n_cost_negative > 0:
        parts: list[str] = []
        if n_cost_inconsistent > 0:
            parts.append(
                f"{n_cost_inconsistent} of {n_costed} costed row(s) break "
                "realized_pnl_cents = gross_pnl_cents - cost_cents"
            )
        if n_cost_negative > 0:
            parts.append(
                f"{n_cost_negative} row(s) carry a NEGATIVE cost_cents (a fee is a "
                "debit; a negative cost inflates net P&L)"
            )
        checks.append(
            InvariantCheck(
                "cost_accounting",
                "fail",
                "; ".join(parts) + " — the net P&L on these rows is wrong, so every downstream "
                "net-return metric (realized_return_after_costs) computed from them "
                "is wrong.",
            )
        )
    elif n_costed <= 0:
        checks.append(
            InvariantCheck(
                "cost_accounting",
                "warn",
                f"{n_executed_settled} executed settled row(s), 0 carry cost_cents — "
                "realized_pnl_cents IS gross by construction and the gross-vs-net "
                "invariant is VACUOUS (0 violations because its precondition "
                "'cost_cents IS NOT NULL' never holds, NOT because the accounting is "
                "correct). Net-of-cost metrics are NULL for this series. Historical "
                "rows stay NULL by design — they are never back-filled with a "
                "computed fee.",
            )
        )
    elif n_costed < n_executed_settled:
        checks.append(
            InvariantCheck(
                "cost_accounting",
                "warn",
                f"only {n_costed} of {n_executed_settled} executed settled row(s) carry "
                "cost_cents — the net-return metric is averaged over a NON-RANDOM "
                "subset while the rest stay gross; the invariant holds on the costed "
                "part but says nothing about the remainder.",
            )
        )
    else:
        checks.append(
            InvariantCheck(
                "cost_accounting",
                "pass",
                f"all {n_executed_settled} executed settled row(s) are costed and "
                "realized_pnl_cents = gross_pnl_cents - cost_cents holds on every one "
                "— the gross-vs-net invariant ran and held.",
            )
        )

    # (d) Freshness — WARN if the series stopped advancing past the domain cadence.
    cadence = DOMAIN_STALENESS_WARN_HOURS.get(domain, DEFAULT_STALENESS_WARN_HOURS)
    if staleness_hours is None:
        checks.append(
            InvariantCheck("freshness", "info", "no series point computed yet (no timestamp).")
        )
    elif staleness_hours > cadence:
        checks.append(
            InvariantCheck(
                "freshness",
                "warn",
                f"latest series point is {staleness_hours / 24:.1f}d old "
                f"(> {cadence / 24:.0f}d {domain} cadence) — settlement stream may be "
                "starved.",
            )
        )
    else:
        checks.append(
            InvariantCheck(
                "freshness",
                "pass",
                f"latest series point {staleness_hours / 24:.1f}d old "
                f"(<= {cadence / 24:.0f}d cadence).",
            )
        )

    # (e) Maturity — INFORMATIONAL. A low-n / low_sample series is not yet
    # trustworthy; this is the honest "not enough data yet" signal, never a WARN.
    if low_sample:
        checks.append(
            InvariantCheck(
                "maturity",
                "info",
                f"low_sample flag set (n={n}) — CI suppressed/underpowered; series not "
                "yet trustworthy.",
            )
        )
    elif n is None or n < MIN_OBSERVATIONS_TRUSTWORTHY:
        checks.append(
            InvariantCheck(
                "maturity",
                "info",
                f"n={n} below the trustworthy floor ({MIN_OBSERVATIONS_TRUSTWORTHY}) — "
                "data still maturing.",
            )
        )
    else:
        checks.append(
            InvariantCheck(
                "maturity",
                "pass",
                f"n={n} >= {MIN_OBSERVATIONS_TRUSTWORTHY} — sufficient sample.",
            )
        )

    # (f) Stale-open — open predictions whose event has resolved but whose
    # settlement never arrived: they age OPEN forever and are NEVER scored (the
    # other side of the unmatched-settlement gap). aged_open==0 → PASS; >0 → WARN
    # (some never settled — possible benign voids or a settlement-stream drop); a
    # large count/rate → FAIL (unambiguous stream drop). Honest, not alarmist: a
    # single stale row stays WARN (could be a benign void), never FAIL.
    window_h = STALE_OPEN_THRESHOLD_HOURS.get(domain, DEFAULT_STALE_OPEN_THRESHOLD_HOURS)
    window_d = window_h / 24
    # Class-override domains age some contract classes on their OWN window
    # (e.g. NFL season futures) — flag it so the message doesn't overclaim.
    class_note = " (class overrides apply)" if domain in STALE_OPEN_CLASS_OVERRIDES else ""
    if aged_open <= 0:
        checks.append(
            InvariantCheck(
                "stale_open",
                "pass",
                f"no open prediction has aged past the {window_d:.0f}d {domain} "
                f"resolution window{class_note} — settlements arriving on time.",
            )
        )
    else:
        oldest_txt = (
            f"oldest {oldest_open_age_hours / 24:.1f}d"
            if oldest_open_age_hours is not None
            else "oldest age unknown"
        )
        over_count = aged_open > STALE_OPEN_FAIL_COUNT
        # RATE rule only applies once the series has a meaningful denominator —
        # below MIN_SETTLED_FOR_RATE, a single benign void can't trip a FAIL.
        over_rate = (
            settled_rows >= MIN_SETTLED_FOR_RATE
            and aged_open > STALE_OPEN_FAIL_FRACTION * settled_rows
        )
        if over_count or over_rate:
            checks.append(
                InvariantCheck(
                    "stale_open",
                    "fail",
                    f"{aged_open} open prediction(s) aged past the {window_d:.0f}d {domain} "
                    f"resolution window{class_note} ({oldest_txt}) and never settled — a "
                    f"settlement-stream drop; these predictions are permanently un-scored "
                    f"(> {STALE_OPEN_FAIL_COUNT} rows or "
                    f"> {STALE_OPEN_FAIL_FRACTION:.0%} of {settled_rows} settled).",
                )
            )
        else:
            checks.append(
                InvariantCheck(
                    "stale_open",
                    "warn",
                    f"{aged_open} open prediction(s) aged past the {window_d:.0f}d {domain} "
                    f"resolution window{class_note} ({oldest_txt}) and never settled — "
                    "possible benign voids or a settlement-stream drop; these predictions "
                    "are un-scored.",
                )
            )

    # Incomplete-partition note for scalar-bracket domains (void/expire
    # exclusion). INFO — a non-random exclusion to watch, surfaced not hidden.
    if domain in SCALAR_BRACKET_DOMAINS and n_incomplete_events > 0:
        checks.append(
            InvariantCheck(
                "incomplete_partitions",
                "info",
                f"{n_incomplete_events} partial partition(s) (some-but-not-all legs "
                "settled) — excluded from RPS until complete; a never-settling leg "
                "excludes its event perpetually (void-exclusion bias).",
            )
        )

    return checks, reemission_ratio


def _minus_business_days(d: date, n: int) -> date:
    """The date ``n`` business days before ``d`` (weekends skipped).

    Deliberately duplicated from ``incident_digest`` rather than imported: that
    module pulls ``sibyl.db`` at import time. The drift risk here is the WINDOW,
    not the arithmetic, and the window is pinned by test.
    """
    while n > 0:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def evaluate_producer_liveness(
    *,
    producer: str,
    nav_points: list[tuple[str, int]],
    orders_in_window: int | None,
    window_start: date,
    window_end: date,
) -> ProducerLiveness:
    """Judge one producer's liveness from its NAV history + its order count.

    ``nav_points`` is ``(ISO date, nav_cents)``; unparseable entries are dropped
    (fail-soft). Order of judgement is fail-closed first — a producer is only
    condemned when BOTH signals are measured AND both are zero:

    1. no parseable NAV history ⇒ ``info``. Zero rows is a writer/schema defect,
       not evidence of a flat mark; defaulting the delta to 0 here would
       fabricate a death.
    2. mark MOVED ⇒ ``pass``. A non-zero delta requires an in-window point that
       differs from the pre-window baseline, so it is positive proof the writer
       ran and the position marked — sufficient on its own.
    3. mark flat + order count unmeasurable ⇒ ``info``. Half the evidence can
       neither condemn a producer nor clear it.
    4. mark flat + zero orders ⇒ ``warn`` (the FLAG).
    """
    parsed: list[tuple[date, int]] = []
    for raw_date, raw_nav in nav_points:
        try:
            parsed.append((date.fromisoformat(str(raw_date)), int(raw_nav)))
        except (TypeError, ValueError):
            continue
    parsed.sort()
    ws = window_start.isoformat()

    # A history dated past ``window_end`` is not a series liveness can be read
    # from: one such row manufactures a huge mark-delta and reads as vigorous
    # life on a producer that has not moved. Dropping the rows silently would
    # then flag it — also a claim the data cannot support — so an impossible
    # date makes the producer UNMEASURABLE rather than dead or alive.
    future = [d for d, _ in parsed if d > window_end]
    if future:
        return ProducerLiveness(
            producer=producer,
            nav_points_in_window=0,
            nav_delta_cents=None,
            orders_in_window=orders_in_window,
            last_nav_date=parsed[-1][0].isoformat(),
            window_start=ws,
            status="info",
            note=(
                f"{len(future)} NAV point(s) dated after {window_end.isoformat()} "
                f"(latest {future[-1].isoformat()}) — liveness NOT evaluated; a history "
                "with impossible dates can attest neither life nor death"
            ),
        )

    if not parsed:
        return ProducerLiveness(
            producer=producer,
            nav_points_in_window=0,
            nav_delta_cents=None,
            orders_in_window=orders_in_window,
            last_nav_date=None,
            window_start=ws,
            status="info",
            note=(
                "no parseable NAV history — liveness NOT evaluated (a writer/schema "
                "defect is not evidence of a flat mark)"
            ),
        )

    # Baseline = the last PRE-window point, so a single in-window point that DID
    # move against its predecessor is not misread as flat (an off-by-one here
    # would flag a producer that just moved).
    window_navs = [nav for d, nav in parsed if d > window_start]
    baseline = [nav for d, nav in parsed if d <= window_start][-1:]
    values = baseline + window_navs
    nav_delta_cents = max(values) - min(values)
    last_nav_date = parsed[-1][0].isoformat()
    measured = (
        f"{len(window_navs)} NAV point(s) since {ws}, {nav_delta_cents} cents mark-delta, "
        f"{orders_in_window if orders_in_window is not None else 'unmeasurable'} order(s)"
    )

    if nav_delta_cents != 0:
        status, note = "pass", f"producing — {measured}"
    elif orders_in_window is None:
        status, note = (
            "info",
            f"mark flat and the order count is UNMEASURABLE (trade log unreadable) — {measured}; "
            "half the evidence can neither condemn nor clear this producer",
        )
    elif orders_in_window == 0:
        status = "warn"
        if not window_navs:
            note = (
                f"no NAV point appended since {ws} and 0 order(s) in that window — the WRITER "
                f"may be dead (unit/timer), not just the strategy; last point {last_nav_date}. "
                "FLAG only: a reboot mimics producer death, so the ruling stays human"
            )
        elif len({nav for _, nav in parsed}) == 1:
            # NEVER moved, across its ENTIRE history — seeded but never traded.
            # That is a deployment state, not a producer death: rows are still
            # appending, so the writer is demonstrably alive. Measured on the
            # first live run (gmk, 2026-08-16): 8 of 11 arms sat at exactly the
            # capital base with a lifetime range of 0. Calling those dead makes
            # 8 of 11 rows false alarms, and a fleet-wide false alarm gets muted
            # — after which a REAL death stops moving the headline too. Checked
            # AFTER the no-row case above, so a stopped writer still warns.
            status = "info"
            # Deliberately hedged: "no movement is RECORDED", not "never traded".
            # `_nav_points` drops unparseable rows, and if a dropped row held the
            # only movement this reads as never-started on a genuinely dead arm.
            # Worse, the evidence does not survive to be re-checked —
            # `returns_writer.append_nav_point` rewrites the whole file from the
            # rows it could parse, so the corrupt line is gone after the next
            # daily write. The verdict (info, un-attested) is right either way;
            # only the claim needed narrowing.
            note = (
                f"no movement RECORDED since inception — {measured}; all {len(parsed)} parsed "
                f"point(s) are {parsed[0][1]} cents, consistent with an arm seeded but never "
                "traded. Liveness NOT attested: there is nothing yet to attest (note that "
                "unparseable rows are dropped, so absence of movement in the file is not "
                "proof of absence of trading)"
            )
        else:
            note = (
                f"marking but DEAD — {measured}; the series keeps accruing 0.0 returns while "
                "nothing moves and nothing trades. FLAG only: a reboot mimics producer death, "
                "so the ruling stays human"
            )
    else:
        status, note = "pass", f"trading — {measured}"

    return ProducerLiveness(
        producer=producer,
        nav_points_in_window=len(window_navs),
        nav_delta_cents=nav_delta_cents,
        orders_in_window=orders_in_window,
        last_nav_date=last_nav_date,
        window_start=ws,
        status=status,
        note=note,
    )


# ── Cross-process signal-settle skip counters (checkpoint sidecar read) ─────


def collect_signal_settle_skips(project_root: Path) -> dict[str, Any]:
    """Per-book signal-settlement sweep skip counters, read cross-process.

    ``LiveTrader._settle_signal_forecasts`` counts every skipped sweep per
    reason in an in-process dict (``_signal_settle_skips``) — invisible outside
    the trader process. The trader piggybacks that dict onto its paper-state
    checkpoint (``PnLTracker.save_checkpoint``'s ``signal_settle_skips`` block —
    the SAME file the dashboard already reads for NAV/kill-switch state), and
    this reads the counters back so a book whose sweep silently starves
    (``no_settler_or_bus``, empty domain set, …) is visible on the
    measurement-health panel.

    Read-only + fail-soft: no DB, unreadable/corrupt files are skipped, and a
    checkpoint written before the counter shipped simply lacks the key.
    """
    books: list[dict[str, Any]] = []
    by_reason: dict[str, int] = {}
    total = 0
    data_dir = Path(project_root) / "data"
    try:
        # Both checkpoint stem conventions: paper_state_<label>.json (crypto
        # versions, weather_v2) and paper_<domain>_state.json (sports, futures,
        # equities cohorts).
        candidates = sorted(
            set(data_dir.glob("paper_state_*.json")) | set(data_dir.glob("paper_*_state.json"))
        )
    except OSError:
        candidates = []
    for f in candidates:
        try:
            raw = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        skips = raw.get("signal_settle_skips") if isinstance(raw, dict) else None
        if not isinstance(skips, dict):
            continue
        clean: dict[str, int] = {}
        for reason, n in skips.items():
            try:
                clean[str(reason)] = int(n)
            except (TypeError, ValueError):
                continue
        if not clean:
            continue
        books.append({"file": f.name, "skips": clean})
        for reason, n in clean.items():
            by_reason[reason] = by_reason.get(reason, 0) + n
            total += n
    return {"books": books, "by_reason": by_reason, "total": total}


# ── Producer liveness (sleeve NAV history + trade log read) ─────────────────


def _default_data_dir() -> Path:
    """``$SIBYL_DATA_DIR`` → ``<repo>/data``, the precedence the rest of
    ``monitoring/`` uses (``alert_manager``, ``recommendations``, ``llm_tools``).

    Resolved lazily on every call so an env change after import is honoured.
    """
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    return Path(env) if env else _REPO_ROOT / "data"


def _orders_in_window_by_strategy(
    trade_log: Path, window_start: date, window_end: date
) -> dict[str, int] | None:
    """Per-STRATEGY order counts after ``window_start``; ``None`` if unreadable.

    Per-strategy, not per-file: the digest's clock derives one fleet-wide
    boolean from this file's mtime, under which a single arm still trading makes
    every OTHER arm unflaggable no matter how long it has been dead. Every entry
    counts regardless of ``status`` — an order that ERRORED still proves the
    producer tried to trade, which is the liveness question.

    A missing log is a definitive zero (nothing was ever written); an
    unreadable one is ``None`` (unknown), because a read failure must not be
    laundered into evidence of silence.
    """
    if not trade_log.exists():
        return {}
    counts: dict[str, int] = {}
    try:
        with trade_log.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                strategy = row.get("strategy")
                try:
                    stamped = datetime.fromisoformat(str(row.get("timestamp"))).date()
                except (TypeError, ValueError):
                    continue
                # Bounded at BOTH ends. An open-ended window lets one future-dated
                # row (clock skew, bad backfill) count as in-window activity and
                # clear a producer that has not traded in months.
                if not isinstance(strategy, str) or not (window_start < stamped <= window_end):
                    continue
                counts[strategy] = counts.get(strategy, 0) + 1
    except (OSError, UnicodeDecodeError):
        return None
    return counts


def _nav_points(history: Path) -> list[tuple[str, int]]:
    """``(date, nav_cents)`` rows from one sleeve history; corrupt lines dropped."""
    points: list[tuple[str, int]] = []
    try:
        text = history.read_text()
    except (OSError, UnicodeDecodeError):
        return points
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            points.append((str(row["date"]), int(row["nav_cents"])))
        except (ValueError, TypeError, KeyError):
            continue
    return points


def collect_producer_liveness(
    data_dir: Path, *, now: datetime | None = None
) -> list[ProducerLiveness]:
    """Liveness for every options-sleeve producer under ``<data_dir>/sleeves``.

    READ-ONLY and fail-soft: an unreadable history degrades that one producer,
    never the report, and nothing under ``data/sleeves/`` is written, repaired or
    rotated here.

    Always returns at least one row. "No producers found" is an UN-RUN check, not
    a pass — returning ``[]`` would let the panel go green while attesting a
    liveness it never measured, which is the defect this check exists to close.
    """
    as_of = now or datetime.now(UTC)
    window_start = _minus_business_days(as_of.date(), DEAD_PRODUCER_WINDOW_BDAYS)
    sleeves_dir = Path(data_dir) / _SLEEVES_SUBDIR
    try:
        histories = sorted(sleeves_dir.glob("history_*.jsonl"))
    except OSError:
        histories = []

    if not histories:
        missing = not sleeves_dir.is_dir()
        return [
            ProducerLiveness(
                producer="(none)",
                nav_points_in_window=0,
                nav_delta_cents=None,
                orders_in_window=None,
                last_nav_date=None,
                window_start=window_start.isoformat(),
                status="info",
                note=(
                    f"no history_*.jsonl under {sleeves_dir} "
                    f"({'directory absent' if missing else 'directory empty'}) — this report "
                    "does NOT attest producer liveness"
                ),
            )
        ]

    orders = _orders_in_window_by_strategy(
        Path(data_dir) / _OPTIONS_TRADE_LOG_NAME, window_start, as_of.date()
    )
    out: list[ProducerLiveness] = []
    for h in histories:
        producer = h.stem.removeprefix("history_")
        out.append(
            evaluate_producer_liveness(
                producer=producer,
                nav_points=_nav_points(h),
                # This producer's OWN orders. Under a fleet-wide order signal a
                # single arm still trading would make every other arm unflaggable
                # for as long as it kept trading.
                orders_in_window=None if orders is None else orders.get(producer, 0),
                window_start=window_start,
                window_end=as_of.date(),
            )
        )
    return out


# ── DB-backed report (fail-soft I/O wrapper) ────────────────────────────────


def _get_db() -> _DbLike | None:
    """Lazily resolve the shared pool; None if unavailable (fail-soft)."""
    try:
        from sibyl.db import get_db

        return get_db()
    except Exception:  # noqa: BLE001 — observe-only; degrade rather than raise
        logger.debug("measurement_health: no DB available", exc_info=True)
        return None


def measurement_health(
    db: _DbLike | None = None, *, project_root: Path | None = None
) -> MeasurementHealthReport:
    """Build the observe-only measurement-health report. Fail-soft: a missing DB
    or any query error degrades to a partial report with an ``errors`` note and
    ``degraded=True`` — this function NEVER raises and NEVER mutates anything.

    ``project_root`` overrides where the producer-liveness section looks for
    ``data/sleeves``; the DEFAULT (``$SIBYL_DATA_DIR`` → ``<repo>/data``) is what
    makes that section actually RUN, since the production caller passes no
    arguments. A liveness check reachable only via a kwarg nobody passes is the
    RCA #4 defect rebuilt one refactor later.
    """
    now = datetime.now(UTC)
    generated_at = now.isoformat()
    errors: list[str] = []

    # Filesystem-derived and therefore INDEPENDENT of PG — computed before the
    # DB gate so a database outage cannot blind the liveness attestation.
    data_dir = Path(project_root) / "data" if project_root is not None else _default_data_dir()
    liveness: list[ProducerLiveness] = []
    try:
        liveness = collect_producer_liveness(data_dir, now=now)
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("measurement_health: producer-liveness read failed: %s", exc)
        errors.append(f"producer-liveness read failed: {exc}")
        # An empty list contributes NO status to ``_worst``, so a raise here would
        # let the headline read pass while attesting a liveness never evaluated —
        # the collector's own "no producers found is not a pass" invariant, which
        # it enforces internally, has to survive its own failure too. ``errors``
        # and ``degraded`` carry the truth but the headline is what gets read.
        unread_window = _minus_business_days(now.date(), DEAD_PRODUCER_WINDOW_BDAYS)
        liveness = [
            ProducerLiveness(
                producer="(unreadable)",
                nav_points_in_window=0,
                nav_delta_cents=None,
                orders_in_window=None,
                last_nav_date=None,
                window_start=unread_window.isoformat(),
                status="info",
                note=(
                    f"producer-liveness read FAILED ({exc}) — this report does NOT "
                    "attest producer liveness"
                ),
            )
        ]

    if db is None:
        db = _get_db()
    if db is None:
        errors.append("database unavailable — no measurement-health report")
        return MeasurementHealthReport(
            status=_worst(["info", *(p.status for p in liveness)]),
            generated_at=generated_at,
            producer_liveness=liveness,
            degraded=True,
            errors=errors,
        )

    # 1. Latest series point per (model, version, domain).
    series_rows: list[dict[str, Any]] = []
    try:
        series_rows = db.fetch_all_dicts(_LATEST_SERIES_SELECT, ())
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("measurement_health: series read failed: %s", exc)
        errors.append(f"series read failed: {exc}")

    # 2. Per-(model, version, domain) ledger health (keyed to join the series).
    ledger_by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    try:
        for row in db.fetch_all_dicts(_LEDGER_HEALTH_SELECT, ()):
            mid, mver, dom = row.get("model_id"), row.get("model_version"), row.get("domain")
            if mid is not None and mver is not None and dom is not None:
                ledger_by_key[(str(mid), int(mver), str(dom))] = row
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("measurement_health: ledger-health read failed: %s", exc)
        errors.append(f"ledger-health read failed: {exc}")

    # 2b. Per-(model, version, domain) COST-ACCOUNTING coverage + violations, so
    #     the gross-vs-net invariant can report "ran and held" / "ran and broke" /
    #     "could not run" instead of a vacuous green. Same group key as the ledger
    #     health read, so it joins the series row.
    cost_by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    try:
        for row in db.fetch_all_dicts(_COST_ACCOUNTING_SELECT, ()):
            mid, mver, dom = row.get("model_id"), row.get("model_version"), row.get("domain")
            if mid is not None and mver is not None and dom is not None:
                cost_by_key[(str(mid), int(mver), str(dom))] = row
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("measurement_health: cost-accounting read failed: %s", exc)
        errors.append(f"cost-accounting read failed: {exc}")

    # 3. Per-domain incomplete-partition counts.
    incomplete_by_domain: dict[str, int] = {}
    try:
        for row in db.fetch_all_dicts(_INCOMPLETE_EVENTS_SELECT, ()):
            dom = row.get("domain")
            if dom is not None:
                incomplete_by_domain[str(dom)] = int(row.get("n_incomplete_events") or 0)
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("measurement_health: incomplete-events read failed: %s", exc)
        errors.append(f"incomplete-events read failed: {exc}")

    # 4. Per-(model, version, domain) STALE-OPEN: open ledger rows whose event has
    #    almost certainly resolved (predicted_at older than the domain's window)
    #    but whose settlement never arrived — they age OPEN forever and are never
    #    scored. ONE grouped query per domain (the cutoff is per-domain), keyed to
    #    join the series row. Domains derive from the ledger-health rollup.
    stale_by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    for dom in {d for (_mid, _mver, d) in ledger_by_key}:
        stale_sql, stale_params = _stale_open_query(dom, now)
        try:
            for row in db.fetch_all_dicts(stale_sql, stale_params):
                mid, mver, rdom = (
                    row.get("model_id"),
                    row.get("model_version"),
                    row.get("domain"),
                )
                if mid is not None and mver is not None and rdom is not None:
                    stale_by_key[(str(mid), int(mver), str(rdom))] = row
        except Exception as exc:  # noqa: BLE001 — degrade, never raise
            logger.warning("measurement_health: stale-open read failed (%s): %s", dom, exc)
            errors.append(f"stale-open read failed ({dom}): {exc}")

    series: list[SeriesHealth] = []
    statuses: list[str] = []
    scored_keys: set[tuple[str, int, str]] = set()

    for row in series_rows:
        try:
            mid = str(row.get("model_id") or "?")
            mver = int(row.get("model_version") or 0)
            dom = str(row.get("domain") or "")
            key = (mid, mver, dom)
            scored_keys.add(key)
            ledger = ledger_by_key.get(key, {})
            settled_rows = int(ledger.get("settled_rows") or 0)
            open_rows = int(ledger.get("open_rows") or 0)
            total_rows = int(ledger.get("total_rows") or 0)
            distinct_contracts = int(ledger.get("distinct_contracts") or 0)
            distinct_events = int(ledger.get("distinct_events") or 0)
            n_incomplete = incomplete_by_domain.get(dom, 0)
            stale = stale_by_key.get(key, {})
            aged_open = int(stale.get("aged_open") or 0)
            oldest_open_age_hours = _staleness_hours(stale.get("oldest_open"), now)
            cost = cost_by_key.get(key, {})
            n_executed_settled = int(cost.get("n_executed") or 0)
            n_costed = int(cost.get("n_costed") or 0)
            n_cost_inconsistent = int(cost.get("n_cost_inconsistent") or 0)
            n_cost_negative = int(cost.get("n_cost_negative") or 0)

            metric_value, ci_low, ci_high = _metric_for_kind(row)
            n = _n_for_kind(row)
            staleness = _staleness_hours(row.get("computed_at"), now)
            # Cardinality unit routing (2026-07-13): the ledger cross-check only
            # applies to LEDGER-BACKED series (see _LEDGER_BACKED_METRIC_KINDS).
            # RPS/CRPS score one obs per EVENT (many legs share an event_ticker);
            # binary/IC (brier) one obs per CONTRACT. A non-ledger-backed kind
            # (composite_rank_ic, psr, …) gets expected_distinct=None so the
            # cardinality check is INFO/N-A instead of a spurious FAIL — the
            # ledger holds zero rows for those series by construction.
            _mk = row.get("metric_kind")
            if _mk not in _LEDGER_BACKED_METRIC_KINDS:
                # composite_rank_ic, psr, expectancy, … — no ledger to cross-check.
                expected_distinct, cardinality_unit = None, "n/a"
            elif _mk == "brier":
                expected_distinct, cardinality_unit = distinct_contracts, "contracts"
            else:  # rps / crps — event-unit ledger-backed
                expected_distinct, cardinality_unit = distinct_events, "events"

            checks, reemission_ratio = evaluate_series_invariants(
                domain=dom,
                n=n,
                low_sample=row.get("low_sample"),
                staleness_hours=staleness,
                settled_rows=settled_rows,
                open_rows=open_rows,
                total_rows=total_rows,
                distinct_contracts=distinct_contracts,
                expected_distinct=expected_distinct,
                cardinality_unit=cardinality_unit,
                n_incomplete_events=n_incomplete,
                aged_open=aged_open,
                oldest_open_age_hours=oldest_open_age_hours,
                n_executed_settled=n_executed_settled,
                n_costed=n_costed,
                n_cost_inconsistent=n_cost_inconsistent,
                n_cost_negative=n_cost_negative,
            )
            status = _worst([c.status for c in checks])
            statuses.append(status)
            computed_at = row.get("computed_at")
            series.append(
                SeriesHealth(
                    model_id=mid,
                    model_version=mver,
                    domain=dom,
                    metric_kind=row.get("metric_kind"),
                    n=n,
                    metric_value=(float(metric_value) if metric_value is not None else None),
                    ci_low=(float(ci_low) if ci_low is not None else None),
                    ci_high=(float(ci_high) if ci_high is not None else None),
                    low_sample=row.get("low_sample"),
                    computed_at=(
                        computed_at.isoformat()
                        if isinstance(computed_at, datetime)
                        else (str(computed_at) if computed_at is not None else None)
                    ),
                    staleness_hours=staleness,
                    settled_rows=settled_rows,
                    open_rows=open_rows,
                    total_rows=total_rows,
                    distinct_contracts=distinct_contracts,
                    distinct_events=distinct_events,
                    reemission_ratio=reemission_ratio,
                    n_incomplete_events=n_incomplete,
                    aged_open=aged_open,
                    oldest_open_age_hours=oldest_open_age_hours,
                    n_executed_settled=n_executed_settled,
                    n_costed=n_costed,
                    n_cost_inconsistent=n_cost_inconsistent,
                    n_cost_negative=n_cost_negative,
                    checks=checks,
                    status=status,
                )
            )
        except Exception as exc:  # noqa: BLE001 — one bad row must not sink the report
            logger.warning("measurement_health: series row eval failed: %s", exc)
            errors.append(f"series row eval failed: {exc}")

    # Domains with settled ledger activity but NO series for ANY of their models —
    # settlements arriving that nothing is scoring (INFO; equities/futures score by
    # other paths and have no ledger rows). Roll the per-(model,version,domain)
    # ledger up to the domain for this check.
    scored_domains = {dom for (_mid, _mver, dom) in scored_keys}
    domain_rollup: dict[str, dict[str, int]] = {}
    for (_mid, _mver, dom), ledger in ledger_by_key.items():
        agg = domain_rollup.setdefault(
            dom,
            {
                "settled_rows": 0,
                "distinct_contracts": 0,
                "total_rows": 0,
                "open_rows": 0,
                "aged_open": 0,
            },
        )
        agg["settled_rows"] += int(ledger.get("settled_rows") or 0)
        agg["distinct_contracts"] += int(ledger.get("distinct_contracts") or 0)
        agg["total_rows"] += int(ledger.get("total_rows") or 0)
        agg["open_rows"] += int(ledger.get("open_rows") or 0)
    # Roll aged-open up to the domain. ``stale_by_key`` is computed for EVERY ledger
    # domain (step 4 iterates the ledger-health domains, not the scored series), so a
    # series-less domain like crypto still contributes its aged-open count here — the
    # signal that turns "0 settled" from in-flight (INFO) into starved (WARN).
    for (_mid, _mver, dom), stale in stale_by_key.items():
        if dom in domain_rollup:
            domain_rollup[dom]["aged_open"] += int(stale.get("aged_open") or 0)

    unscored: list[UnscoredDomain] = []
    for dom, agg in sorted(domain_rollup.items()):
        if dom in scored_domains or agg["settled_rows"] <= 0:
            continue
        unscored.append(
            UnscoredDomain(
                domain=dom,
                settled_rows=agg["settled_rows"],
                distinct_contracts=agg["distinct_contracts"],
                n_incomplete_events=incomplete_by_domain.get(dom, 0),
            )
        )
        statuses.append("info")

    # Per-domain recorded → settled → scored FUNNEL — the at-a-glance coverage view
    # that surfaces the blind spot the two checks above miss: a domain recording
    # predictions but never settling (no series row, no settled rows). WARN only when
    # open rows have aged past the resolution window (a real stall); merely-in-flight
    # predictions stay INFO so we don't false-alarm on a domain mid-cycle.
    coverage: list[DomainCoverage] = []
    for dom, agg in sorted(domain_rollup.items()):
        recorded = agg["total_rows"]
        if recorded <= 0:
            continue
        settled = agg["settled_rows"]
        aged = agg["aged_open"]
        scored = dom in scored_domains
        rate = round(settled / recorded, 4) if recorded else 0.0
        if scored:
            status, note = "pass", "scored"
        elif settled > 0:
            status, note = (
                "info",
                "settled rows present but no series (scored by another path / new domain)",
            )
        elif aged > 0:
            status, note = (
                "warn",
                f"{recorded} recorded, 0 settled, {aged} open row(s) aged past the {dom} "
                "resolution window — settlement starved (records but never settles)",
            )
        else:
            status, note = (
                "info",
                f"{recorded} recorded, 0 settled (in-flight; none past the resolution window yet)",
            )
        coverage.append(
            DomainCoverage(
                domain=dom,
                recorded=recorded,
                settled=settled,
                open_rows=agg["open_rows"],
                aged_open=aged,
                scored=scored,
                settlement_rate=rate,
                status=status,
                note=note,
            )
        )
        statuses.append(status)

    # Scalar-bracket emission coherence (ADR-021 #21, observe-only). A crypto event's
    # recorded bracket probs must sum to ~1 (a mutually-exclusive partition); the live
    # defect (Σp up to ~21) makes the event-level RPS untrustworthy. Read-only — this
    # SURFACES the defect; it does not repair the rows (that is a record-path fix).
    coherence: list[BracketCoherence] = []
    try:
        coherence = _build_bracket_coherence(db.fetch_all_dicts(_BRACKET_COHERENCE_SELECT, ()))
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("measurement_health: bracket-coherence read failed: %s", exc)
        errors.append(f"bracket-coherence read failed: {exc}")
    statuses.extend(c.status for c in coherence)

    # Liveness folds into the OVERALL status — the whole point of RCA #4 is that
    # "green" must attest that the producers are still producing, not merely that
    # rows kept arriving. A section reported beside the status (the
    # ``signal_settle_skips`` shape) would leave the panel green on a corpse.
    statuses.extend(p.status for p in liveness)

    # A failed READ floors the headline explicitly. This used to be implicit: with
    # every section's query individually try/except'd, a reachable-but-BROKEN DB
    # left ``statuses`` empty and fell through to the ternary below. Liveness is
    # filesystem-derived and always contributes a row, so ``statuses`` is now never
    # empty — without this, one healthy producer's ``pass`` would win ``_worst``
    # and report green over a wholly unread report. ``info``, not ``fail``: a read
    # that did not run is unknown, not a detected defect.
    if errors:
        statuses.append("info")

    overall = _worst(statuses) if statuses else "pass"
    return MeasurementHealthReport(
        status=overall,
        generated_at=generated_at,
        series=series,
        unscored_ledger_domains=unscored,
        coverage=coverage,
        bracket_coherence=coherence,
        producer_liveness=liveness,
        degraded=bool(errors),
        errors=errors,
    )
