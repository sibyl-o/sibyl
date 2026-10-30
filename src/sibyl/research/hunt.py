"""The RSI hunt harness (PLAN.md PR1; ADR-032, the hunt error budget, as adjudicated in
``.claude/handoff/2026-10-19/adr032/ADJUDICATION_r1.md``).

A ``hunt-spec-1`` trade spec is judged here, and only here:

* **Operator records.** A domain's season (:func:`open_season`) and each validate window
  (:func:`open_window`: its holdout range, season and unseen cluster count) are OPERATOR
  rows. No card mints a window: a validate charges only in a recorded window whose range
  is the card's.
* **Freeze, then charge.** A spec is refused at freeze when its venue terms were never
  checked, its bar is compared against an incumbent or is not a real number >= 0, a card
  number is uncited, a date range is malformed, no ``detectable_effect`` row is decidable,
  its target effect is not in (0, 5¢], its domain is outside the closed set, its cluster key
  is undeclared, controls (a)/(b) fail, or the size certificate (c) or the target-power
  check (d) fails at the alpha it would be charged. ADR-032 §6's refusals (the TRAIN
  plausibility cap, the margin a bootstrap target needs, a perfect-rule admission's 0 TRAIN
  failures, and n against the unseen units: the window's for a validate, the season clock
  for a forward look) are recorded ``UNDECIDABLE_AT_FREEZE``, with no charge, and bury
  nothing (no alpha was spent). Every charge row carries the spec's generator fingerprint
  (``reason_detail.generator_fingerprint``, :func:`generator_fingerprint`): the packet's
  graveyard buries a CHARGED spec at V2 whatever its look did; freeze refuses it (gap 11).
  Otherwise its slot is CHARGED at freeze, through the strict writer, under ONE advisory
  lock per domain, on a deterministic idempotency key (``hunt-charge:{domain}:{window}:{i}``
  / ``hunt-fwd:{domain}:{season}:{j}``, the UNIQUE key of migration 063), and n is fixed at
  that committed alpha. Validate slots spend ``alpha_i = 0.05 * 6 / (pi^2 i^2)`` per
  (domain, window); forward slots spend ``beta_j`` of the same form per (domain, season).
* **No look-ahead.** The rule sees, per decision, only quotes observed STRICTLY before
  ``decision_ts`` and no older than ``quote_max_age_s`` (120 s by default); features
  stamped at or after it, or not stamped at all, refuse the run.
* **Executable fills.** The NEXT snapshot's ask (the first at or after ``decision_ts``)
  for the declared size, net of ``kalshi_fee_cents(ask, size)`` (ceil once) and 1¢ per
  contract. Every no-fill is counted by its reason. The fill is implied by the spec's
  canonical ``decision_time`` (:func:`decision_time_problems`, PLAN §20): NFL's ``kickoff``
  anchor fills at the next snapshot; weather's ``quote_observed_at`` anchor at the
  TRIGGERING quote (visible AT ``decision_ts``, never a later one), and, since that source
  records no displayed size, under the declared ``trade_rule.fill_mode =
  "size_unverified"`` at size 1, which skips the ask-size check only and is carried into
  the charge, the verdict and the report as ``size_unverified: true``.
* **One read, one bit.** VALIDATE reads the holdout's outcomes once, after its committed
  charge, at that charge's alpha, on exactly the declared n clusters inside the CHARGE's
  ``bar.window``; FORWARD likewise on decisions after the charge's own registration
  instant (the hunt clock read under the lock, whose ET day must be the span's start day:
  no caller instant) and on or after that start day (a shortfall of n is spent, never
  rerun). The look is one transaction under the domain lock (re-read, read, judge,
  insert). Every non-PASS outcome (FAIL, a shortfall, an error after the charge) is ONE
  value, outcome FAIL with reason_code ``HUNT_NON_PASS`` and nothing else; only a PASS
  carries its bound and n. ``verdicts.recent_failures`` returns a hunt row only at a
  verdict or graveyard stage (``verdicts.HUNT_VISIBLE_STAGES``), never a charge, season,
  window or retirement row (ADR-032 §4, §8).
* **The ledger** is computed from those ``research_verdicts`` rows only, counted by
  STAGE, read fail-closed (an unreadable ledger refuses, never "0 spent"). A window
  retires at its 10th charge, its first PASS, or a holdout exposure (a TRAIN slice that
  reaches into the holdout: HOLDOUT_EXPOSED, no refund).
* **Calibration.** Controls (a) a venue-identity spec makes 0 trades and FAILs and (b) an
  oracle PASSes, on TRAIN, every invocation. (c) The LIVE test's size on boundary nulls at
  the committed alpha, reps = max(2000, ceil(2000/alpha)), must be at most
  alpha*(1 + 2/sqrt(2000)) at the price band's low, mid and high price (TRAIN's fills must
  lie in the band); the check at 0.05 is a smoke test. (d) The spec's own target
  effect planted at its declared n must pass in 80% of 500 reps. Both run the live test
  at the live B = ceil(10,000/alpha): the test is a function of the sorted cluster gains
  (fixed seed), so it runs ONCE per distinct multiset the reps visit (memoized), which is
  the same decision each rep would get and keeps (c) tractable (ADR-032 D2). Results are
  cached by (statistic code digest, n, price band, rho, size, trades per cluster, level,
  price); a cached entry counts only if its kind, level, B, reps and limit are the ones
  asked for, and its ``ok`` is recomputed from its rate. The charge row carries them.
  The bootstrap-t's (c) size checks (the certificate and the smoke) run the live test's
  full-B bootstrap by multinomial COUNTS over the few distinct simulated cluster gains
  (:func:`multinomial_size_check`, PLAN §20, tau 2026-10-22), with a stated near-tie
  bound counted as a rejection; the power check and the real look keep index resampling.
  Freeze and preflight simulate every (c) and (d) check with each cluster's trade count
  drawn from the spec's OWN TRAIN cluster-size distribution (:func:`train_cluster_sizes`,
  #2670), keyed by its digest and the design's code digest and recorded in the charge; a
  fixed ``trades_per_cluster`` design (every entry written before it) never serves them.
  Before ANY (c)/(d) check, both run one sd-ratio guard (:func:`sd_guard`, tau
  2026-10-23) on a bootstrap-t spec: the design's simulated pooled-ratio sd at TRAIN's
  sizes, rho and matched p and price (one fixed draw) over TRAIN's own, #2672's pin
  formula on both sides. Below :data:`SD_RATIO_FLOOR` it refuses
  ``SD_RATIO_UNMODELLED``: the simulator cannot model the population, nothing against
  the trade, so the row is UNBURIED (``freeze_refused``, ``fingerprint: null``) and the
  spec may be proposed again. The ratio is in the preflight and the charge row.

Reuse (PLAN §6): the fee is ``alpha_event_ledger.kalshi_fee_cents``; the bootstrap-t is
``weather_paired_gate.own_bootstrap_t_lb``; the 1¢ buffer is
``scripts/score_nfl_prop_history.py`` ``SLIPPAGE_BUFFER_CENTS`` (pinned equal by test);
its ``game_cluster_bootstrap`` (percentile) and ``executable_ev`` are the templates this
generalises. Nothing here calls the venue; the CLI writes only to a dev database.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import dis
import functools
import hashlib
import inspect
import json
import math
import re
import sys
import textwrap
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TypeGuard

import numpy as np

from sibyl.civil import Basis, civil_day
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt_clusters
from sibyl.research import hunt_nfl_props as _nfl_props
from sibyl.research import weather_paired_gate as _wpg
from sibyl.research.verdicts import HUNT_SUBJECT_KIND, insert_verdict_on, subject_fingerprint

SPEC_VERSION = "hunt-spec-1"
STAGE_CHARGE = "validate_charge"
STAGE_FWD_CHARGE = "forward_charge"
CHARGE_STAGES = frozenset({STAGE_CHARGE, STAGE_FWD_CHARGE})
STAGE_VALIDATE = "validate"
STAGE_FORWARD = "forward"
STAGE_RETIRE = "window_retired"
STAGE_SEASON = "season_open"
#: The operator's window record (ADR-032 §3). Never in ``verdicts.HUNT_VISIBLE_STAGES``.
STAGE_WINDOW = "window_open"
#: The calendar every hunt date (a holdout range, a season clock, "today") is on: the
#: Kalshi contract day (US Eastern), since the hunt's units are venue contract days.
HUNT_DAY_BASIS = Basis.KALSHI_ET
#: ADR-032 B1: a domain-season's forward family retires after its 10th forward charge.
MAX_FORWARD_PER_SEASON = 10
FORWARD_FAMILY_RETIRED = "FORWARD_FAMILY_RETIRED"
#: The one reason every non-PASS hunt outcome carries (ADR-032 A13).
NOT_PASSED = "HUNT_NON_PASS"
#: ADR-032 §8's default charge encoding: outcome INSUFFICIENT with this reason (a charge has
#: no outcome yet); the ledger counts the charge STAGES, never this outcome.
CHARGE_OUTCOME = "INSUFFICIENT"
CHARGE_REASON = "BUDGET_CHARGED_PRE_READ"
#: ADR-032 §6: a spec with no decidable n (or none at the cluster floor) is refused at
#: freeze, spends no alpha, and is recorded with this reason and its table. It does NOT
#: bury (tau 2026-10-23, ruling b): no alpha was spent, so its generator fingerprint stays
#: proposable; only a charge row buries (audit gap 11).
UNDECIDABLE_AT_FREEZE = "UNDECIDABLE_AT_FREEZE"
STAGE_FREEZE = "freeze"
#: ADR-032 §6: a claim needs at least 50 independent units (clusters).
CLUSTER_FLOOR = 50
HOLDOUT_EXPOSED = "HOLDOUT_EXPOSED"
#: ADR-032 A6: the closed domain set (an amendment adds one).
HUNT_DOMAINS = frozenset(
    {"nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "futures"}
)
BOOTSTRAP_TEST = "bootstrap_t"
#: The bootstrap-t's statistic: R = sum T_g / sum m_g, cents per contract (SUM_VS_MEAN.md).
RATIO_STAT = "ratio_per_contract"
EXACT_TEST = "exact_binomial_failure_bound"
TESTS = frozenset({BOOTSTRAP_TEST, EXACT_TEST})
#: The domain-window's (and domain-season's) whole error budget.
ALPHA_WINDOW = 0.05
MAX_VALIDATES_PER_WINDOW = 10
#: Freeze's slot-claim attempts: each collision means another charge committed in the
#: family, so a family of at most 10 slots is decided within 11 (ADR-032 A14).
MAX_CLAIM_ATTEMPTS = MAX_VALIDATES_PER_WINDOW + 1
#: ADR default: a visible quote older than this at ``decision_ts`` does not count.
QUOTE_MAX_AGE_S_DEFAULT = 120
#: Pinned equal to ``scripts/score_nfl_prop_history.py`` SLIPPAGE_BUFFER_CENTS by test.
SLIPPAGE_BUFFER_CENTS = 1
#: The live test's resamples: B = ceil(VALIDATE_B_NUMERATOR / alpha) (ADR-032 A20).
VALIDATE_B_NUMERATOR = 10_000
#: The live test's fixed seed (its decision is then a function of the gain multiset).
LIVE_SEED = 0
#: Size check: reps = max(SIZE_REPS_FLOOR, ceil(SIZE_REPS_FLOOR / alpha)) (ADR-032 A2).
SIZE_REPS_FLOOR = 2_000
#: The two ways a (c) size check draws its full-B bootstrap (PLAN §20, tau 2026-10-22),
#: recorded in each SimCheck, its cache entry and the charge row's calibration block.
SIZE_METHOD_INDEX = "full_b_index"
SIZE_METHOD_MULTINOMIAL = "full_b_multinomial"
POWER_REPS = 500
POWER_FLOOR = 0.80
#: ADR-032 §6: a spec's planted target is capped at 5¢.
TARGET_CAP_C = 5.0
SIDES = ("YES", "NO")

#: Every reason a decision's trade did not fill (counted separately, never merged).
NO_FILL_REASONS = (
    "no_visible_quote",  # the ticker had no quote strictly before decision_ts
    "stale_quote",  # its latest visible quote was older than quote_max_age_s
    "no_next_snapshot",  # no snapshot at or after decision_ts to fill at
    "no_ask",  # the fill snapshot had no ask on the traded side
    "ask_size_short",  # the fill snapshot's ask size was below the declared size
    "unsettled",  # the ticker has no settled outcome
)
#: tau's ruling #2 (PLAN §20): a source with no displayed size (weather) may DECLARE this
#: ``trade_rule.fill_mode``, at ``trade_rule.size`` = 1 contract only. Its fills skip the
#: ask-size check (nothing else) and are counted under ``FILLED_SIZE_UNVERIFIED``; the
#: charge, the verdict and the report carry ``size_unverified: true``. Never inferred from
#: missing data: without the declaration a sizeless ask is ``ask_size_short``.
FILL_MODE_SIZE_UNVERIFIED = "size_unverified"
FILL_MODES = frozenset({FILL_MODE_SIZE_UNVERIFIED})
FILLED_SIZE_UNVERIFIED = "filled_size_unverified"
#: tau's canonical ``decision_time`` (PLAN §20, amending ruling #8): EXACTLY these keys, and
#: per domain the anchor, ``offset_s`` and the fill that anchor implies (no ``fill_at`` key).
#: Weather: ``quote_observed_at``, offset 0, ``quote_max_age_s`` an int in (0, 120], the
#: fill is the TRIGGERING quote's ask (the signal is computed from that quote, so filling at
#: it uses nothing later), and ``trade_rule`` must declare ``fill_mode = "size_unverified"``
#: at size 1. NFL: ``kickoff`` at -ANCHOR_HOURS, the NEXT snapshot's ask, sized, no
#: ``fill_mode``. Any other domain has no shape and is refused (:func:`decision_time_problems`).
DECISION_TIME_KEYS = frozenset({"anchor", "offset_s", "quote_max_age_s"})
TRIGGER_ANCHOR = "quote_observed_at"
TRIGGER_MAX_AGE_S = 120
NFL_ANCHOR = "kickoff"
NFL_OFFSET_S = -round(_nfl_props.ANCHOR_HOURS * 3600)
#: domain -> (anchor, offset_s, the fill mode trade_rule must declare: None = none at all).
#: Crypto (the KXBTC / KXETH hourly brackets, ``hunt_crypto``) is weather's trigger shape:
#: its candles carry no displayed size either, so fills are size 1, ``size_unverified``.
DECISION_TIME_SHAPES: dict[str, tuple[str, int, str | None]] = {
    "weather": (TRIGGER_ANCHOR, 0, FILL_MODE_SIZE_UNVERIFIED),
    "nfl": (NFL_ANCHOR, NFL_OFFSET_S, None),
    "crypto": (TRIGGER_ANCHOR, 0, FILL_MODE_SIZE_UNVERIFIED),
}
#: One exposure unit per event (CLAUDE.md's crypto partition rule; crypto plan §8 A3): a
#: domain here must declare ``trade_rule.pick_one``, the one ticker ``hunt_crypto`` keeps
#: per decision when a rule names several rungs of the event (and at most one trade per
#: event over the whole event). Any other domain must NOT declare it (never applied there).
PICK_ONE_DOMAINS = frozenset({"crypto"})
PICK_ONE_MODES = ("nearest_mid", "cheapest_ask", "highest_ask")
#: The domains :func:`rule_fills` scores as ONE exposure unit per event (tau ruling
#: 2026-10-28, B1): ``hunt_crypto.exposure_rule`` (``pick_one`` per decision, at most one
#: trade per event) at EVERY site that scores a rule (freeze's TRAIN checks, controls (a)
#: and (b), VALIDATE, FORWARD, the forward readiness census). ``look_reader`` (#2740) reads
#: it before a crypto look and refuses a domain needing it unless listed here. The static pin
#: (``test_hunt_crypto_scoring.py``) holds that the call in :func:`rule_fills` is the only
#: reference to :func:`run_rule` in ``src/`` and ``scripts/``, so the flag cannot be true while
#: a site scores per rung. A listed domain names decisions ``<event_ticker>@<instant>`` and
#: tickers ``<event>-<rung>`` (``hunt_crypto.book_event_of``; weather's ``<ticker>@T`` refuses).
EXPOSURE_SCORING_DOMAINS = frozenset({"crypto"})


def hunt_day(instant: datetime) -> str:
    """``instant``'s ISO day on :data:`HUNT_DAY_BASIS` (an aware instant only)."""
    return civil_day(instant, HUNT_DAY_BASIS).isoformat()


def _utcnow() -> datetime:
    """The hunt's one clock (an aware UTC instant). Nothing in the hunt takes a caller's
    instant: a forward charge's registration is this clock, read under the lock (tests
    monkeypatch it)."""
    return datetime.now(UTC)


def hunt_today() -> date:
    """Today on :data:`HUNT_DAY_BASIS`, by :func:`_utcnow`."""
    return civil_day(_utcnow(), HUNT_DAY_BASIS)


def iso_day(raw: Any, what: str) -> str:
    """``raw`` parsed as an ISO date and normalized (``YYYY-MM-DD``): every hunt range and
    clock is compared as a parsed date, never as caller text (``"2026-9-1"`` sorts after
    ``"2026-09-15"`` as a string). A malformed date refuses."""
    try:
        return date.fromisoformat(str(raw)).isoformat()
    except (TypeError, ValueError):
        raise SpecRefused(f"{what} {raw!r} is not an ISO date (YYYY-MM-DD)") from None


def iso_range(raw: Any, what: str) -> tuple[str, str]:
    """A ``{start, end}`` mapping as normalized ISO days, start <= end; else refuses."""
    if not isinstance(raw, Mapping):
        raise SpecRefused(f"{what} is not a {{start, end}} date range")
    start, end = iso_day(raw.get("start"), f"{what} start"), iso_day(raw.get("end"), f"{what} end")
    if start > end:
        raise SpecRefused(f"{what} [{start}, {end}] has its start after its end")
    return start, end


def alpha_i(i: int) -> float:
    """The i-th slot's share of a family's budget: ``0.05 * 6 / (pi^2 i^2)`` (online
    Bonferroni; sums to 0.05). The validate alpha_i and the forward beta_j alike."""
    if i < 1:
        raise ValueError(f"slot index must be >= 1, got {i}")
    return ALPHA_WINDOW * 6.0 / (math.pi**2 * i * i)


def b_for(alpha: float, numerator: int) -> int:
    """Bootstrap resamples for a lower bound at ``alpha``: ``ceil(numerator / alpha)``."""
    return int(math.ceil(numerator / alpha))


class SpecRefused(Exception):
    """The harness will not judge this spec (or this run): ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


# ── data ───────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Snapshot:
    """One book snapshot of one ticker, as recorded (prices in cents)."""

    ticker: str
    observed_at: datetime
    yes_bid: int | None
    yes_ask: int | None
    yes_bid_size: int = 0
    yes_ask_size: int = 0

    def ask(self, side: str) -> tuple[int | None, int]:
        """The ask to BUY ``side`` and its size: YES at ``yes_ask``; NO at ``100 - yes_bid``
        (a NO is bought by hitting the YES bid)."""
        if side == "YES":
            return self.yes_ask, self.yes_ask_size
        if self.yes_bid is None:
            return None, 0
        return 100 - self.yes_bid, self.yes_bid_size

    @property
    def mid(self) -> float | None:
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return (self.yes_bid + self.yes_ask) / 2.0


@dataclass(frozen=True)
class Decision:
    """A decision point: when, which cluster, which tickers it may trade, and the
    features knowable then (each stamped ``as_of``; any at or after ``decision_ts`` is
    look-ahead and refuses the run)."""

    decision_id: str
    decision_ts: datetime
    cluster: str
    tickers: tuple[str, ...]
    features: Mapping[str, Any] = field(default_factory=dict)
    features_as_of: datetime | None = None


@dataclass(frozen=True)
class DecisionRow:
    """What the rule sees for one ticker at one decision: the latest visible quote."""

    decision_id: str
    decision_ts: datetime
    cluster: str
    ticker: str
    quote: Snapshot
    features: Mapping[str, Any]


Rule = Callable[[Sequence[DecisionRow]], Iterable[tuple[str, str, int]]]


@dataclass
class Book:
    """A data slice: decisions, every ticker's snapshots (sorted), and the settled side
    per ticker (read only where the harness allows: after the charge, for a holdout)."""

    decisions: list[Decision]
    snapshots: dict[str, list[Snapshot]]

    def __post_init__(self) -> None:
        # Sorted however it was built: ``visible_rows`` takes the LAST visible snapshot and
        # ``next_snapshot`` the FIRST at or after decision_ts, both by observed_at.
        self.decisions = sorted(self.decisions, key=lambda d: (d.decision_ts, d.decision_id))
        self.snapshots = {
            k: sorted(v, key=lambda s: s.observed_at) for k, v in self.snapshots.items()
        }

    @classmethod
    def build(cls, decisions: Iterable[Decision], snapshots: Iterable[Snapshot]) -> Book:
        by: dict[str, list[Snapshot]] = {}
        for s in snapshots:
            by.setdefault(s.ticker, []).append(s)
        return cls(list(decisions), by)


# ── no look-ahead: what the rule may see ───────────────────────────────────────


def visible_rows(
    book: Book, decision: Decision, *, quote_max_age_s: float, census: dict[str, int],
    at_trigger: bool = False,
) -> list[DecisionRow]:  # fmt: skip
    """The rule's view of one decision: per ticker, its latest snapshot observed STRICTLY
    before ``decision_ts`` and at most ``quote_max_age_s`` old. A decision whose features
    are stamped at or after ``decision_ts``, or carry no stamp at all, refuses the run
    (look-ahead: an unstamped feature can be the settlement itself). ``at_trigger`` (the
    declared trigger-quote fill) admits a quote, and a feature stamp, AT ``decision_ts``
    too: the trigger quote is observed at the decision; anything later is never seen."""
    if decision.features and decision.features_as_of is None:
        raise SpecRefused(
            f"look-ahead: decision {decision.decision_id} has unstamped features"
            " (features_as_of is required)"
        )
    stamp = decision.features_as_of
    if stamp is not None and not (
        stamp <= decision.decision_ts if at_trigger else stamp < decision.decision_ts
    ):
        raise SpecRefused(
            f"look-ahead: decision {decision.decision_id} features as of "
            f"{stamp.isoformat()} {'>' if at_trigger else '>='} decision_ts"
        )
    rows: list[DecisionRow] = []
    for ticker in decision.tickers:
        seen = [
            s for s in book.snapshots.get(ticker, [])
            if (s.observed_at <= decision.decision_ts if at_trigger
                else s.observed_at < decision.decision_ts)
        ]  # fmt: skip
        if not seen:
            census["no_visible_quote"] = census.get("no_visible_quote", 0) + 1
            continue
        latest = seen[-1]
        age = (decision.decision_ts - latest.observed_at).total_seconds()
        if age > quote_max_age_s:
            census["stale_quote"] = census.get("stale_quote", 0) + 1
            continue
        rows.append(
            DecisionRow(
                decision.decision_id,
                decision.decision_ts,
                decision.cluster,
                ticker,
                latest,
                decision.features,
            )
        )
    return rows


def next_snapshot(book: Book, ticker: str, decision_ts: datetime) -> Snapshot | None:
    """The fill snapshot: the ticker's FIRST snapshot at or after ``decision_ts`` (the
    "next" one; never the visible one that triggered the signal)."""
    for s in book.snapshots.get(ticker, []):
        if s.observed_at >= decision_ts:
            return s
    return None


# ── fills and P&L ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fill:
    decision_id: str
    cluster: str
    ticker: str
    side: str
    size: int
    ask: int
    fee_cents: int
    #: The spec's slippage buffer, cents per contract (``trade_rule.slippage_c``, >= 1).
    buffer: int = SLIPPAGE_BUFFER_CENTS


def trade_pnl_cents(fill: Fill, settled_side: str) -> int:
    """Net cents of one fill held to settlement: ``size * (100 * won - ask) - fee(ask,
    size) - size * buffer``. The fee is charged ONCE on the order aggregate."""
    won = 1 if fill.side == settled_side else 0
    return fill.size * (100 * won - fill.ask) - fill.fee_cents - fill.size * fill.buffer


def run_rule(
    rule: Rule, book: Book, *, quote_max_age_s: float, census: dict[str, int],
    buffer: int = SLIPPAGE_BUFFER_CENTS, declared_size: int | None = None,
    size_unverified: bool = False, fill_at_trigger: bool = False,
) -> list[Fill]:  # fmt: skip
    """Every fill the rule's decisions produce. The rule may trade only a ticker it was
    shown, on a side in SIDES, at a positive integer size (the spec's declared
    ``trade_rule.size`` when given); anything else refuses the run (a rule bug is never a
    no-trade). ``size_unverified`` (the spec's declared fill mode, size 1 only) skips the
    ask-size check and nothing else, and counts each such fill. ``fill_at_trigger`` (the
    declared weather mode) fills at the visible quote the rule traded, never a later one."""
    fills: list[Fill] = []
    for decision in book.decisions:
        rows = visible_rows(book, decision, quote_max_age_s=quote_max_age_s, census=census,
                            at_trigger=fill_at_trigger)  # fmt: skip
        shown = {r.ticker: r.quote for r in rows}
        trades = rule(rows)
        if trades is None:
            raise SpecRefused("rule returned None (a rule bug is never a no-trade)")
        for ticker, side, size in trades:
            if ticker not in shown:
                raise SpecRefused(f"rule traded {ticker!r}, which it was not shown")
            if side not in SIDES:
                raise SpecRefused(f"rule side {side!r} is not YES or NO")
            if type(size) is not int or size < 1:
                raise SpecRefused(f"rule size {size!r} is not a positive int")
            if declared_size is not None and size != declared_size:
                raise SpecRefused(
                    f"rule size {size} is not the spec's trade_rule.size {declared_size}"
                )
            if size_unverified and size != 1:
                raise SpecRefused(f"rule size {size} under size_unverified (size 1 only)")
            nxt = (
                shown[ticker] if fill_at_trigger
                else next_snapshot(book, ticker, decision.decision_ts)
            )  # fmt: skip
            if nxt is None:
                census["no_next_snapshot"] = census.get("no_next_snapshot", 0) + 1
                continue
            ask, ask_size = nxt.ask(side)
            if ask is None or not 0 < ask < 100:
                census["no_ask"] = census.get("no_ask", 0) + 1
                continue
            if size_unverified:
                census[FILLED_SIZE_UNVERIFIED] = census.get(FILLED_SIZE_UNVERIFIED, 0) + 1
            elif ask_size < size:
                census["ask_size_short"] = census.get("ask_size_short", 0) + 1
                continue
            fills.append(
                Fill(
                    decision.decision_id,
                    decision.cluster,
                    ticker,
                    side,
                    size,
                    ask,
                    kalshi_fee_cents(ask, size),
                    buffer,
                )
            )
    return fills


def rule_fills(
    rule: Rule, book: Book, *, quote_max_age_s: float, census: dict[str, int],
    buffer: int = SLIPPAGE_BUFFER_CENTS, declared_size: int | None = None,
    size_unverified: bool = False, fill_at_trigger: bool = False, domain: str,
    pick_one: str | None = None,
) -> list[Fill]:  # fmt: skip
    """THE scoring path: every site that scores a rule calls this, never :func:`run_rule`
    (tau ruling 2026-10-28, B1). Outside :data:`EXPOSURE_SCORING_DOMAINS` it IS
    :func:`run_rule` with the same arguments. In one (crypto) the rule is wrapped by
    ``hunt_crypto.exposure_rule`` under ``pick_one`` (one fillable trade per decision, at
    most one per event; each decision's event read off the decision,
    ``hunt_crypto.book_event_of``) and the fills refuse ``PARTITION_EXPOSURE`` if an event
    still fills twice. A domain that needs ``pick_one`` but is not listed refuses (fail
    closed: never scored per rung). ``domain`` is REQUIRED (no default, here and in
    :func:`judge` / :func:`controls_ab`): an omitted domain was silently scored per rung."""
    if domain not in HUNT_DOMAINS:  # an explicit None too: never scored per rung by default
        raise SpecRefused(f"domain {domain!r} is not a hunt domain: unscored")
    scored, event_of = rule, None
    if domain in EXPOSURE_SCORING_DOMAINS:
        from sibyl.research import hunt_crypto  # lazy: hunt_crypto imports hunt

        if pick_one is None:
            raise SpecRefused(f"trade_rule.pick_one is required to score domain {domain!r}")
        event_of = hunt_crypto.book_event_of(book)
        scored = hunt_crypto.exposure_rule(rule, event_of, pick_one, census)
    elif domain in PICK_ONE_DOMAINS:
        raise SpecRefused(f"domain {domain!r} needs one exposure unit per event: unscored")
    fills = run_rule(scored, book, quote_max_age_s=quote_max_age_s, census=census, buffer=buffer,
                     declared_size=declared_size, size_unverified=size_unverified,
                     fill_at_trigger=fill_at_trigger)  # fmt: skip
    if event_of is not None:
        from sibyl.research import hunt_crypto

        hunt_crypto.one_fill_per_event(fills, event_of)
    return fills


def spec_scoring(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The spec's own terms for :func:`rule_fills`: its quote age, buffer, declared size,
    fill mode, domain and ``trade_rule.pick_one``."""
    trade = spec.get("trade_rule")
    pick = trade.get("pick_one") if isinstance(trade, Mapping) else None
    return {"quote_max_age_s": quote_max_age(spec), "buffer": spec_buffer(spec),
            "declared_size": declared_size(spec), "size_unverified": size_unverified(spec),
            "fill_at_trigger": fills_at_trigger(spec), "domain": spec.get("domain"),
            "pick_one": None if pick is None else str(pick)}  # fmt: skip


def cluster_pnl(
    fills: Sequence[Fill], outcomes: Mapping[str, str], census: dict[str, int]
) -> dict[str, int]:
    """Net cents per cluster (rows within a cluster summed: PLAN §5 units). A fill whose
    ticker has no settled side is counted ``unsettled`` and excluded."""
    out: dict[str, int] = {}
    for f in fills:
        side = outcomes.get(f.ticker)
        if side not in SIDES:
            census["unsettled"] = census.get("unsettled", 0) + 1
            continue
        out[f.cluster] = out.get(f.cluster, 0) + trade_pnl_cents(f, side)
    return out


def cluster_contracts(fills: Sequence[Fill], outcomes: Mapping[str, str]) -> dict[str, int]:
    """m_g: the settled contracts traded per cluster (the ratio statistic's denominator)."""
    out: dict[str, int] = {}
    for f in fills:
        if outcomes.get(f.ticker) in SIDES:
            out[f.cluster] = out.get(f.cluster, 0) + f.size
    return out


def cluster_costs(fills: Sequence[Fill], outcomes: Mapping[str, str]) -> dict[str, int]:
    """Each cluster's whole cost (ask, fee and buffer of its settled fills): what a
    near-riskless rule loses when a cluster fails."""
    out: dict[str, int] = {}
    for f in fills:
        if outcomes.get(f.ticker) in SIDES:
            cost = f.size * f.ask + f.fee_cents + f.size * f.buffer
            out[f.cluster] = out.get(f.cluster, 0) + cost
    return out


# ── the statistic ──────────────────────────────────────────────────────────────


def bootstrap_t_lb(gains: np.ndarray, alpha: float, *, b: int, seed: int) -> float | None:
    """The clustered studentized bootstrap-t lower bound at tail ``alpha``
    (``weather_paired_gate.own_bootstrap_t_lb``) over ``b`` cluster resamples. None when it
    cannot be computed (fewer than 2 clusters, or zero se)."""
    n = int(gains.shape[0])
    if n < 2:
        return None
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(b, n))
    # Sorted first: cluster order is arbitrary, and sorting makes the bound a function of
    # the MULTISET of cluster gains (at a fixed seed), which is what lets the size check
    # memoize one bootstrap per distinct multiset and still run the live test exactly.
    return _wpg.own_bootstrap_t_lb(np.sort(gains.astype(np.float64)), idx, alpha)


def ratio_bootstrap_t_lb(
    totals: np.ndarray, contracts: np.ndarray, alpha: float, *, b: int, seed: int
) -> float | None:
    """The per-contract lower bound of ``R = sum T_g / sum m_g`` (``unit.stat =
    "ratio_per_contract"``; power/SUM_VS_MEAN.md): a game-level cluster bootstrap-t,
    studentized by the linearized residuals ``e_g = T_g - R m_g``, ``SE(R) = sqrt(G/(G-1)
    sum e_g^2) / sum m_g``; ``c`` is the ``1 - alpha`` quantile of ``(R* - R) / SE*``
    (each replicate by its own SE, a zero-SE replicate scored by sign, ``c`` floored at 0).

    The pairs are sorted first (the bound is a function of the multiset), and with every
    ``m_g`` equal it IS the plain per-cluster mean's bound divided by m (pinned by test):
    a constant-m spec is unchanged. None for fewer than 2 clusters or a zero SE."""
    g = int(totals.shape[0])
    if g < 2 or contracts.shape[0] != g:
        return None
    t = totals.astype(np.float64)
    m = contracts.astype(np.float64)
    if (m <= 0).any():
        raise ValueError("every cluster's contract count must be positive")
    if np.all(m == m[0]):
        lb = bootstrap_t_lb(t, alpha, b=b, seed=seed)
        return None if lb is None else lb / float(m[0])
    order = np.lexsort((m, t))
    t, m = t[order], m[order]
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, g, size=(b, g))
    r = float(t.sum() / m.sum())
    se = math.sqrt(g / (g - 1) * float(((t - r * m) ** 2).sum())) / float(m.sum())
    if se <= _wpg.ZERO_SE_TOL:
        return None
    ts, ms = t[idx], m[idx]
    r_star = ts.sum(axis=1) / ms.sum(axis=1)
    e_star = ts - r_star[:, None] * ms
    se_star = np.sqrt(g / (g - 1) * (e_star**2).sum(axis=1)) / ms.sum(axis=1)
    tstar = _wpg._studentized(r_star, se_star, r)
    crit = max(_wpg._quantile(tstar, 1.0 - alpha), 0.0)
    return float(r - crit * se)


def clopper_pearson_upper(k: int, n: int, alpha: float) -> float:
    """The exact one-sided ``1 - alpha`` upper bound on a binomial rate with ``k``
    failures in ``n`` (0 failures: ``1 - alpha**(1/n)``, about 3/n at alpha 0.05)."""
    if n <= 0:
        return 1.0
    if k >= n:
        return 1.0

    def cdf(p: float) -> float:
        return float(sum(math.comb(n, j) * p**j * (1 - p) ** (n - j) for j in range(k + 1)))

    lo, hi = k / n, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if cdf(mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def exact_failure_bound(gains: np.ndarray, costs: np.ndarray, alpha: float) -> float | None:
    """A near-riskless rule's bound (PLAN §5: a bootstrap cannot resample a blow-up it
    never saw): the per-cluster expected net with the failure rate at its Clopper-Pearson
    upper bound, ``(1 - p_ub) * mean(winning nets) - p_ub * max(cost)``, where a failure is
    a losing cluster and its loss is the cluster's whole cost, at the LARGEST cluster cost
    (the losing clusters may be the expensive ones). None with no cluster."""
    n = int(gains.shape[0])
    if n == 0:
        return None
    k = int((gains < 0).sum())
    p_ub = clopper_pearson_upper(k, n, alpha)
    wins = gains[gains >= 0]
    mean_win = float(wins.mean()) if wins.size else 0.0
    return (1.0 - p_ub) * mean_win - p_ub * float(costs.max())


@dataclass(frozen=True)
class Judgement:
    passed: bool
    lb: float | None
    n_clusters: int
    n_trades: int
    census: dict[str, int]


def judge(
    rule: Rule,
    book: Book,
    outcomes: Mapping[str, str],
    *,
    test: str,
    alpha: float,
    b: int,
    lb_gt_c: float,
    quote_max_age_s: float,
    seed: int = 0,
    buffer: int = SLIPPAGE_BUFFER_CENTS,
    size_unverified: bool = False,
    fill_at_trigger: bool = False,
    domain: str,
    pick_one: str | None = None,
) -> Judgement:
    """Run ``rule`` over ``book`` and judge it at ``alpha``. PASS iff the bound exists and
    exceeds ``lb_gt_c``: cents PER CONTRACT for the bootstrap-t (the ratio statistic),
    per cluster for the exact bound. Zero-trade clusters are excluded and counted. Fills
    are :func:`rule_fills`' (``domain`` / ``pick_one``: one exposure unit per event where
    the domain needs it)."""
    census: dict[str, int] = {}
    fills = rule_fills(rule, book, quote_max_age_s=quote_max_age_s, census=census,
                       buffer=buffer, size_unverified=size_unverified,
                       fill_at_trigger=fill_at_trigger, domain=domain,
                       pick_one=pick_one)  # fmt: skip
    per = cluster_pnl(fills, outcomes, census)
    traded = {d.cluster for d in book.decisions}
    census["zero_trade_clusters"] = len(traded - set(per))
    keys = list(per)
    gains = np.asarray([per[c] for c in keys], dtype=np.float64)
    m = cluster_contracts(fills, outcomes)
    cost = cluster_costs(fills, outcomes)
    if test == EXACT_TEST:
        lb = exact_failure_bound(
            gains, np.asarray([cost[c] for c in keys], dtype=np.float64), alpha
        )
    elif test == BOOTSTRAP_TEST:
        contracts = np.asarray([m[c] for c in keys], dtype=np.float64)
        lb = ratio_bootstrap_t_lb(gains, contracts, alpha, b=b, seed=seed)
    else:
        raise SpecRefused(f"unknown test {test!r}")
    passed = lb is not None and lb > lb_gt_c
    return Judgement(passed, lb, len(per), len(fills), census)


# ── freeze: refusals and the fingerprint ──────────────────────────────────────


def rule_source(rule: Rule) -> str:
    return inspect.getsource(rule)


#: The nodes whose body's LEADING string ``Expr`` is a docstring (the language's own
#: definition: ``ast.get_docstring`` accepts exactly these four).
_DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    """``tree`` with every docstring removed, in place: the LEADING ``Expr(Constant(str))``
    of a module, class or function body (tau ruling 2026-10-25: a doc edit is not a new
    rule). Only the leading one: a bare string later in a body, or leading an ``if``/
    ``for``/``with`` body, is code and stays. A body that was ONLY a docstring becomes
    ``[Pass()]`` (the same tree as ``pass``; the identity hashes ``ast.dump`` text and never
    compiles, but the tree stays a valid AST)."""
    for node in ast.walk(tree):
        if not isinstance(node, _DOCSTRING_OWNERS):
            continue
        body = node.body
        if (
            body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):  # fmt: skip
            node.body = body[1:] or [ast.Pass()]
    return tree


@functools.lru_cache(maxsize=256)
def _ast_text(source: str) -> str:
    """The AST of ``source`` with no line numbers, comments, formatting or docstrings."""
    tree = _strip_docstrings(ast.parse(textwrap.dedent(source)))
    return ast.dump(tree, include_attributes=False)


def _rule_state(value: Any, seen: frozenset[int]) -> Any:
    """A captured value, canonically and TYPE-TAGGED: a function by its own identity, else
    ``[type, value]`` all the way down (a tuple and a list, an int and a str, are two
    states, never their shared JSON twin). Only None, bool, int, finite float, str, list,
    tuple and a dict with str keys have a form; anything else refuses (an unhashable state
    is an unbound one)."""
    if inspect.isfunction(value):
        if id(value) in seen:
            return {"function": value.__qualname__, "recursive": True}
        return {"function": _rule_identity(value, seen | {id(value)})}
    if value is None:
        return ["None"]
    tag = f"{type(value).__module__}.{type(value).__qualname__}"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SpecRefused(
                f"rule state {value!r} is not finite: the rule's identity cannot bind it"
            )
        return [tag, repr(value)]
    if isinstance(value, bool | int | str):
        return [tag, value]
    if isinstance(value, list | tuple):
        return [tag, [_rule_state(v, seen) for v in value]]
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise SpecRefused(
                f"rule state {tag} has a non-string key: the rule's identity cannot bind it"
            )
        return [tag, [[k, _rule_state(value[k], seen)] for k in sorted(value)]]
    if isinstance(value, re.Pattern):  # a compiled regex a reached helper reads
        return [tag, [_rule_state(value.pattern, seen), value.flags]]
    raise SpecRefused(
        f"rule state {type(value).__name__} is not JSON-serializable: the rule's identity"
        " cannot bind it"
    )


def _global_names(code: Any) -> set[str]:
    """The global names ``code`` loads, through its nested code objects."""
    names = {
        str(i.argval) for i in dis.get_instructions(code)
        if i.opname in ("LOAD_GLOBAL", "LOAD_NAME")
    }  # fmt: skip
    for const in code.co_consts:
        if inspect.iscode(const):
            names |= _global_names(const)
    return names


#: The instructions that read an attribute by NAME (``x.__doc__``) or push a string constant
#: (``getattr(x, "__doc__")``): either one naming ``__doc__`` reads a docstring as data.
_ATTR_LOADS = frozenset({"LOAD_ATTR", "LOAD_METHOD", "LOAD_SUPER_ATTR", "LOAD_CONST"})


def _refuse_docstring_reads(code: Any, where: str) -> None:
    """Refuse when ``code`` (or a code object nested in it) reads a docstring AS DATA: the
    attribute ``__doc__`` (``f.__doc__``, ``self.__doc__``, ``K.__doc__``) or the string
    constant ``"__doc__"`` (``getattr(f, "__doc__")``). The identity is docstring-blind by
    ruling, so a docstring the code reads would be behaviour no digest binds (review fold
    F2). ``__doc__`` loaded as a GLOBAL is the module docstring, a str constant bound by
    value, and is not refused. Residual (not detected): a name built at run time
    (``getattr(f, "__" + "doc__")``), ``inspect.getdoc``/``pydoc``, ``vars(f)``/``__dict__``."""
    for ins in dis.get_instructions(code):
        if ins.opname in _ATTR_LOADS and ins.argval == "__doc__":
            raise SpecRefused(
                f"the rule reads a docstring (__doc__) as data in {where}: a docstring-blind"
                " identity cannot bind it"
            )
    for const in code.co_consts:
        if inspect.iscode(const):
            _refuse_docstring_reads(const, where)


_NO_WRAPPED = object()


def _home(fn: Any) -> Any:
    """The module whose TEXT a plain function's code is written in. Not ``__module__``:
    ``functools.wraps`` copies the wrapped function's ``__module__`` onto the wrapper."""
    return fn.__globals__.get("__name__")


def _in_scope(name: Any, scope: str | frozenset[str]) -> bool:
    """``name`` is the module ``scope`` names, or one of the modules it names (a rule's home
    and the modules of its own package that home imports, :func:`rule_package_imports`)."""
    return name in scope if isinstance(scope, frozenset) else name == scope


def _imported_modules(module: Any) -> set[str]:
    """Every module ``module``'s TEXT imports, by absolute name, wherever the statement is
    (a function body's lazy import too): ``import a.b`` names ``a.b``; ``from a import b``
    names ``a.b`` when that is a module, else ``a``; a relative form resolves against the
    module's own package."""
    import importlib.util  # local: hunt.py's import block is line-cited by tests

    out: set[str] = set()
    for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(module)))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = importlib.util.resolve_name("." * node.level + base, module.__package__)
            for a in node.names:
                sub = f"{base}.{a.name}"
                try:
                    is_module = sub in sys.modules or importlib.util.find_spec(sub) is not None
                except (ImportError, ValueError):  # ``base`` is a module, not a package
                    is_module = False
                out.add(sub if is_module else base)
    return out


#: The packages whose rule modules get the one-rule-per-module identity (#2716): the
#: catalog's (``hunt_rules.MODULE``, asserted equal there). A charge runs only a catalog
#: rule or a tracked top-level file rule (``hunt_forward.rule_ref_problem``); any other rule
#: (a file rule, a test's, the harness's own oracle) keeps the identity it had.
RULE_PACKAGES = frozenset({"sibyl.research.hunt_rules"})


def _rule_package(module_name: Any) -> str | None:
    """The :data:`RULE_PACKAGES` package ``module_name`` is written in, or None."""
    if not isinstance(module_name, str):
        return None
    for package in RULE_PACKAGES:
        if module_name == package or module_name.startswith(package + "."):
            return package
    return None


def _package_imports(module_name: str) -> list[tuple[str, str]]:
    """``(relative, absolute)`` for every module of ``module_name``'s OWN rule package that
    its text imports, TRANSITIVELY (a helper's helper too), sorted; ``"."`` is the
    package's ``__init__``. Empty for a module in no rule package (:func:`_rule_package`)."""
    import importlib  # local: hunt.py's import block is line-cited by tests

    package = _rule_package(module_name)
    if package is None:
        return []
    found: set[str] = set()
    todo, done = [module_name], set()
    while todo:
        name = todo.pop()
        if name in done:
            continue
        done.add(name)
        for target in _imported_modules(importlib.import_module(name)):
            inside = target == package or target.startswith(package + ".")
            if inside and target != module_name and target not in found:
                found.add(target)
                todo.append(target)
    return sorted((t[len(package) :] or ".", t) for t in found)


#: The calls that load or reload a module at run time: an in-scope module making one is
#: code the identity cannot follow (RULE_IDENTITY_DYNAMIC_IMPORT, tau ruling 2026-10-27).
_DYNAMIC_IMPORTS = frozenset({"__import__", "import_module", "reload"})


def _module_level(tree: ast.Module) -> Iterator[ast.stmt]:
    """The statements that run at import time: the body, through ``if``/``try``/``with``
    blocks, never into a function or class body."""
    todo = list(tree.body)
    while todo:
        node = todo.pop(0)
        yield node
        if isinstance(node, ast.If | ast.With | ast.For | ast.While):
            todo += [*node.body, *node.orelse] if hasattr(node, "orelse") else node.body
        elif isinstance(node, ast.Try):
            todo += [*node.body, *node.orelse, *node.finalbody]
            todo += [s for h in node.handlers for s in h.body]


def _imported_objects(module: Any, tree: ast.Module) -> dict[str, Callable[[], Any]]:
    """Each name ``module``'s import-time statements bind by ``from X import n [as a]``,
    with how to read the object that import names (``X``'s attribute ``n``, or the module
    ``X.n``) now."""
    import importlib  # local: hunt.py's import block is line-cited by tests
    import importlib.util

    out: dict[str, Callable[[], Any]] = {}
    for node in _module_level(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        base = node.module or ""
        if node.level:
            base = importlib.util.resolve_name("." * node.level + base, module.__package__)
        for a in node.names:

            def read(base: str = base, attr: str = a.name) -> Any:
                source = importlib.import_module(base)
                if hasattr(source, attr):
                    return getattr(source, attr)
                return importlib.import_module(f"{base}.{attr}")

            out[a.asname or a.name] = read
    return out


def _scope_problem(name: str, scope: frozenset[str]) -> str | None:
    """Why the identity cannot bind the in-scope module ``name`` (None: it can). A call that
    imports or reloads a module at run time (RULE_IDENTITY_DYNAMIC_IMPORT), or a module
    global that is a function or class installed from OUTSIDE ``scope``: not written in an
    in-scope module (a ``__wrapped__`` layer of one counts), and not the very object an
    import statement of the module's own text names (RULE_IDENTITY_UNBOUND: the package
    ``__init__`` or a sibling rule module assigned it, so no hashed text holds its code)."""
    module = sys.modules[name]
    tree = ast.parse(textwrap.dedent(inspect.getsource(module)))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            called = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(
                fn, ast.Attribute) else None  # fmt: skip
            if called in _DYNAMIC_IMPORTS:
                return (
                    f"RULE_IDENTITY_DYNAMIC_IMPORT: {name} calls {called}() (line"
                    f" {node.lineno}): a module loaded at run time is outside the identity"
                )
    imported = _imported_objects(module, tree)
    for attr, value in sorted(vars(module).items()):
        if inspect.ismodule(value) or not (inspect.isroutine(value) or inspect.isclass(value)):
            continue
        chain = _wrap_chain(value) or [value]
        if any(_is_own_code(layer, scope) for layer in chain):
            continue
        if attr in imported and imported[attr]() is value:
            continue
        return (
            f"RULE_IDENTITY_UNBOUND: {name}.{attr} is installed from outside the identity"
            " scope (no import in its module's text names this object)"
        )
    return None


def rule_package_imports(module_name: str) -> list[str]:
    """The modules of ``module_name``'s own package its text imports, transitively, named
    relative to the package (``"._common"``; ``"."`` the ``__init__``): the shared-helper
    modules whose CODE joins the identity of a rule written in ``module_name`` (#2716,
    tau ruling 2026-10-27). A module outside the package (``sibyl.research.hunt``) is not
    one: another module's code stays outside the identity, as before."""
    return [rel for rel, _ in _package_imports(module_name)]


def _own_source(fn: Any) -> str:
    """A plain function's OWN source text: read through its code object, because
    ``inspect.getsource(fn)`` follows ``__wrapped__`` to the innermost function (so a
    ``functools.wraps`` wrapper's body would be read as the wrapped one's). For a function
    with no ``__wrapped__`` the two are the same lines."""
    return inspect.getsource(fn.__code__)


def _wrap_chain(value: Any) -> list[Any] | None:
    """``value`` and each ``__wrapped__`` layer below it, outermost first; None on a cycle
    (or a chain longer than the recursion limit, ``inspect.unwrap``'s own bound)."""
    chain: list[Any] = []
    ids: set[int] = set()
    while True:
        if id(value) in ids or len(chain) > sys.getrecursionlimit():
            return None
        ids.add(id(value))
        chain.append(value)
        value = getattr(value, "__wrapped__", _NO_WRAPPED)
        if value is _NO_WRAPPED:
            return chain


def _is_own_code(value: Any, module: str | frozenset[str]) -> bool:
    """A class defined in ``module``, or a plain function whose code is written in it."""
    if inspect.isclass(value):
        return _in_scope(value.__module__, module)
    return inspect.isfunction(value) and _in_scope(_home(value), module)


def _same_module_code(value: Any, module: str | frozenset[str]) -> Any:
    """``value`` when it is, or WRAPS (through ``__wrapped__``: ``functools.wraps``,
    ``lru_cache``), CODE defined in ``module`` (a plain function or a class), else None.
    This only decides what is ADDITIONALLY bound by its own identity; the module's whole text
    is bound regardless (:func:`rule_ast_digest`). Another module's function or class, a
    module and a builtin get no identity of their own here (their code is not this
    module's; the import statement naming them is in the module text)."""
    if inspect.isclass(value):
        return value if _in_scope(value.__module__, module) else None
    if not callable(value):
        return None
    chain = _wrap_chain(value)
    if chain is None:  # a __wrapped__ cycle
        return None
    return value if any(_is_own_code(layer, module) for layer in chain) else None


def _code_state(code: Any, module: str | frozenset[str], seen: frozenset[int]) -> Any:
    """A reached same-module function or class by its OWN identity (cycle-guarded), or one
    LAYER of a ``__wrapped__`` chain that is not ``module``'s code (review fold F1): an
    ``lru_cache`` wrapper (a C object with no source) or another module's decorator is bound
    by its TYPE NAME only (its code and cache parameters are not this module's code, the
    boundary :func:`_same_module_code` keeps), plus the layer it wraps by its own state."""
    own_class = inspect.isclass(code) and _in_scope(code.__module__, module)
    own_function = not own_class and _is_own_code(code, module)
    kind = "class" if own_class else "function" if own_function else "wrapper"
    if id(code) in seen:
        return {kind: getattr(code, "__qualname__", type(code).__qualname__), "recursive": True}
    inner = seen | {id(code)}
    if own_class:
        return {kind: _class_identity(code, inner)}
    if own_function:
        return {kind: _rule_identity(code, inner)}
    state: dict[str, Any] = {kind: f"{type(code).__module__}.{type(code).__qualname__}"}
    wrapped = getattr(code, "__wrapped__", _NO_WRAPPED)
    if wrapped is not _NO_WRAPPED:
        state["wrapped"] = _code_state(wrapped, module, inner)
    return state


def _bind_globals(
    names: Iterable[str],
    namespace: Mapping[str, Any],
    module: str | frozenset[str],
    seen: frozenset[int],
) -> list[list[Any]]:
    """The globals ``names`` resolves to in ``namespace``, in sorted (canonical) order: a
    same-module function or class by its identity (TRANSITIVELY; additive on top of the
    whole-module text, which stays in the identity: tau ruling 2026-10-25), a constant by
    its type-tagged VALUE (ADR-032 A17: an imported constant is in no AST). A name not in
    ``namespace`` (a builtin), a module, and another module's function or class are skipped
    here (their code is not a value and not this module's; the import naming them is in the
    module text). A same-module helper hidden behind another module's non-wraps decorator
    is skipped here too, and is covered by the module text."""
    bound: list[list[Any]] = []
    for name in sorted(set(names)):
        if name not in namespace:
            continue  # a builtin
        value = namespace[name]
        if inspect.ismodule(value):
            continue
        code = _same_module_code(value, module)
        if code is not None:
            bound.append([name, _code_state(code, module, seen)])
            continue
        if inspect.isclass(value) or inspect.isroutine(value):
            continue  # another module's code
        bound.append([name, _rule_state(value, seen)])
    return bound


class _ClassScopeNames(ast.NodeVisitor):
    """The names a class body loads AT CLASS SCOPE (attribute values, bases, decorators,
    method defaults): a method's body is skipped, its globals come from its code object."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.reads_doc = False  # ``x.__doc__`` or ``"__doc__"`` at class scope

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.names.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.reads_doc |= node.attr == "__doc__"
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        self.reads_doc |= node.value == "__doc__"

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        for d in getattr(node, "decorator_list", ()):
            self.visit(d)
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d)):
            self.visit(default)

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function
    visit_Lambda = _function


def _class_identity(cls: type, seen: frozenset[int]) -> str:
    """A same-module class the rule reaches: its docstring-blind AST, the values of the
    globals its body loads at class scope, and the identity of each method written in its
    source (a plain function, staticmethod, classmethod or property accessor, and each
    layer of a same-module wrapper around one; a method GENERATED from the class's own
    text, e.g. a dataclass ``__init__``, has no file source and is covered by that text).
    Nested classes by their own identity. A class body that reads a docstring as data
    (``__doc__`` at class scope is the class's OWN docstring) refuses."""
    module = inspect.getmodule(cls)
    try:
        source = inspect.getsource(cls)
    except (OSError, TypeError) as exc:
        raise SpecRefused(
            f"the class {cls.__qualname__} the rule reaches has no source ({exc}): the rule's"
            " identity cannot bind it"
        ) from None
    if module is None:
        raise SpecRefused(f"the class {cls.__qualname__} the rule reaches has no module")
    scope = _ClassScopeNames()
    for stmt in ast.parse(textwrap.dedent(source)).body:
        scope.visit(stmt)
    if scope.reads_doc or "__doc__" in scope.names:
        raise SpecRefused(
            f"the rule reads a docstring (__doc__) as data in the class {cls.__qualname__}:"
            " a docstring-blind identity cannot bind it"
        )
    members: list[list[Any]] = []
    for attr in sorted(vars(cls)):
        raw = vars(cls)[attr]
        parts = [raw.fget, raw.fset, raw.fdel] if isinstance(raw, property) else [
            raw.__func__ if isinstance(raw, staticmethod | classmethod) else raw
        ]  # fmt: skip
        for i, part in enumerate(parts):
            if inspect.isclass(part) and part.__module__ == cls.__module__:
                members.append([attr, i, _code_state(part, cls.__module__, seen)])
            elif (
                inspect.isfunction(part) and part.__module__ == cls.__module__
                and not part.__code__.co_filename.startswith("<")
            ):  # fmt: skip
                members.append([attr, i, _code_state(part, cls.__module__, seen)])
    blob = _canonical({
        "class": _ast_text(source),
        "globals": _bind_globals(scope.names, vars(module), cls.__module__, seen),
        "members": members,
    })  # fmt: skip
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _rule_identity(rule: Rule, seen: frozenset[int] = frozenset()) -> str:
    if not inspect.isfunction(rule):
        raise SpecRefused(f"the rule {rule!r} is not a plain function")
    _refuse_docstring_reads(rule.__code__, rule.__qualname__)
    home = _home(rule)
    # the modules of the rule's own package its module imports (#2716): their CODE is the
    # rule's, by ruling, as text below and as reached code in ``scope``
    imports = _package_imports(home) if isinstance(home, str) else []
    scope = frozenset({home, *(name for _, name in imports)})
    if _rule_package(home) is not None:
        # a catalog rule: refuse what the identity cannot bind (tau ruling
        # 2026-10-27, F1-F3 of the #2728 review): a refused spec is safe, a re-used
        # identity is not
        for name in sorted(scope):
            problem = _scope_problem(name, scope)
            if problem:
                raise SpecRefused(problem)
    inner = seen | {id(rule)}
    cells = []
    for name, cell in zip(rule.__code__.co_freevars, rule.__closure__ or (), strict=True):
        try:
            content = cell.cell_contents
        except ValueError:  # an empty cell
            cells.append([name, None])
            continue
        cells.append([name, _rule_state(content, inner)])
    # the WHOLE file the function's code is written in, docstring-blind (tau ruling
    # 2026-10-25: the narrowing to "only what the rule reaches" was reverted): every
    # import, module-level write, decorator and helper in it is code the rule may run
    module_lines, _ = inspect.findsource(rule)
    fields: dict[str, Any] = {
        # its OWN text: a wraps() wrapper's body, never the function it wraps (fold F1)
        "function": _ast_text(_own_source(rule)),
        "module": _ast_text("".join(module_lines)),
        "defaults": _rule_state(list(rule.__defaults__ or ()), seen),
        "kwdefaults": _rule_state(dict(rule.__kwdefaults__ or {}), seen),
        "closure": cells,
        # the globals it loads, through its nested code objects: constants by value (A17),
        # and, ADDITIVELY on top of the module text, same-module helpers and classes by
        # their own identity, transitively (binds what they load: an imported constant)
        "globals": _bind_globals(_global_names(rule.__code__), rule.__globals__, scope, inner),
    }
    if imports:  # absent for a rule in no package: a file rule's identity is unchanged
        fields["imports"] = [
            [rel, _ast_text(inspect.getsource(sys.modules[name]))] for rel, name in imports
        ]
    wrapped = getattr(rule, "__wrapped__", _NO_WRAPPED)
    if wrapped is not _NO_WRAPPED:  # a wrapper: every layer below it, by its own state
        fields["wrapped"] = _code_state(wrapped, scope, inner)
    return hashlib.sha256(_canonical(fields).encode("utf-8")).hexdigest()


def rule_ast_digest(rule: Rule) -> str:
    """The rule's identity, the fingerprint's rule part: sha256 over the docstring-blind AST
    of the rule function's OWN text AND of the WHOLE source module its code is written in
    (every import, module constant, module-level write, decorator and helper is part of the
    rule), plus its ``__defaults__``, ``__kwdefaults__`` and closure cells, and the globals
    it loads: a constant (an imported one too) by its type-tagged VALUE, and, additively on
    top of the module text, a function or class defined in the rule's own module by its
    identity, TRANSITIVELY (so the values a helper loads, e.g. an imported constant, are
    bound too; cycle-guarded). A decorated function (``functools.wraps``: a ``__wrapped__``
    chain) binds EVERY layer: a same-module layer by its own identity, another module's
    layer (``lru_cache``'s C wrapper, an imported decorator) by its type name. A captured
    function is identified by its own identity; a value with no JSON form, a dict with a
    non-string key, or code that reads a docstring as data (``__doc__``), refuses. The
    whole module, not only what the rule reaches (tau ruling 2026-10-25: the narrowing was
    reverted as under-coverage), so adding unrelated code to the module DOES re-key its
    rules (over-coverage, the safe side; narrowing is #2716). No line numbers,
    comments, formatting or docstrings anywhere in the module (tau ruling 2026-10-25), so
    a whitespace, comment or doc edit is not a new fingerprint (ADR-032 A17: over-coverage
    would turn formatting edits into a DoS on the slots). Another module's code, and what
    the rule READS at call time (a file, the environment, a database), are outside the
    identity: a rule's inputs are its declared rows."""
    return _rule_identity(rule)


def rule_digest(rule: Rule) -> str:
    """sha256 of the docstring-blind AST text (:func:`_ast_text`) of each Python-function
    layer of the rule's ``__wrapped__`` chain, innermost first, newline-joined (an
    undecorated rule: its one function, exactly the pre-fold value), as a spec's
    ``signal.rule_digest`` declares it: a comment, formatting or docstring edit is the same
    digest (tau ruling 2026-10-25), any code edit, a decorator's wrapper body included (fold
    F1), a new one. A layer with no Python source (a C wrapper) contributes nothing."""
    chain = _wrap_chain(rule)
    if chain is None:
        raise SpecRefused("the rule's __wrapped__ chain is a cycle")
    layers = [layer for layer in reversed(chain) if inspect.isfunction(layer)]
    texts = [_ast_text(_own_source(layer)) for layer in layers]
    return hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


#: The spec fields that can change a trade (ADR-032 A17), with the rule's AST and the
#: card's window id. Prose (name, mechanism, provenance) is excluded.
TRADE_FIELDS = ("domain", "population", "decision_time", "signal", "trade_rule", "unit", "bar")


def fingerprint_definition(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, kind: str = "validate"
) -> dict[str, Any]:
    signal = dict(spec.get("signal") or {})
    signal.pop("rule_digest", None)  # the AST below is the rule's identity
    out: dict[str, Any] = {k: spec.get(k) for k in TRADE_FIELDS}
    out["signal"] = signal
    out["rule_ast"] = rule_ast_digest(rule)
    # A forward look's identity excludes the window id (ADR-032 B11): one forward look per
    # fingerprint per (domain, season), whichever window the spec came through.
    out["window_id"] = card.get("window_id") if kind == "validate" else None
    out["season_id"] = card.get("season_id")
    out["kind"] = kind
    canonical: dict[str, Any] = json.loads(_canonical(out))  # sorted keys, no formatting
    return canonical


def spec_fingerprint(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, kind: str = "validate"
) -> str:
    """The spec's identity in the ledger: one validate per fingerprint, any trade edit a
    new one (counted again), a prose or formatting edit the same one."""
    domain = str(spec.get("domain") or "")
    return subject_fingerprint(
        subject_kind=HUNT_SUBJECT_KIND,
        domain=domain,
        definition=fingerprint_definition(spec, card, rule, kind),
    )


def spec_digest(spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule) -> str:
    """sha256 over the spec, the frozen card and the rule's SOURCE: the frozen artifact's
    byte-identity (two runs of one spec reproduce it), distinct from the fingerprint."""
    blob = _canonical({"spec": spec, "card": card, "rule_source": rule_source(rule)})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── the GENERATOR fingerprint (audit gap 11): the key the ledger buries by ──────────
# Moved here from hunt_spec (whose spec_fingerprint delegates to it; the import direction is
# hunt_spec -> hunt, PLAN §20) so the charge rows can carry it: the harness fingerprint
# above keys a row, this one names the IDEA the row spent alpha on, the same key the
# generator stage's V2 (``GRAVEYARD_FINGERPRINT``) checks. Its values did not move (pinned).

#: The ``reason_detail`` field every charge row (and every look verdict row) carries:
#: :func:`generator_fingerprint` of the spec, window_id and season_id None.
GENERATOR_FINGERPRINT = "generator_fingerprint"

_OPERATOR_SPACE_RE = re.compile(r" ?([^\w ]) ?")


def generator_canonical_value(value: Any) -> Any:
    """Fingerprint canonical form: an integral float is its int (``3.0`` -> ``3``; a bool
    stays a bool); a string is stripped, its internal whitespace runs collapsed to one
    space, and whitespace beside a non-word character dropped (``a <= 120`` ==
    ``a<=120``; ``a b`` stays distinct from ``ab``); mappings and lists recurse."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, str):
        return _OPERATOR_SPACE_RE.sub(r"\1", " ".join(value.split()))
    if isinstance(value, Mapping):
        return {str(k): generator_canonical_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [generator_canonical_value(v) for v in value]
    return str(value)


def generator_fingerprint_definition(
    spec: Mapping[str, Any], *, window_id: str | None = None, season_id: str | None = None
) -> dict[str, Any]:
    """The harness's fingerprint definition MINUS ``rule_ast``, canonicalised: the
    :data:`TRADE_FIELDS`, ``signal`` without ``rule_digest``, ``window_id``, ``season_id``
    and ``kind`` (always ``"validate"``). It is NOT the harness's key: the rule's AST does
    not exist at the generator stage, values are canonicalised
    (:func:`generator_canonical_value`) so a ``3.0`` for ``3`` or a whitespace edit cannot
    resubmit a dead spec, and the ledger's key takes window_id and season_id None (a spec
    is one idea whichever window it was charged through). A signal that is not a mapping
    is kept as-is (two of them never collide on ``{}``)."""
    raw_signal = spec.get("signal")
    signal: Any = raw_signal
    if isinstance(raw_signal, Mapping):
        signal = {k: v for k, v in raw_signal.items() if k != "rule_digest"}
    out: dict[str, Any] = {k: spec.get(k) for k in TRADE_FIELDS}
    out["signal"] = signal
    out["window_id"] = window_id
    out["season_id"] = season_id
    out["kind"] = "validate"
    canonical: dict[str, Any] = json.loads(
        json.dumps(
            generator_canonical_value(out), sort_keys=True, separators=(",", ":"), default=str
        )
    )
    return canonical


def generator_fingerprint(
    spec: Mapping[str, Any], *, window_id: str | None = None, season_id: str | None = None
) -> str:
    """``verdicts.subject_fingerprint`` of :func:`generator_fingerprint_definition` (prose
    excluded). Called with no window or season it is the ledger's key
    (:data:`GENERATOR_FINGERPRINT`), the one V2 checks."""
    return subject_fingerprint(
        subject_kind=HUNT_SUBJECT_KIND,
        domain=str(spec.get("domain") or ""),
        definition=generator_fingerprint_definition(spec, window_id=window_id, season_id=season_id),
    )


# ── shared spec predicates (audit #12): hunt_spec.spec_problems imports these ──────
# The import direction is hunt_spec -> hunt, never the reverse (PLAN §20): the harness is
# the authority, and the generator-stage validator calls the SAME predicates freeze does.


def real_number(x: Any) -> TypeGuard[float]:
    """A finite int or float, never a bool."""
    return isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x)


_real = real_number


def rho_ok(rho: Any) -> bool:
    """``calibration.rho``: a finite number in [0, 1] (ADR-032 A23)."""
    return real_number(rho) and 0.0 <= rho <= 1.0


def trades_per_cluster_ok(tpc: Any) -> bool:
    """``calibration.trades_per_cluster``: an int >= 1, never a bool or a float."""
    return type(tpc) is int and tpc >= 1


def quote_max_age_ok(age: Any) -> bool:
    """``decision_time.quote_max_age_s``: a finite number > 0."""
    return real_number(age) and age > 0


def spec_mapping_ok(value: Any) -> bool:
    """A spec field the harness reads as a mapping: empty/absent, or a mapping."""
    return not value or isinstance(value, Mapping)


def max_net_margin_c(hi: int, size: int, slip: int) -> float:
    """The harness's float feasibility margin, ``100 - hi - fee(hi)/size - slippage``."""
    return 100 - hi - kalshi_fee_cents(hi, size) / size - slip


def _calibration_problems(spec: Mapping[str, Any]) -> list[str]:
    """ADR-032 A23: the simulation's inputs, each refused when it is not what (c)/(d) can
    simulate (a band of integer cents in 1..99, lo <= hi; rho in [0, 1]; >= 1 trade per
    cluster)."""
    out: list[str] = []
    cal = spec.get("calibration") or {}
    band = cal.get("price_band") if isinstance(cal, Mapping) else None
    if not (
        isinstance(band, Sequence) and not isinstance(band, str) and len(band) == 2
        and all(type(x) is int and 1 <= x <= 99 for x in band) and band[0] <= band[1]
    ):  # fmt: skip
        out.append(
            f"calibration.price_band {band!r} is not [lo, hi] integer cents in 1..99, lo <= hi"
        )
    rho = cal.get("rho", 0.0) if isinstance(cal, Mapping) else None
    if not rho_ok(rho):
        out.append(f"calibration.rho {rho!r} is not a number in [0, 1]")
    tpc = cal.get("trades_per_cluster", 1) if isinstance(cal, Mapping) else None
    if not trades_per_cluster_ok(tpc):
        out.append(f"calibration.trades_per_cluster {tpc!r} is not an int >= 1")
    age = (spec.get("decision_time") or {}).get("quote_max_age_s", QUOTE_MAX_AGE_S_DEFAULT)
    if not quote_max_age_ok(age):
        out.append(f"decision_time.quote_max_age_s {age!r} is not a positive number")
    return out


#: The spec fields read as mappings: any other shape is a refusal line, never a crash.
_SPEC_MAPPINGS = ("decision_time", "unit", "trade_rule", "signal", "provenance")


def freeze_problems(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, rule_ref: str | None = None,
    *, today: date | None = None, kind: str = "validate",
) -> list[str]:  # fmt: skip
    """Why the harness refuses to freeze a spec (empty: it may be frozen). PLAN §4 and
    ADR-032 §6, §1. ``rule_ref`` is the rule the caller actually loaded (the CLI's
    ``--rule``): the spec must name it in ``signal.rule_ref``. With ``today``, a data-seen
    range may not end after it. A problem starting ``UNDECIDABLE_AT_FREEZE`` is a §6 refusal
    (the graveyard row). A validate card names its ``window_id`` and ``holdout``; a
    ``kind='forward'`` card may name neither (a forward charge reads no window, and its
    fingerprint excludes one, B11), and one that names either is checked as a validate's."""
    shapes = [
        f"spec.{k} {spec.get(k)!r} is not a mapping"
        for k in _SPEC_MAPPINGS if not spec_mapping_ok(spec.get(k))
    ]  # fmt: skip
    if card.get("holdout") and not isinstance(card.get("holdout"), Mapping):
        shapes.append(f"the card's holdout {card.get('holdout')!r} is not a mapping {{start, end}}")
    if shapes:  # every check below reads these as mappings
        return shapes
    steered = _crypto_steering_problems(spec, card)
    if steered:  # first, and alone: refused before every other check, so no row of any kind
        return steered
    problems: list[str] = []
    if spec.get("spec_version") != SPEC_VERSION:
        problems.append(f"spec_version is not {SPEC_VERSION}")
    if spec.get("domain") not in HUNT_DOMAINS:
        problems.append(f"domain {spec.get('domain')!r} is not in the closed domain set")
    if not spec.get("venue_terms_checked"):
        problems.append("venue_terms_checked is empty")
    bar = spec.get("bar") or {}
    if not isinstance(bar, Mapping) or not bar:
        problems.append("no bar")
        bar = {}
    elif any(k in bar for k in ("incumbent", "vs_model", "baseline_model")):
        problems.append("the bar is compared against an incumbent model")
    if bar.get("test") not in TESTS:
        problems.append(f"bar.test {bar.get('test')!r} is not one of {sorted(TESTS)}")
    # H0 is a mean <= 0: a bar below 0 passes boundary nulls far above alpha (ADR-032 A5;
    # 0.39 vs 0.022 at alpha_1 with -10), so it is a real number >= 0, and exactly 0 for the
    # exact test, whose bound is per CLUSTER, not per contract (A24).
    lb_bar = bar.get("lb_gt_c")
    if not (_real(lb_bar) and lb_bar >= 0):
        problems.append(f"bar.lb_gt_c {lb_bar!r} is not a real number >= 0")
    elif bar.get("test") == EXACT_TEST and lb_bar != 0:
        problems.append(f"bar.lb_gt_c must be 0 for {EXACT_TEST} (its bound is per cluster)")
    if not str(((spec.get("unit") or {}).get("cluster")) or ""):
        problems.append("unit.cluster (the cluster key) is not declared")
    if bar.get("test") == BOOTSTRAP_TEST and (spec.get("unit") or {}).get("stat") != RATIO_STAT:
        problems.append(
            f"unit.stat must be {RATIO_STAT!r}: the bootstrap-t tests cents per contract, never"
            " the raw mean of cluster sums against a per-contract target"
        )
    for number in card.get("numbers") or []:
        if not isinstance(number, Mapping) or not number.get("cite"):
            problems.append(f"card number {number!r} is uncited")
    effects = spec.get("detectable_effect") or []
    for e in effects:
        decidable = isinstance(e, Mapping) and e.get("decidable") is True
        if decidable and type(e.get("n_clusters")) is not int:
            problems.append(f"detectable_effect n_clusters {e.get('n_clusters')!r} is not an int")
    inflation = 1.0
    domain = str(spec.get("domain") or "")
    if domain in KAPPA_DOMAINS:
        # A card with no certified map has no inflation to count n at: freeze refuses that
        # card before any charge (_cluster_detail), preflight before any calibration.
        with contextlib.suppress(SpecRefused):
            inflation = floor_inflation(domain, card)
        if bar.get("test") == EXACT_TEST:
            problems.append(
                f"bar.test {EXACT_TEST!r}: a {domain} charge is inflated by its cluster map's"
                f" variance inflation, and the exact failure bound has no SE to inflate"
            )
    if not any(
        isinstance(e, Mapping) and e.get("decidable") is True
        and hunt_clusters.effective_clusters(int(e.get("n_clusters") or 0), inflation)
        >= CLUSTER_FLOOR
        for e in effects
    ):  # fmt: skip
        problems.append(
            f"{UNDECIDABLE_AT_FREEZE}: detectable_effect has no decidable n at the"
            f" {CLUSTER_FLOOR}-cluster floor"
            + ("" if inflation == 1.0 else f" (n / {inflation:.4g}, the variance inflation)")
        )
    trade = spec.get("trade_rule") or {}
    slip = trade.get("slippage_c", SLIPPAGE_BUFFER_CENTS)
    if type(slip) is not int or slip < SLIPPAGE_BUFFER_CENTS:
        problems.append(f"trade_rule.slippage_c must be an int >= {SLIPPAGE_BUFFER_CENTS} cents")
    size = trade.get("size", 1)
    if type(size) is not int or size < 1:
        problems.append("trade_rule.size must be a positive int")
    problems += decision_time_problems(spec)
    declared_ref = (spec.get("signal") or {}).get("rule_ref")
    if declared_ref is None:
        problems.append("signal.rule_ref is required (PLAN §4): the rule the spec is judged with")
    elif declared_ref != rule_ref:
        problems.append(f"signal.rule_ref {declared_ref!r} is not the rule loaded ({rule_ref!r})")
    for item in (spec.get("provenance") or {}).get("inspired_by_data_seen") or []:
        if not (isinstance(item, Mapping) and item.get("start") and item.get("end")):
            # M14: a free-text "data seen" entry cannot be checked against the holdout, so
            # it is refused, never skipped (skipping it admitted PLAN §4's own example).
            problems.append(
                f"inspired_by_data_seen entry {item!r} is not a {{start, end}} date range"
            )
            continue
        try:
            _, seen_end = iso_range(item, "inspired_by_data_seen entry")
        except SpecRefused as exc:
            problems.append(exc.reason)
            continue
        if today is not None and seen_end > today.isoformat():
            problems.append(
                f"inspired_by_data_seen entry ends {seen_end}, after today {today.isoformat()}:"
                " data not yet seen cannot have inspired a spec"
            )
    target = spec.get("target_effect_c")
    if (
        not isinstance(target, int | float)
        or isinstance(target, bool)
        or not 0 < target <= TARGET_CAP_C
    ):
        problems.append(f"target_effect_c must be in (0, {TARGET_CAP_C}] cents")
    calibration = _calibration_problems(spec)
    problems += calibration
    if (
        not calibration and bar.get("test") == BOOTSTRAP_TEST and _real(target)
        and type(size) is int and size >= 1 and type(slip) is int
    ):  # fmt: skip
        # ADR-032 §6 feasibility: the target must fit the contract's maximum net margin at the
        # band's dearest price, 100 - hi - fee(hi)/size - slippage; else the rule is
        # near-riskless and its test is the exact one.
        hi = int(spec["calibration"]["price_band"][1])
        margin = max_net_margin_c(hi, size, slip)
        if target > margin:
            problems.append(
                f"{UNDECIDABLE_AT_FREEZE}: target_effect_c {target} exceeds the maximum net"
                f" margin {margin:.4g}c at {hi}c: near-riskless: use the exact test"
            )
    declared = (spec.get("signal") or {}).get("rule_digest")
    if declared is not None and declared != rule_digest(rule):
        problems.append("signal.rule_digest is not the rule's source digest")
    # The definition hashes these card ids RAW while the charge row records them as text
    # (``_claim``'s ``str(...)``): a non-text id (an int 7) would validate, then a forward
    # promotion restoring the recorded "7" would hash differently (review 3). Text only.
    for id_field in ("window_id", "season_id"):
        value = card.get(id_field)
        if value is not None and not (isinstance(value, str) and value):
            problems.append(f"card.{id_field} {value!r} is not a non-empty string")
    hold = card.get("holdout") or {}
    if kind == "forward" and not card.get("window_id") and not hold:
        pass  # a forward card naming no window: nothing to check (tau 2026-10-23, B1)
    elif not card.get("window_id") or not hold.get("start") or not hold.get("end"):
        problems.append("the card names no window_id or holdout {start, end}")
    else:
        try:
            iso_range(hold, "the card's holdout")
        except SpecRefused as exc:
            problems.append(exc.reason)
    return problems


def _crypto_steering_problems(spec: Mapping[str, Any], card: Mapping[str, Any]) -> list[str]:
    """The crypto holdout steering ban over the spec and card this freeze serializes
    (``hunt_crypto_steering.freeze_problems``, ADR-032 Amendment 2026-10-29 (c)); ``[]``
    for any other domain."""
    from sibyl.research import hunt_crypto_steering  # noqa: PLC0415 — crypto-side, lazy

    return hunt_crypto_steering.freeze_problems(spec, card, canonical=_canonical)


def quote_max_age(spec: Mapping[str, Any]) -> float:
    """The spec's ``decision_time.quote_max_age_s``, else the ADR default (120 s)."""
    raw = (spec.get("decision_time") or {}).get("quote_max_age_s", QUOTE_MAX_AGE_S_DEFAULT)
    return float(raw)


def declared_size(spec: Mapping[str, Any]) -> int:
    """``trade_rule.size``: the contracts every trade the rule makes must be (ADR-032 §6)."""
    return int((spec.get("trade_rule") or {}).get("size", 1))


def decision_time_problems(spec: Mapping[str, Any]) -> list[str]:
    """Why the spec's ``decision_time`` (and the fill it implies) is not its domain's
    canonical shape (:data:`DECISION_TIME_SHAPES`; empty: it is). The ONE check: freeze runs
    it, and the cycle's spec_validate calls it. Fail closed: a missing or extra key, an
    unknown domain, another anchor or offset, a freshness cap outside its bound, or a
    ``trade_rule.fill_mode`` other than the domain's are each a problem."""
    dt = spec.get("decision_time")
    if not isinstance(dt, Mapping):
        return [
            f"decision_time {dt!r} is not a mapping {{{', '.join(sorted(DECISION_TIME_KEYS))}}}"
        ]
    out: list[str] = []
    missing, extra = sorted(DECISION_TIME_KEYS - set(dt)), sorted(set(dt) - DECISION_TIME_KEYS)
    if missing or extra:
        out.append(f"decision_time keys must be exactly {sorted(DECISION_TIME_KEYS)}"
                   f" (missing {missing}, not implemented {extra})")  # fmt: skip
    age = dt.get("quote_max_age_s")
    if not (type(age) is int and age > 0):
        out.append(f"decision_time.quote_max_age_s {age!r} is not an int > 0 seconds")
    domain = spec.get("domain")
    shape = DECISION_TIME_SHAPES.get(domain) if isinstance(domain, str) else None
    if shape is None:
        return [*out, f"domain {domain!r} has no decision_time shape"
                      f" (only {sorted(DECISION_TIME_SHAPES)})"]  # fmt: skip
    anchor, offset, mode = shape
    if dt.get("anchor") != anchor:
        out.append(f"decision_time.anchor {dt.get('anchor')!r} is not {domain}'s {anchor!r}")
    off = dt.get("offset_s")
    if not (type(off) is int and off == offset):
        out.append(f"decision_time.offset_s {off!r} is not {domain}'s {offset}")
    if anchor == TRIGGER_ANCHOR and type(age) is int and age > TRIGGER_MAX_AGE_S:
        out.append(f"decision_time.quote_max_age_s {age} exceeds {TRIGGER_MAX_AGE_S} s for a"
                   " trigger-quote fill")  # fmt: skip
    trade = spec.get("trade_rule")
    declared = trade.get("fill_mode") if isinstance(trade, Mapping) else None
    if declared != mode:
        out.append(f"trade_rule.fill_mode {declared!r} is not {domain}'s {mode!r}")
    size = trade.get("size") if isinstance(trade, Mapping) else None
    if mode is not None and not (type(size) is int and size == 1):
        out.append(f"trade_rule.size {size!r} must be declared as 1 contract for {domain}'s"
                   f" fill_mode {mode!r}")  # fmt: skip
    out += pick_one_problems(spec)
    return out


def pick_one_problems(spec: Mapping[str, Any]) -> list[str]:
    """``trade_rule.pick_one``: required, one of :data:`PICK_ONE_MODES`, for a domain in
    :data:`PICK_ONE_DOMAINS`; absent for any other (a key the harness never applies there
    would be fingerprinted but never run)."""
    trade = spec.get("trade_rule")
    has = isinstance(trade, Mapping) and "pick_one" in trade
    pick = trade.get("pick_one") if isinstance(trade, Mapping) else None
    if spec.get("domain") in PICK_ONE_DOMAINS:
        if not (isinstance(pick, str) and pick in PICK_ONE_MODES):
            return [
                f"trade_rule.pick_one {pick!r} is not one of {list(PICK_ONE_MODES)}"
                f" (required for {spec.get('domain')}: one exposure unit per event)"
            ]
        return []
    if has:
        return [f"trade_rule.pick_one {pick!r} is never applied for domain"
                f" {spec.get('domain')!r} (only {sorted(PICK_ONE_DOMAINS)})"]  # fmt: skip
    return []


def fills_at_trigger(spec: Mapping[str, Any]) -> bool:
    """The spec's anchor implies the trigger-quote fill (weather's ``quote_observed_at``;
    :func:`decision_time_problems` refuses it in any other domain)."""
    dt = spec.get("decision_time")
    return isinstance(dt, Mapping) and dt.get("anchor") == TRIGGER_ANCHOR


def size_unverified(spec: Mapping[str, Any]) -> bool:
    """The spec DECLARES the size-agnostic fill mode (``trade_rule.fill_mode =
    "size_unverified"``; freeze refuses it at any size but 1). Never inferred from data."""
    trade = spec.get("trade_rule")
    return isinstance(trade, Mapping) and trade.get("fill_mode") == FILL_MODE_SIZE_UNVERIFIED


def _unverified_detail(spec: Mapping[str, Any]) -> dict[str, Any]:
    """What a charge or verdict row adds for the mode: ``{"size_unverified": True}``, or
    nothing (a sized spec's rows are byte-for-byte what they were)."""
    return {"size_unverified": True} if size_unverified(spec) else {}


#: Whether a crypto charge's cluster floor and SE consume the map's ``κ · DE_ub``
#: (:func:`hunt_clusters.effective_clusters` in :func:`declared_ns` / :func:`freeze_problems`,
#: :func:`hunt_clusters.inflated_se` in :func:`inflated_live_bound`). While False, a charge
#: under a certified crypto map refused ``KAPPA_UNCONSUMED`` rather than count days as
#: independent; an AST test holds the flag to both calls.
CRYPTO_KAPPA_CONSUMED = True


def _cluster_detail(domain: str, card: Mapping[str, Any]) -> dict[str, Any]:
    """What a weather or crypto charge row adds for the card's cluster partition (the
    packet data card's ``cluster_partition`` block): ``{"cluster_partition": {name, file,
    sha256}}``, re-read from the committed map (crypto's sha256 also pins the block length;
    a crypto map whose ``certified`` is false refuses, its 24 being a placeholder; a
    certified one adds its ``kappa``, ``de_ub`` and their product, and refuses
    ``KAPPA_UNCONSUMED`` until :data:`CRYPTO_KAPPA_CONSUMED`).
    A charge is irrevocable, so such a card naming no partition, a map changed since the
    packet, or any partition but the domain's :data:`hunt_clusters.FREEZE_PARTITIONS` entry
    refuses (a look under it could only refuse, or would count a unit nobody pre-committed).
    Other domains: nothing, as before."""
    freeze = hunt_clusters.FREEZE_PARTITIONS.get(domain)
    if freeze is None:
        return {}
    block = card.get("cluster_partition")
    if block is None:
        raise SpecRefused(f"the {domain} card names no cluster_partition (the packet's)")
    try:
        partition = hunt_clusters.from_record(block)
    except (hunt_clusters.ClusterKeyError, OSError, ValueError) as exc:
        raise SpecRefused(f"the card's cluster_partition: {exc}") from None
    if partition.name != freeze:
        raise SpecRefused(
            f"the card's cluster_partition {partition.name!r} is not the freeze partition"
            f" {freeze!r} (others are respec sensitivity only)"
        )
    if partition.certified is False:
        raise SpecRefused(
            f"the card's cluster_partition {partition.name!r} block_h {partition.block_h} is not"
            " certified (scripts/hunt/crypto_block_rho.py): no fallback block length"
        )
    inflation = partition.variance_inflation
    if inflation is None:
        return {"cluster_partition": hunt_clusters.record(partition)}
    if not CRYPTO_KAPPA_CONSUMED:
        raise SpecRefused(
            f"KAPPA_UNCONSUMED: the card's cluster_partition {partition.name!r} pins a variance"
            f" inflation kappa * de_ub = {partition.kappa} * {partition.de_ub} = {inflation},"
            " and the cluster floor and SE do not consume it yet"
        )
    return {
        "cluster_partition": {
            **hunt_clusters.record(partition),
            "kappa": partition.kappa,
            "de_ub": partition.de_ub,
            "variance_inflation": inflation,
        }
    }


#: The weather quote source kinds a packet declares (``data_card.wx_quotes_source.kind``;
#: a card declaring none was built from the ledger export).
QUOTE_SOURCE_LEDGER, QUOTE_SOURCE_V4 = "ledger_export", "v4_book_replay"
#: The crypto FORWARD quote source (crypto plan step 6): the crypto recorder's book replayed
#: (``scripts/hunt/crypto_book_extract.py``, ``hunt_crypto_forward``), declared on a crypto
#: packet's ``data_card.crypto_quotes_source``.
QUOTE_SOURCE_CRYPTO_REPLAY = "crypto_book_replay"
#: The crypto look's verdict export (``venue_determination``, ``domain='crypto'``).
VERDICT_SQL_CRYPTO = "crypto_export_verdicts.sql"
#: The weather verdict exports a packet may run (``build_packets``' committed SQL names).
VERDICT_SQL_LEDGER, VERDICT_SQL_WX20 = "wx_export_verdicts.sql", "wx20_export_verdicts.sql"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def crypto_series(raw: Any) -> list[str] | str:
    """A crypto source's series as a sorted list, or why it is not one: required (no
    default, so a block of the old shape refuses), a non-empty list of distinct venue
    series tickers (upper-case alphanumeric). Compared as a set: order never matters, a
    duplicate refuses."""
    if not (isinstance(raw, list) and raw):
        return f"series {raw!r} is not a non-empty list (required, no default)"
    if not all(isinstance(s, str) and s.isalnum() and s.isupper() for s in raw):
        return f"series {raw!r} are not venue series tickers"
    if len(set(raw)) != len(raw):
        return f"series {raw!r} lists a series twice"
    return sorted(raw)


def _crypto_source_detail(card: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """What a crypto charge records of the packet's ``crypto_quotes_source`` (crypto plan
    step 6): ``kind`` ``crypto_book_replay``, the view's build parameters (``cadence_s``,
    ``k_bands``, ``anchor_public_lag_s``: the look rebuilds with them and refuses on a
    change) and the extract's file and sha256 (provenance only: a look reads new data). A
    FORWARD charge must declare it (its look reads the recorder); a validate charge reads
    the backfill holdout and records it only when declared."""
    from sibyl.research import hunt_crypto  # noqa: PLC0415 — hunt_crypto imports hunt

    quotes = card.get("crypto_quotes_source")
    if quotes is None:
        if kind == "forward":
            raise SpecRefused("a crypto forward card declares no crypto_quotes_source")
        return {}
    if not isinstance(quotes, Mapping):
        raise SpecRefused(f"the card's crypto_quotes_source {quotes!r} is not a mapping")
    if quotes.get("kind") != QUOTE_SOURCE_CRYPTO_REPLAY:
        raise SpecRefused(f"the card's crypto_quotes_source kind {quotes.get('kind')!r} is not"
                          f" {QUOTE_SOURCE_CRYPTO_REPLAY!r}")  # fmt: skip
    cadence, k, lag = (
        quotes.get("cadence_s"),
        quotes.get("k_bands"),
        quotes.get("anchor_public_lag_s"),
    )
    if not (type(cadence) is int and 60 <= cadence <= 3600 and cadence % 60 == 0):
        raise SpecRefused(f"the card's crypto_quotes_source cadence_s {cadence!r} is not whole"
                          " minutes in [60, 3600]")  # fmt: skip
    if not (type(k) is int and k >= 0):
        raise SpecRefused(f"the card's crypto_quotes_source k_bands {k!r} is not an int >= 0")
    if not (type(lag) is int and lag == hunt_crypto.ANCHOR_PUBLIC_LAG_S):
        raise SpecRefused(f"the card's crypto_quotes_source anchor_public_lag_s {lag!r} is not"
                          f" {hunt_crypto.ANCHOR_PUBLIC_LAG_S}")  # fmt: skip
    if not (
        isinstance(quotes.get("extract_sha256"), str) and _SHA256.match(quotes["extract_sha256"])
    ):
        raise SpecRefused(f"the card's crypto_quotes_source extract_sha256"
                          f" {quotes.get('extract_sha256')!r} is not a sha256")  # fmt: skip
    if not (isinstance(quotes.get("extract_file"), str) and quotes["extract_file"]):
        raise SpecRefused("the card's crypto_quotes_source names no extract_file")
    series = crypto_series(quotes.get("series"))
    if isinstance(series, str):
        raise SpecRefused(f"the card's crypto_quotes_source {series}")
    return {
        "crypto_quotes_source": {
            "kind": QUOTE_SOURCE_CRYPTO_REPLAY, "extract_file": quotes["extract_file"],
            "extract_sha256": quotes["extract_sha256"], "cadence_s": cadence, "k_bands": k,
            "anchor_public_lag_s": lag, "series": series,
        },
        "crypto_verdicts_source": {"sql": VERDICT_SQL_CRYPTO},
    }  # fmt: skip


def _provenance_detail(
    spec: Mapping[str, Any], kind: str, cycle_run_dir: Path | None
) -> dict[str, Any]:  # fmt: skip
    """What a crypto charge records of the cycle its spec came from
    (``hunt_crypto_provenance.charge_detail``); ``{}`` for any other domain."""
    from sibyl.research import hunt_crypto_provenance  # noqa: PLC0415 — it imports hunt

    return hunt_crypto_provenance.charge_detail(spec, kind, cycle_run_dir)


def _source_detail(domain: str, card: Mapping[str, Any], kind: str = "validate") -> dict[str, Any]:
    """What a weather charge records of the packet's quote and verdict sources (tau
    2026-10-23, B2): the look reads its rows from the same KIND of source, built with the
    same parameters. A ledger-export packet declares neither block: ``{"kind":
    "ledger_export"}`` and the ledger verdict export. A v4 packet declares both: its build
    parameters (``cadence_s``, ``max_ttc_h``, the venue clock snapshot's sha256) and its
    extract file and sha256 (provenance only: a look reads new data), and the verdict
    export it ran. Anything else refuses. Crypto: :func:`_crypto_source_detail`. Other
    domains: nothing."""
    if domain == "crypto":
        return _crypto_source_detail(card, kind)
    if domain != "weather":
        return {}
    quotes, verdicts = card.get("wx_quotes_source"), card.get("wx_verdicts_source")
    if quotes is None:
        if verdicts is not None:
            raise SpecRefused("the card declares a wx_verdicts_source with no wx_quotes_source")
        return {"wx_quotes_source": {"kind": QUOTE_SOURCE_LEDGER},
                "wx_verdicts_source": {"sql": VERDICT_SQL_LEDGER}}  # fmt: skip
    if not isinstance(quotes, Mapping):
        raise SpecRefused(f"the card's wx_quotes_source {quotes!r} is not a mapping")
    if quotes.get("kind") != QUOTE_SOURCE_V4:
        raise SpecRefused(f"the card's wx_quotes_source kind {quotes.get('kind')!r} is not"
                          f" {QUOTE_SOURCE_V4!r}")  # fmt: skip
    cadence, ttc = quotes.get("cadence_s"), quotes.get("max_ttc_h")
    if not (type(cadence) is int and cadence > 0 and cadence % 60 == 0):
        raise SpecRefused(f"the card's wx_quotes_source cadence_s {cadence!r} is not whole minutes")
    if not (_real(ttc) and ttc > 0):
        raise SpecRefused(f"the card's wx_quotes_source max_ttc_h {ttc!r} is not a number > 0")
    for key in ("extract_sha256", "clock_source_sha256"):
        if not (isinstance(quotes.get(key), str) and _SHA256.match(quotes[key])):
            raise SpecRefused(f"the card's wx_quotes_source {key} {quotes.get(key)!r} is not a"
                              " sha256")  # fmt: skip
    if not (isinstance(quotes.get("extract_file"), str) and quotes["extract_file"]):
        raise SpecRefused("the card's wx_quotes_source names no extract_file")
    if not isinstance(verdicts, Mapping) or verdicts.get("sql") not in (
        VERDICT_SQL_LEDGER, VERDICT_SQL_WX20
    ):  # fmt: skip
        raise SpecRefused(f"the card's wx_verdicts_source {verdicts!r} names no verdict export")
    table = verdicts.get("research_table")
    if not (isinstance(table, str) and table):
        raise SpecRefused("the card's wx_verdicts_source names no research_table")
    return {
        "wx_quotes_source": {
            "kind": QUOTE_SOURCE_V4, "extract_file": quotes["extract_file"],
            "extract_sha256": quotes["extract_sha256"], "cadence_s": cadence,
            "max_ttc_h": float(ttc), "clock_source_sha256": quotes["clock_source_sha256"],
        },
        "wx_verdicts_source": {"sql": verdicts["sql"], "research_table": table},
    }  # fmt: skip


def spec_buffer(spec: Mapping[str, Any]) -> int:
    """``trade_rule.slippage_c``: the slippage buffer in cents per contract (default and
    floor 1, the pre-registered buffer)."""
    return int((spec.get("trade_rule") or {}).get("slippage_c", SLIPPAGE_BUFFER_CENTS))


def declared_n(spec: Mapping[str, Any]) -> int:
    """The smallest decidable ``detectable_effect`` n at the cluster floor (the default n a
    calibration key is built at; freeze sizes the committed n with :func:`_size_n`)."""
    return declared_ns(spec)[0]


# ── controls (a) and (b): every invocation, on the TRAIN slice ─────────────────


def venue_identity_rule(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
    """Control (a): signal = the market's own mid. Buys YES when mid exceeds the YES ask,
    NO when 100 - mid exceeds the NO ask: never, on any uncrossed book."""
    out: list[tuple[str, str, int]] = []
    for r in rows:
        mid = r.quote.mid
        if mid is None:
            continue
        yes_ask, _ = r.quote.ask("YES")
        no_ask, _ = r.quote.ask("NO")
        if yes_ask is not None and mid > yes_ask:
            out.append((r.ticker, "YES", 1))
        elif no_ask is not None and 100 - mid > no_ask:
            out.append((r.ticker, "NO", 1))
    return out


def oracle_rule(outcomes: Mapping[str, str], *, max_ask: int = 95) -> Rule:
    """Control (b): reads the verdict and buys the settled side at size 1 wherever its
    visible ask leaves room after fee and buffer (``max_ask``)."""

    def _oracle(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
        out = []
        for r in rows:
            side = outcomes.get(r.ticker)
            if side not in SIDES:
                continue
            ask, _ = r.quote.ask(side)
            if ask is not None and ask <= max_ask:
                out.append((r.ticker, side, 1))
        return out

    return _oracle


@dataclass(frozen=True)
class ControlResult:
    name: str
    ok: bool
    detail: str


def controls_ab(
    book: Book, outcomes: Mapping[str, str], *, quote_max_age_s: float, test: str, b: int,
    buffer: int = SLIPPAGE_BUFFER_CENTS, size_unverified: bool = False,
    fill_at_trigger: bool = False, domain: str, pick_one: str | None = None,
) -> list[ControlResult]:  # fmt: skip
    """(a) the venue-identity spec makes 0 trades and FAILs; (b) the oracle PASSes. Both at
    alpha 0.05 on the TRAIN slice, with the spec's own test, scored as the spec's own rule
    is (:func:`rule_fills` at ``domain`` / ``pick_one``)."""
    a = judge(
        venue_identity_rule, book, outcomes, test=test, alpha=0.05, b=b, lb_gt_c=0.0,
        quote_max_age_s=quote_max_age_s, buffer=buffer, size_unverified=size_unverified,
        fill_at_trigger=fill_at_trigger, domain=domain, pick_one=pick_one,
    )  # fmt: skip
    o = judge(
        oracle_rule(outcomes), book, outcomes, test=test, alpha=0.05, b=b, lb_gt_c=0.0,
        quote_max_age_s=quote_max_age_s, buffer=buffer, size_unverified=size_unverified,
        fill_at_trigger=fill_at_trigger, domain=domain, pick_one=pick_one,
    )  # fmt: skip
    return [
        ControlResult(
            "a_venue_identity",
            a.n_trades == 0 and not a.passed,
            f"{a.n_trades} trades, passed={a.passed}",
        ),
        ControlResult("b_oracle", o.passed, f"{o.n_trades} trades over {o.n_clusters} clusters"),
    ]


# ── controls (c) and (d): simulated with the LIVE test, memoized, cached ───────


def _code_text(fn: Any) -> str:
    """``fn``'s code as a cache key reads it: the docstring-blind AST text of its source
    (:func:`_ast_text`, the rule identity's), so a doc or comment edit is not a new key and
    does not void a warm cache (#2713); a code edit is."""
    return _ast_text(inspect.getsource(fn))


def statistic_code_digest() -> str:
    """The calibration cache's key part: the code (:func:`_code_text`) of every function
    that computes the statistic, simulates its nulls or decides its verdict, and the
    zero-SE tolerance."""
    parts = [
        _code_text(_wpg.own_bootstrap_t_lb),
        _code_text(_wpg._studentized),
        _code_text(_wpg._quantile),
        _code_text(bootstrap_t_lb),
        _code_text(ratio_bootstrap_t_lb),
        _code_text(clopper_pearson_upper),
        _code_text(exact_failure_bound),
        _code_text(live_bound),
        _code_text(inflated_live_bound),
        _code_text(simulate_cluster_gains),
        _code_text(breakeven_p),
        _code_text(size_check),
        _code_text(power_check),
        _code_text(_simulated_rate),
        _code_text(size_limit),
        _code_text(size_reps),
        f"ZERO_SE_TOL={_wpg.ZERO_SE_TOL!r}",
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def live_b(alpha: float) -> int:
    """The live validator's resamples at ``alpha``: B = ceil(10,000 / alpha) (ADR-032 A20)."""
    return b_for(alpha, VALIDATE_B_NUMERATOR)


def live_bound(
    test: str, gains: np.ndarray, costs: np.ndarray, contracts: np.ndarray, alpha: float
) -> float | None:
    """The live test, exactly as VALIDATE and FORWARD run it: the per-contract ratio
    bootstrap-t at B = ceil(10,000/alpha) over the sorted (T_g, m_g) pairs (seed fixed), or
    the exact Clopper-Pearson failure bound for a near-riskless rule."""
    if test == EXACT_TEST:
        return exact_failure_bound(gains, costs, alpha)
    return ratio_bootstrap_t_lb(gains, contracts, alpha, b=live_b(alpha), seed=LIVE_SEED)


#: The domains whose charge is inflated by its cluster map's measured ``κ · DE_ub``
#: (:mod:`hunt_clusters`, the crypto rho script). Every other domain's inflation is exactly
#: 1.0, and every path below reduces to the code it ran before.
KAPPA_DOMAINS = frozenset({"crypto"})


def floor_inflation(domain: str, card: Mapping[str, Any]) -> float:
    """The variance inflation ``κ · DE_ub`` a charge in ``domain`` is cut at, read from the
    card's ``cluster_partition`` (the committed, certified map): 1.0 outside
    :data:`KAPPA_DOMAINS`. A crypto card naming no certified map refuses."""
    if domain not in KAPPA_DOMAINS:
        return 1.0
    try:
        inflation = hunt_clusters.from_record(card.get("cluster_partition")).variance_inflation
    except (hunt_clusters.ClusterKeyError, OSError, ValueError) as exc:
        raise SpecRefused(f"the card's cluster_partition: {exc}") from None
    if inflation is None:
        raise SpecRefused(f"the {domain} card's cluster map is not certified: no inflation")
    return inflation


def charge_inflation(domain: str, charge: Mapping[str, Any]) -> float:
    """The inflation a look judges at: the one the CHARGE recorded
    (``cluster_partition.variance_inflation``, :func:`_cluster_detail`), never re-read from a
    map that may have moved since. 1.0 outside :data:`KAPPA_DOMAINS`; a crypto charge
    recording none refuses."""
    if domain not in KAPPA_DOMAINS:
        return 1.0
    rec = charge.get("cluster_partition")
    v = rec.get("variance_inflation") if isinstance(rec, Mapping) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not v >= 1.0:
        raise SpecRefused(f"the {domain} charge records no variance_inflation: {v!r}")
    return float(v)


def inflated_live_bound(
    test: str, gains: np.ndarray, costs: np.ndarray, contracts: np.ndarray, alpha: float,
    inflation: float,
) -> float | None:  # fmt: skip
    """:func:`live_bound` with its SE inflated by ``√inflation``. The bootstrap-t bound is
    ``R − c · SE`` with ``R = sum T_g / sum m_g`` (both of :func:`ratio_bootstrap_t_lb`'s
    branches; ``c >= 0``), so the inflated bound is ``R − √I · (R − lb)``
    (:func:`hunt_clusters.inflated_se`). At ``inflation == 1.0`` it IS :func:`live_bound`
    (weather, every non-crypto domain). The exact failure bound has no SE to inflate: an
    inflated exact test refuses (freeze refuses it first)."""
    lb = live_bound(test, gains, costs, contracts, alpha)
    if inflation == 1.0 or lb is None:
        return lb
    if test != BOOTSTRAP_TEST:
        raise SpecRefused(f"the {test} bound has no SE to inflate by {inflation}")
    r = float(gains.sum() / contracts.sum())
    return r - hunt_clusters.inflated_se(r - lb, inflation)


def breakeven_p(price: int, size: int, buffer: int = SLIPPAGE_BUFFER_CENTS) -> float:
    """The win probability at which buying at ``price`` (cents) for ``size`` contracts nets
    exactly 0 after the fee and the buffer: the boundary null's ``p*``."""
    per = price + kalshi_fee_cents(price, size) / size + buffer
    return per / 100.0


def simulate_cluster_gains(
    rng: np.random.Generator,
    *,
    n_clusters: int,
    trades_per_cluster: int,
    price: int,
    size: int,
    p_win: float,
    rho: float,
    buffer: int = SLIPPAGE_BUFFER_CENTS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(gains, costs, contracts)`` per cluster of ``trades_per_cluster`` buys at ``price``,
    their wins Bernoulli(``p_win``) marginally, correlated within a cluster by a shared Gaussian
    latent of correlation ``rho`` (the game- or date-level latent of PLAN §5(c)). Rows in a
    cluster are summed."""
    from statistics import NormalDist

    thresh = NormalDist().inv_cdf(min(max(p_win, 1e-12), 1 - 1e-12))
    z = rng.standard_normal((n_clusters, 1))
    e = rng.standard_normal((n_clusters, trades_per_cluster))
    wins = (math.sqrt(rho) * z + math.sqrt(1 - rho) * e) < thresh
    fee = kalshi_fee_cents(price, size)
    win_net = size * (100 - price) - fee - size * buffer
    loss_net = -size * price - fee - size * buffer
    gains = np.where(wins, win_net, loss_net).sum(axis=1).astype(np.float64)
    cost = trades_per_cluster * (size * price + fee + size * buffer)
    contracts = np.full(n_clusters, trades_per_cluster * size, dtype=np.float64)
    return gains, np.full(n_clusters, cost, dtype=np.float64), contracts


# ── the simulation design: TRAIN's cluster sizes (#2670) ───────────────────────
#
# A fixed ``trades_per_cluster`` gives every simulated cluster the same size, but a real
# population's cluster sizes are heavy-tailed (weather G1 on W43 TRAIN: 1-11 trades, mean
# 3.35), and the pooled ratio's variance grows with that spread: the fixed design's
# per-cluster sd was 0.87x TRAIN's, so its power was optimistic and a certified n too
# small. Freeze and preflight therefore simulate each cluster's trade count drawn i.i.d.
# from the spec's OWN TRAIN cluster-size distribution (:func:`train_cluster_sizes`: the
# rule's TRAIN fills, never the spec's text), for the size certificate AND the power check
# (tau 2026-10-23, option 1). rho stays the declared latent correlation. A key with no
# TRAIN sizes (a direct :func:`calibrate` call) keeps the fixed design, its code and its
# cache text unchanged; it never serves a freeze.

#: A key's design: every cluster ``trades_per_cluster`` trades (no TRAIN sizes).
DESIGN_FIXED = "fixed_tpc"
#: A key's design: each cluster's trade count drawn from TRAIN's distribution.
DESIGN_TRAIN_SIZES = "train_sizes"

#: Sorted ``(trades, clusters)`` pairs: how many TRAIN clusters traded each count.
ClusterSizes = tuple[tuple[int, int], ...]


def cluster_sizes_ok(sizes: Any) -> bool:
    """A non-empty, strictly ascending sequence of ``(trades, clusters)`` int pairs, each
    >= 1 (never a bool)."""
    if not isinstance(sizes, Sequence) or isinstance(sizes, str) or not sizes:
        return False
    prev = 0
    for pair in sizes:
        if not (isinstance(pair, Sequence) and not isinstance(pair, str) and len(pair) == 2):
            return False
        t, c = pair
        if type(t) is not int or type(c) is not int or t <= prev or c < 1:
            return False
        prev = t
    return True


def as_cluster_sizes(sizes: Any) -> ClusterSizes:
    """``sizes`` as a :data:`ClusterSizes` tuple, or ValueError when it is not one."""
    if not cluster_sizes_ok(sizes):
        raise ValueError(f"not a cluster-size distribution: {sizes!r}")
    return tuple((int(t), int(c)) for t, c in sizes)


def cluster_sizes_digest(sizes: ClusterSizes) -> str:
    """The distribution's identity in a cache key and a charge row."""
    return hashlib.sha256(_canonical([list(p) for p in sizes]).encode("utf-8")).hexdigest()


def simulate_sized_cluster_gains(
    rng: np.random.Generator,
    *,
    n_clusters: int,
    cluster_sizes: ClusterSizes,
    price: int,
    size: int,
    p_win: float,
    rho: float,
    buffer: int = SLIPPAGE_BUFFER_CENTS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """:func:`simulate_cluster_gains` with each cluster's trade count ``t_i`` drawn i.i.d.
    from ``cluster_sizes`` (P(t) = clusters(t) / total): ``t_i`` buys at ``price``, wins
    Bernoulli(``p_win``) marginally, correlated within the cluster by the shared latent of
    correlation ``rho``. The latents are drawn first (z, then e at the largest t), the
    counts last and only when the support has two or more sizes, so a one-point
    distribution ``((tpc, c),)`` IS the fixed design, bit for bit (pinned by test)."""
    from statistics import NormalDist

    support = np.array([t for t, _ in cluster_sizes], dtype=np.int64)
    weight = np.array([c for _, c in cluster_sizes], dtype=np.float64)
    thresh = NormalDist().inv_cdf(min(max(p_win, 1e-12), 1 - 1e-12))
    z = rng.standard_normal((n_clusters, 1))
    e = rng.standard_normal((n_clusters, int(support.max())))
    if support.shape[0] > 1:
        trades = rng.choice(support, size=n_clusters, p=weight / weight.sum())
    else:
        trades = np.full(n_clusters, support[0], dtype=np.int64)
    live = np.arange(e.shape[1])[None, :] < trades[:, None]
    wins = ((math.sqrt(rho) * z + math.sqrt(1 - rho) * e) < thresh) & live
    fee = kalshi_fee_cents(price, size)
    win_net = size * (100 - price) - fee - size * buffer
    loss_net = -size * price - fee - size * buffer
    k = wins.sum(axis=1)
    gains = (k * win_net + (trades - k) * loss_net).astype(np.float64)
    costs = (trades * (size * price + fee + size * buffer)).astype(np.float64)
    return gains, costs, (trades * size).astype(np.float64)


@dataclass(frozen=True)
class SimCheck:
    """One simulated check's result, with what it ran (reported in the calibration output).
    ``distinct`` is how many distinct cluster-gain multisets the reps visited: the live test
    ran once per distinct multiset (memoized), at B = ``b``."""

    kind: str  # "size", "size_smoke" or "power"
    alpha: float
    b: int
    reps: int
    rate: float
    limit: float
    distinct: int
    ok: bool
    #: The price (cents) the check simulated: (c) runs at the band's low, mid and high.
    price: int | None = None
    #: How the check's full-B bootstrap was drawn (:data:`SIZE_METHOD_INDEX` or
    #: :data:`SIZE_METHOD_MULTINOMIAL`). A row written before the count path has no field:
    #: it was index resampling.
    method: str = SIZE_METHOD_INDEX
    #: Count-path reps whose |LB| fell within the stated near-tie bound
    #: (:func:`near_tie_k`), each resolved in the check's conservative direction (a size
    #: check: counted as a rejection, so ``rate`` can only rise). Always 0 on the index path.
    near_ties: int = 0
    #: The simulation design (:data:`DESIGN_FIXED` or :data:`DESIGN_TRAIN_SIZES`). A row
    #: written before #2670 has no field: it was the fixed design.
    design: str = DESIGN_FIXED
    #: :func:`cluster_sizes_digest` of the TRAIN distribution simulated ("" when fixed).
    sizes_digest: str = ""


def size_reps(alpha: float) -> int:
    """ADR-032 A2: reps = max(2000, ceil(2000/alpha)), at least ~2,000 expected passes."""
    return max(SIZE_REPS_FLOOR, int(math.ceil(SIZE_REPS_FLOOR / alpha)))


def size_limit(alpha: float) -> float:
    """The size check's pass line: alpha * (1 + 2/sqrt(2000)) (= alpha + 2 SE at the reps
    above); the window bound then closes, sum_{1..10} alpha_i * 1.045 = 0.0492 <= 0.05."""
    return alpha * (1.0 + 2.0 / math.sqrt(SIZE_REPS_FLOOR))


def _simulated_rate(
    *, test: str, n: int, price: int, size: int, rho: float, trades_per_cluster: int,
    alpha: float, p_win: float, reps: int, seed: int, buffer: int = SLIPPAGE_BUFFER_CENTS,
    inflation: float = 1.0,
) -> tuple[float, int]:  # fmt: skip
    """The live test's pass rate over ``reps`` simulated datasets. The test is a function
    of the sorted cluster gains, so it runs ONCE per distinct multiset (memoized): the
    same decision every rep would get, at the live B."""
    rng = np.random.default_rng(seed)
    memo: dict[bytes, bool] = {}
    passes = 0
    for _ in range(reps):
        g, c, m = simulate_cluster_gains(
            rng, n_clusters=n, trades_per_cluster=trades_per_cluster, price=price, size=size,
            p_win=p_win, rho=rho, buffer=buffer,
        )  # fmt: skip
        order = np.lexsort((m, g))
        key = g[order].tobytes() + m[order].tobytes()
        hit = memo.get(key)
        if hit is None:
            lb = inflated_live_bound(test, g, c, m, alpha, inflation)
            hit = memo[key] = lb is not None and lb > 0.0
        passes += int(hit)
    return passes / reps, len(memo)


def size_check(
    *, test: str, n: int, price: int, size: int, rho: float, trades_per_cluster: int,
    alpha: float, reps: int | None = None, smoke: bool = False, seed: int = 0,
    buffer: int = SLIPPAGE_BUFFER_CENTS, inflation: float = 1.0,
) -> SimCheck:  # fmt: skip
    """(c) the LIVE test's size at ``alpha`` on boundary nulls (net EV exactly 0, Bernoulli
    with a shared latent), at the spec's declared n: observed size <= alpha*(1 + 2/sqrt(2000))
    over reps = max(2000, ceil(2000/alpha)). A result charged at alpha_i counts only after
    this has passed AT alpha_i; the check at 0.05 is a smoke test, never a certificate."""
    reps = size_reps(alpha) if reps is None else reps
    rate, distinct = _simulated_rate(
        test=test, n=n, price=price, size=size, rho=rho, trades_per_cluster=trades_per_cluster,
        alpha=alpha, p_win=breakeven_p(price, size, buffer), reps=reps, seed=seed, buffer=buffer,
        inflation=inflation,
    )  # fmt: skip
    limit = size_limit(alpha)
    return SimCheck("size_smoke" if smoke else "size", alpha, live_b(alpha), reps, rate, limit,
                    distinct, rate <= limit, price)  # fmt: skip


def power_check(
    *, test: str, n: int, price: int, size: int, rho: float, trades_per_cluster: int,
    alpha: float, target_c: float, reps: int = POWER_REPS, seed: int = 1,
    buffer: int = SLIPPAGE_BUFFER_CENTS, inflation: float = 1.0,
) -> SimCheck:  # fmt: skip
    """(d) the spec's OWN capped target effect (``target_c`` cents per contract, <= 5¢,
    ADR-032 §6) planted at its declared n is recovered in at least 80% of ``reps`` at the
    committed alpha; else the spec is refused at freeze. A Clopper-Pearson (perfect-rule)
    spec has no cents target: it plants a 0-failure rule at n and requires it to pass
    (ADR-032 B4; its power at a nonzero failure rate is disclosed, not gated)."""
    if test == EXACT_TEST:
        p1 = 1.0
    else:
        p1 = min(breakeven_p(price, size, buffer) + target_c / 100.0, 1.0)
    rate, distinct = _simulated_rate(
        test=test, n=n, price=price, size=size, rho=rho, trades_per_cluster=trades_per_cluster,
        alpha=alpha, p_win=p1, reps=reps, seed=seed, buffer=buffer,
        inflation=inflation,
    )  # fmt: skip
    return SimCheck("power", alpha, live_b(alpha), reps, rate, POWER_FLOOR, distinct,
                    rate >= POWER_FLOOR, price)  # fmt: skip


def _sized_rate(
    *, test: str, n: int, price: int, size: int, rho: float, cluster_sizes: ClusterSizes,
    alpha: float, p_win: float, reps: int, seed: int, buffer: int = SLIPPAGE_BUFFER_CENTS,
    inflation: float = 1.0,
) -> tuple[float, int]:  # fmt: skip
    """:func:`_simulated_rate` under the TRAIN-sizes design: the live test (memoized per
    sorted (gain, contracts) multiset, exactly as there) over ``reps`` datasets of
    :func:`simulate_sized_cluster_gains`."""
    rng = np.random.default_rng(seed)
    memo: dict[bytes, bool] = {}
    passes = 0
    for _ in range(reps):
        g, c, m = simulate_sized_cluster_gains(
            rng, n_clusters=n, cluster_sizes=cluster_sizes, price=price, size=size,
            p_win=p_win, rho=rho, buffer=buffer,
        )  # fmt: skip
        order = np.lexsort((m, g))
        key = g[order].tobytes() + m[order].tobytes()
        hit = memo.get(key)
        if hit is None:
            lb = inflated_live_bound(test, g, c, m, alpha, inflation)
            hit = memo[key] = lb is not None and lb > 0.0
        passes += int(hit)
    return passes / reps, len(memo)


def sized_size_check(
    *, test: str, n: int, price: int, size: int, rho: float, cluster_sizes: ClusterSizes,
    alpha: float, reps: int | None = None, smoke: bool = False, seed: int = 0,
    buffer: int = SLIPPAGE_BUFFER_CENTS, inflation: float = 1.0,
) -> SimCheck:  # fmt: skip
    """:func:`size_check` (the same nulls, reps, limit and pass rule) under the TRAIN-sizes
    design, by index resampling."""
    reps = size_reps(alpha) if reps is None else reps
    rate, distinct = _sized_rate(
        test=test, n=n, price=price, size=size, rho=rho, cluster_sizes=cluster_sizes,
        alpha=alpha, p_win=breakeven_p(price, size, buffer), reps=reps, seed=seed, buffer=buffer,
        inflation=inflation,
    )  # fmt: skip
    limit = size_limit(alpha)
    return SimCheck("size_smoke" if smoke else "size", alpha, live_b(alpha), reps, rate, limit,
                    distinct, rate <= limit, price, SIZE_METHOD_INDEX, 0, DESIGN_TRAIN_SIZES,
                    cluster_sizes_digest(cluster_sizes))  # fmt: skip


def sized_power_check(
    *, test: str, n: int, price: int, size: int, rho: float, cluster_sizes: ClusterSizes,
    alpha: float, target_c: float, reps: int = POWER_REPS, seed: int = 1,
    buffer: int = SLIPPAGE_BUFFER_CENTS, inflation: float = 1.0,
) -> SimCheck:  # fmt: skip
    """:func:`power_check` (the same planted target, reps and floor) under the TRAIN-sizes
    design."""
    if test == EXACT_TEST:
        p1 = 1.0
    else:
        p1 = min(breakeven_p(price, size, buffer) + target_c / 100.0, 1.0)
    rate, distinct = _sized_rate(
        test=test, n=n, price=price, size=size, rho=rho, cluster_sizes=cluster_sizes,
        alpha=alpha, p_win=p1, reps=reps, seed=seed, buffer=buffer,
        inflation=inflation,
    )  # fmt: skip
    return SimCheck("power", alpha, live_b(alpha), reps, rate, POWER_FLOOR, distinct,
                    rate >= POWER_FLOOR, price, SIZE_METHOD_INDEX, 0, DESIGN_TRAIN_SIZES,
                    cluster_sizes_digest(cluster_sizes))  # fmt: skip


# ── (c) by multinomial counts: the live test's full B at O(B·K) (PLAN §20) ─────
#
# A simulated cluster's gain is fixed by its win count (0..tpc) and every cluster carries
# tpc*size contracts, so a dataset holds at most K = tpc + 1 distinct (gain, contracts)
# pairs. Resampling n of its rows uniformly with replacement (the live test's index matrix)
# is then EQUAL IN DISTRIBUTION to drawing the class counts Multinomial(n, c_k / n), and
# the live statistic is a function of those counts alone: the count path gives the live
# test's full-B decision without forming the B x n matrix. It differs from the index path
# in one place only, the floating-point summation order of SE* (bounded below, never zero),
# so a rep whose |LB| lies within that bound is a NEAR-TIE, resolved in the check's
# conservative direction (tau 2026-10-22: a size check counts it as a rejection).

#: The count path's small-K guard. A check whose datasets can hold more than this many
#: distinct (gain, contracts) pairs falls back to index resampling (method
#: ``full_b_index``). Why 16: the count path costs O(B*K) per dataset against the index
#: path's O(B*n), so at K <= 16 it is at least 3x cheaper even at the 50-cluster floor
#: (16 * 3 < 50), and the near-tie bound's K term (K/2 ulps, :func:`near_tie_k`) stays
#: within 8 ulps of the n term alone. Every realistic shape (tpc 1-3) is far inside it.
COUNT_K_MAX = 16
#: The near-tie bound's allowance for the per-operation roundings (derivation in
#: :func:`near_tie_k`): 19 ulps of first-order terms and 13 of headroom for second order.
NEAR_TIE_SLACK_ULPS = 32
#: The size kinds whose near-ties resolve as rejections; the count path runs no other kind.
NEAR_TIE_REJECTS = frozenset({"size", "size_smoke"})
#: Reps per worker task: the progress grain and the parallel unit (any grain gives the same
#: result, every rep having its own seed).
COUNT_CHUNK = 256


def count_k(trades_per_cluster: int) -> int:
    """The most distinct (gain, contracts) pairs a simulated dataset can hold: one gain per
    win count 0..tpc (:func:`simulate_cluster_gains`), one contract count."""
    return int(trades_per_cluster) + 1


def size_method(test: str, trades_per_cluster: int) -> str:
    """The (c) size checks' method: counts for the bootstrap-t when K is small, else index
    resampling (the exact bound has no bootstrap, so it is always the live test itself)."""
    if test == BOOTSTRAP_TEST and count_k(trades_per_cluster) <= COUNT_K_MAX:
        return SIZE_METHOD_MULTINOMIAL
    return SIZE_METHOD_INDEX


#: The TRAIN-sizes design's K guard (#2670). A cluster of t trades has t + 1 possible
#: (gain, contracts) pairs, so K = sum over the support of (t + 1) (:func:`sized_count_k`):
#: G1's TRAIN support 1..11 gives K = 77, G2's 1..8 gives 44. At that K the count path
#: no longer wins on TIME: measured 2026-10-23 (M4, B = 40,000, G1 and G2 shapes at n =
#: 386-772), one count-path class costs 10-12x one index-path cluster (the multinomial's
#: per-class binomial draws), so at G1's n = 772 the two take about the same time. What it
#: still buys at the live B is MEMORY: ~5 B x K arrays against the ratio path's ~6 B x n
#: (~12 GB per worker at n = 772, B = 328,987; ~1.3 GB on counts), which is what lets a
#: certificate run on several workers at all. The guard admits it when
#: ``SIZED_COUNT_COST * K <= n`` (memory at most ~1/3 of the index path's, time at most
#: ~4x) and ``K <= SIZED_COUNT_K_MAX``, which bounds the near-tie bound's K term (K/2
#: ulps, :func:`near_tie_k`) inside the derivation's tested range; else index resampling
#: (e.g. at the 50-cluster floor). Either method certifies the same live test (the count
#: path up to its stated near-ties), so the guard sets cost, never the verdict.
SIZED_COUNT_K_MAX = 256
#: K's required margin under n for the count path (above).
SIZED_COUNT_COST = 3


def sized_count_k(cluster_sizes: ClusterSizes) -> int:
    """The most distinct (gain, contracts) pairs a TRAIN-sizes dataset can hold: for each
    trade count t in the support, one gain per win count 0..t at t * size contracts."""
    return sum(int(t) + 1 for t, _ in cluster_sizes)


def sized_size_method(test: str, cluster_sizes: ClusterSizes, n: int) -> str:
    """The (c) size checks' method under the TRAIN-sizes design: counts for the bootstrap-t
    when K is within the cap and the count path pays at this n, else index resampling."""
    k = sized_count_k(cluster_sizes)
    if test == BOOTSTRAP_TEST and k <= SIZED_COUNT_K_MAX and SIZED_COUNT_COST * k <= n:
        return SIZE_METHOD_MULTINOMIAL
    return SIZE_METHOD_INDEX


def near_tie_k(n: int, k: int) -> int:
    """k in the near-tie bound ``|LB_count - LB_index| <= k * ulp(scale)``, with
    ``scale = (M * se + |mean|) / m`` (:func:`count_bound_lb`): ``ceil((n - 1 + K) / 2) +
    NEAR_TIE_SLACK_ULPS``. Derived from the computation, not from any observed gap.

    Let u = 2^-53 and gamma_j = j u / (1 - j u).

    1. mean*: a replicate's sum S of whole-cent gains is an integer below 2^53 (checked),
       so every summation order computes it exactly and ``mean* = S / n`` is bit-equal.
    2. sum of squares: numpy's ``std`` forms ``t_i = (x_i - mean*)^2`` (two rounded ops) for
       each of the n entries; each x_i is one of the K values, so its terms are EXACTLY the
       count path's K terms t_k repeated c_k times. Only the summation differs: numpy adds
       n non-negative terms in some tree of n - 1 rounded additions (relative error <=
       gamma_{n-1}, whatever the order), the count path forms K rounded products c_k t_k
       and adds them (<= gamma_K). Both approximate the same exact sum, so they differ by
       at most eps_S = (gamma_{n-1} + gamma_K) / (1 - gamma_K) relative to the count's.
    3. se* = sqrt(sum / (n - 1)) / sqrt(n), the same ops on both sides: the division adds a
       rounding per side (2u), sqrt halves the gap and adds 2u, the last division 2u:
       eps_se <= eps_S / 2 + 5u.
    4. T* = (mean* - mean) / se*, the numerator bit-equal: eps_T <= eps_se + 2u. (A
       replicate whose se* is within eps_T of ZERO_SE_TOL could be scored by sign on one
       side only: :func:`count_bound_lb` flags it as a near-tie.)
    5. The quantile: every T*_b moves by at most eps_T |T*_b|, and x -+ eps |x| are both
       increasing in x, so each order statistic moves by at most eps_T times its own size;
       q (an order statistic, or the lerp of the bracketing two, T_lo and T_hi) moves by at
       most eps_T * M, M = max(|T_lo|, |T_hi|), plus each side's lerp rounding (3u M each).
       crit = max(q, 0) is 1-Lipschitz.
    6. LB = (mean - crit * se) / m: the product, the difference and the division add 2u
       each (both sides) relative to ``scale``, which bounds crit * se / m and |LB|.

    So |dLB| <= (eps_S / 2 + 7u + 6u + 6u) scale + O(u^2) = ((n - 1 + K) / 2 + 19) u scale
    + O(u^2); the slack's 13 spare ulps cover the second-order terms (and M read off the
    count side) for any n below 10^6, and u * scale <= ulp(scale). The one assumption,
    numpy's float64 reduction being a tree of correctly rounded additions (no extended
    precision, no fused ops), is pinned on the live index matrix by test."""
    return (n - 1 + k + 1) // 2 + NEAR_TIE_SLACK_ULPS


def count_sums(values: np.ndarray, counts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``(S, Q)``: each replicate's exact integer sum and sum of squares of the gains it
    drew, from its class ``counts`` (B x K) over the K whole-cent ``values``."""
    v = values.astype(np.int64)
    if not np.array_equal(v, values):
        raise ValueError("the count path needs whole-cent gains")
    c = counts.astype(np.int64)
    return c @ v, c @ (v * v)


def count_bound_lb(
    values: np.ndarray, counts: np.ndarray, gains: np.ndarray, contracts: float, alpha: float
) -> tuple[float, float, bool] | None:
    """The live bound (:func:`ratio_bootstrap_t_lb` at equal contracts ``m``) from class
    ``counts`` (B x K) over the sorted distinct ``values`` of the dataset ``gains``:
    ``(LB, bound, near_tie)``, LB per contract and ``bound = near_tie_k(n, K) *
    ulp(scale)``; ``near_tie`` when ``|LB| <= bound`` or a replicate's SE* is within the
    bound's relative gap of ZERO_SE_TOL (the index path could decide either way). None
    exactly where the live bound is None (fewer than 2 clusters or a zero plug-in SE)."""
    n = int(gains.shape[0])
    if n < 2:
        return None
    gs = np.sort(gains.astype(np.float64))
    se = float(gs.std(ddof=1)) / math.sqrt(n)  # the plug-in, exactly as the live test
    if se <= _wpg.ZERO_SE_TOL:
        return None
    mean = float(gs.mean())
    vals = values.astype(np.float64)
    if n * float(np.abs(vals).max()) >= 2.0**53:
        raise ValueError("a replicate sum could exceed 2^53: the count path is not exact")
    s, _ = count_sums(vals, counts)
    m_star = s.astype(np.float64) / n
    d = vals[None, :] - m_star[:, None]
    ss = (counts.astype(np.float64) * (d * d)).sum(axis=1)
    se_star = np.sqrt(ss / (n - 1)) / math.sqrt(n)
    tstar = _wpg._studentized(m_star, se_star, mean)
    q = _wpg._quantile(tstar, 1.0 - alpha)
    crit = max(q, 0.0)
    lb = float(mean - crit * se) / contracts
    k = near_tie_k(n, int(vals.shape[0]))
    if not math.isfinite(q):  # +inf: LB = -inf on both sides; -inf: crit 0 on both
        return lb, 0.0, False
    h = (tstar.shape[0] - 1) * (1.0 - alpha)
    lo, hi = int(math.floor(h)), int(math.ceil(h))
    part = np.partition(tstar, (lo, hi))
    brackets = [abs(float(x)) for x in (part[lo], part[hi]) if math.isfinite(x)]
    big = max(brackets, default=0.0)
    scale = (big * se + abs(mean)) / contracts
    bound = k * float(np.spacing(scale))
    return lb, bound, is_near_tie(lb, bound) or se_near_tol(se_star, k * 2.0**-53)


def count_ratio_lb(
    gvals: np.ndarray, mvals: np.ndarray, counts: np.ndarray, gains: np.ndarray,
    contracts: np.ndarray, alpha: float,
) -> tuple[float, float, bool] | None:  # fmt: skip
    """The live ratio bound (:func:`ratio_bootstrap_t_lb`, UNEQUAL contracts) from class
    ``counts`` (B x K) over the K distinct ``(gvals[k], mvals[k])`` pairs of the dataset
    ``(gains, contracts)``: ``(LB, bound, near_tie)`` as :func:`count_bound_lb`, with
    ``scale = M * se + |R|`` (the LB is already per contract) and the same
    ``near_tie_k(n, K)``. The derivation of :func:`near_tie_k` carries over op for op:
    R* = S_g / S_m from two exact integer sums (bit-equal); each residual ``e = g - R* m``
    and its square are the same two-plus-one roundings of the same operands on both sides,
    so the n squared terms are EXACTLY the K class terms repeated (step 2, eps_S); SE* =
    sqrt(G/(G-1) * sum) / S_m is a product, a sqrt and a division (step 3, eps_S/2 + 5u);
    T* and the quantile are steps 4-5; LB = R - crit * se is two roundings (fewer than step
    6's three). None exactly where the live bound is None."""
    g = int(gains.shape[0])
    if g < 2 or contracts.shape[0] != g:
        return None
    t = gains.astype(np.float64)
    m = contracts.astype(np.float64)
    if (m <= 0).any():
        raise ValueError("every cluster's contract count must be positive")
    order = np.lexsort((m, t))
    t, m = t[order], m[order]
    r = float(t.sum() / m.sum())  # the plug-in, exactly as the live test
    se = math.sqrt(g / (g - 1) * float(((t - r * m) ** 2).sum())) / float(m.sum())
    if se <= _wpg.ZERO_SE_TOL:
        return None
    gv = gvals.astype(np.float64)
    mv = mvals.astype(np.float64)
    if g * float(np.abs(gv).max()) >= 2.0**53 or g * float(mv.max()) >= 2.0**53:
        raise ValueError("a replicate sum could exceed 2^53: the count path is not exact")
    s_g, _ = count_sums(gv, counts)
    s_m, _ = count_sums(mv, counts)
    sm = s_m.astype(np.float64)
    r_star = s_g.astype(np.float64) / sm
    e = gv[None, :] - r_star[:, None] * mv[None, :]
    ss = (counts.astype(np.float64) * e**2).sum(axis=1)
    se_star = np.sqrt(g / (g - 1) * ss) / sm
    tstar = _wpg._studentized(r_star, se_star, r)
    q = _wpg._quantile(tstar, 1.0 - alpha)
    crit = max(q, 0.0)
    lb = float(r - crit * se)
    k = near_tie_k(g, int(gv.shape[0]))
    if not math.isfinite(q):
        return lb, 0.0, False
    h = (tstar.shape[0] - 1) * (1.0 - alpha)
    lo, hi = int(math.floor(h)), int(math.ceil(h))
    part = np.partition(tstar, (lo, hi))
    brackets = [abs(float(x)) for x in (part[lo], part[hi]) if math.isfinite(x)]
    big = max(brackets, default=0.0)
    bound = k * float(np.spacing(big * se + abs(r)))
    return lb, bound, is_near_tie(lb, bound) or se_near_tol(se_star, k * 2.0**-53)


def is_near_tie(lb: float, bound: float) -> bool:
    """The count LB is within ``bound`` of 0 (inclusive): the index path's sign could
    differ."""
    return abs(lb) <= bound


def se_near_tol(se_star: np.ndarray, gap: float) -> bool:
    """Some replicate's nonzero SE* is within relative ``gap`` (inclusive) of ZERO_SE_TOL,
    so the index path could score it by sign where the count path did not, or back."""
    tol = _wpg.ZERO_SE_TOL
    return bool(np.any((se_star > 0.0) & (np.abs(se_star - tol) <= gap * se_star)))


def counts_rejects(kind: str, *, passed: bool, near_tie: bool) -> bool:
    """A count-path rep's verdict in check ``kind``'s conservative direction: a size check
    (the certificate or the smoke, both passing only at a LOW rate) counts a near-tie as a
    rejection, so its rate can only rise. No other kind runs on the count path."""
    if kind not in NEAR_TIE_REJECTS:
        raise ValueError(f"no near-tie direction for {kind!r}: only size checks use counts")
    return passed or near_tie


def _count_rep(rep: int, p: Mapping[str, Any]) -> tuple[bool, bool, bytes]:
    """One count-path rep: its dataset and its B multinomial count draws, from its OWN
    stream ``SeedSequence(seed, spawn_key=(rep,))`` (the rep-th child of the check's seed,
    so the result is the same for any worker count): ``(LB > 0, near_tie, multiset)``.
    A TRAIN-sizes check (``cluster_sizes`` in ``p``) runs :func:`_sized_count_rep`."""
    if "cluster_sizes" in p:
        return _sized_count_rep(rep, p)
    rng = np.random.default_rng(np.random.SeedSequence(p["seed"], spawn_key=(rep,)))
    g, _, m = simulate_cluster_gains(
        rng, n_clusters=p["n"], trades_per_cluster=p["trades_per_cluster"], price=p["price"],
        size=p["size"], p_win=p["p_win"], rho=p["rho"], buffer=p["buffer"],
    )  # fmt: skip
    order = np.lexsort((m, g))
    seen = hashlib.blake2b(g[order].tobytes() + m[order].tobytes(), digest_size=16).digest()
    if not np.all(m == m[0]):
        raise ValueError("the count path needs equal contracts per cluster")
    values, cnt = np.unique(g, return_counts=True)
    if values.shape[0] > count_k(p["trades_per_cluster"]):
        raise ValueError(f"{values.shape[0]} distinct gains exceed K = tpc + 1")
    n = int(g.shape[0])
    if n < 2 or values.shape[0] < 2:  # the live bound is None (zero SE): no draws needed
        return False, False, seen
    counts = rng.multinomial(n, cnt / n, size=p["b"])
    out = count_bound_lb(values, counts, g, float(m[0]), p["alpha"])
    if out is None:
        return False, False, seen
    lb, _, near = out
    return lb > 0.0, near, seen


def _sized_count_rep(rep: int, p: Mapping[str, Any]) -> tuple[bool, bool, bytes]:
    """:func:`_count_rep` under the TRAIN-sizes design: the dataset from
    :func:`simulate_sized_cluster_gains` on the rep's own stream, its classes the distinct
    (gain, contracts) PAIRS (at most :func:`sized_count_k`, else it fails closed), and the
    live statistic's own branch: equal contracts the plain mean (:func:`count_bound_lb`),
    unequal the ratio (:func:`count_ratio_lb`), as :func:`ratio_bootstrap_t_lb` decides."""
    rng = np.random.default_rng(np.random.SeedSequence(p["seed"], spawn_key=(rep,)))
    sizes = p["cluster_sizes"]
    g, _, m = simulate_sized_cluster_gains(
        rng, n_clusters=p["n"], cluster_sizes=sizes, price=p["price"], size=p["size"],
        p_win=p["p_win"], rho=p["rho"], buffer=p["buffer"],
    )  # fmt: skip
    order = np.lexsort((m, g))
    seen = hashlib.blake2b(g[order].tobytes() + m[order].tobytes(), digest_size=16).digest()
    pairs, cnt = np.unique(np.stack([g, m], axis=1), axis=0, return_counts=True)
    if pairs.shape[0] > sized_count_k(sizes):
        raise ValueError(f"{pairs.shape[0]} distinct (gain, contracts) pairs exceed K")
    n = int(g.shape[0])
    if n < 2 or pairs.shape[0] < 2:  # one pair: zero SE, the live bound is None
        return False, False, seen
    counts = rng.multinomial(n, cnt / n, size=p["b"])
    if np.all(m == m[0]):
        out = count_bound_lb(pairs[:, 0], counts, g, float(m[0]), p["alpha"])
    else:
        out = count_ratio_lb(pairs[:, 0], pairs[:, 1], counts, g, m, p["alpha"])
    if out is None:
        return False, False, seen
    lb, _, near = out
    return lb > 0.0, near, seen


def _count_chunk(task: tuple[int, int, Mapping[str, Any]]) -> list[tuple[bool, bool, bytes]]:
    start, stop, p = task
    return [_count_rep(r, p) for r in range(start, stop)]


@dataclass
class CertificateRuntime:
    """How the count path runs, never what it computes: ``workers`` processes (1 = in
    process) and a ``progress`` callback receiving event dicts. Set by
    :func:`certificate_runtime`; every worker count gives bit-identical checks."""

    workers: int = 1
    progress: Callable[[dict[str, Any]], None] | None = None


_RUNTIME = CertificateRuntime()


@contextlib.contextmanager
def certificate_runtime(
    *, workers: int = 1, progress: Callable[[dict[str, Any]], None] | None = None
) -> Iterator[CertificateRuntime]:
    """Run the count path's reps on ``workers`` processes (with ``progress`` events) inside
    the block, e.g. around :func:`preflight`, whose code path stays the freeze's."""
    global _RUNTIME
    if workers < 1:
        raise ValueError("workers must be >= 1")
    prev, _RUNTIME = _RUNTIME, CertificateRuntime(workers, progress)
    try:
        yield _RUNTIME
    finally:
        _RUNTIME = prev


def _emit(event: dict[str, Any]) -> None:
    if _RUNTIME.progress is not None:
        _RUNTIME.progress(event)


def _count_rate(*, kind: str, reps: int, **p: Any) -> tuple[float, int, int]:
    """``(rate, distinct, near_ties)`` over ``reps`` count-path reps, near-ties resolved by
    :func:`counts_rejects` for ``kind``; chunks run on the runtime's workers."""
    import multiprocessing
    import time

    tasks = [(s, min(s + COUNT_CHUNK, reps), p) for s in range(0, reps, COUNT_CHUNK)]
    rejects = near_ties = done = 0
    seen: set[bytes] = set()
    t0 = time.monotonic()

    def take(rows: list[tuple[bool, bool, bytes]]) -> None:
        nonlocal rejects, near_ties, done
        for passed, near, ms in rows:
            rejects += int(counts_rejects(kind, passed=passed, near_tie=near))
            near_ties += int(near)
            seen.add(ms)
        done += len(rows)
        _emit({"event": "reps", "kind": kind, "done": done, "total": reps,
               "near_ties": near_ties, "elapsed_s": time.monotonic() - t0})  # fmt: skip

    workers = _RUNTIME.workers
    if workers == 1 or len(tasks) <= 1:
        for task in tasks:
            take(_count_chunk(task))
    else:
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(min(workers, len(tasks))) as pool:
            for rows in pool.imap(_count_chunk, tasks):  # in task order
                take(rows)
    return rejects / reps, len(seen), near_ties


def multinomial_size_check(
    *, test: str, n: int, price: int, size: int, rho: float, trades_per_cluster: int,
    alpha: float, reps: int | None = None, smoke: bool = False, seed: int = 0,
    buffer: int = SLIPPAGE_BUFFER_CENTS,
) -> SimCheck:  # fmt: skip
    """:func:`size_check` with each rep's live full-B bootstrap drawn as multinomial counts
    (:func:`count_bound_lb`): the same reps, B, nulls, limit and pass rule; a near-tie
    counts as a rejection. The datasets come from per-rep streams (:func:`_count_rep`), not
    :func:`_simulated_rate`'s one stream, and every rep draws its own bootstrap (no memo):
    the size of the bootstrap test, which the fixed LIVE_SEED matrix's size estimates."""
    if size_method(test, trades_per_cluster) != SIZE_METHOD_MULTINOMIAL:
        raise ValueError(f"the count path does not certify {test!r} at tpc={trades_per_cluster}")
    reps = size_reps(alpha) if reps is None else reps
    kind = "size_smoke" if smoke else "size"
    rate, distinct, near = _count_rate(
        kind=kind, reps=reps, n=n, price=price, size=size, rho=rho,
        trades_per_cluster=trades_per_cluster, alpha=alpha, b=live_b(alpha),
        p_win=breakeven_p(price, size, buffer), seed=seed, buffer=buffer,
    )  # fmt: skip
    limit = size_limit(alpha)
    return SimCheck(kind, alpha, live_b(alpha), reps, rate, limit, distinct, rate <= limit,
                    price, SIZE_METHOD_MULTINOMIAL, near)  # fmt: skip


def sized_multinomial_size_check(
    *, test: str, n: int, price: int, size: int, rho: float, cluster_sizes: ClusterSizes,
    alpha: float, reps: int | None = None, smoke: bool = False, seed: int = 0,
    buffer: int = SLIPPAGE_BUFFER_CENTS,
) -> SimCheck:  # fmt: skip
    """:func:`multinomial_size_check` under the TRAIN-sizes design (:func:`_sized_count_rep`):
    the same reps, B, nulls, limit, pass rule and near-tie rule."""
    if sized_size_method(test, cluster_sizes, n) != SIZE_METHOD_MULTINOMIAL:
        raise ValueError(
            f"the count path does not certify {test!r} at K={sized_count_k(cluster_sizes)}, n={n}"
        )
    reps = size_reps(alpha) if reps is None else reps
    kind = "size_smoke" if smoke else "size"
    rate, distinct, near = _count_rate(
        kind=kind, reps=reps, n=n, price=price, size=size, rho=rho,
        cluster_sizes=cluster_sizes, alpha=alpha, b=live_b(alpha),
        p_win=breakeven_p(price, size, buffer), seed=seed, buffer=buffer,
    )  # fmt: skip
    limit = size_limit(alpha)
    return SimCheck(kind, alpha, live_b(alpha), reps, rate, limit, distinct, rate <= limit,
                    price, SIZE_METHOD_MULTINOMIAL, near, DESIGN_TRAIN_SIZES,
                    cluster_sizes_digest(cluster_sizes))  # fmt: skip


def size_certificate(*, method: str, **kw: Any) -> SimCheck:
    """A (c) size check by ``method``: :func:`size_check` (index, unchanged) or
    :func:`multinomial_size_check`; under the TRAIN-sizes design (``cluster_sizes`` given)
    :func:`sized_size_check` or :func:`sized_multinomial_size_check`."""
    sized = "cluster_sizes" in kw
    if method == SIZE_METHOD_INDEX:
        return sized_size_check(**kw) if sized else size_check(**kw)
    if method == SIZE_METHOD_MULTINOMIAL:
        return sized_multinomial_size_check(**kw) if sized else multinomial_size_check(**kw)
    raise ValueError(f"unknown size method {method!r}")


def count_code_digest() -> str:
    """The count path's code (:func:`_code_text`), in its cache entries' method tag: a change
    to it misses every multinomial entry and no index entry (whose key text is unchanged)."""
    parts = [
        _code_text(f)
        for f in (count_k, size_method, near_tie_k, count_sums, count_bound_lb, is_near_tie,
                  se_near_tol, counts_rejects, _count_rep, _count_chunk, _count_rate,
                  multinomial_size_check, sized_count_k, sized_size_method, count_ratio_lb,
                  _sized_count_rep, sized_multinomial_size_check)
    ]  # fmt: skip
    parts.append(f"COUNT_K_MAX={COUNT_K_MAX!r}|SLACK={NEAR_TIE_SLACK_ULPS!r}")
    parts.append(f"REJECTS={sorted(NEAR_TIE_REJECTS)!r}")
    parts.append(f"SIZED_K_MAX={SIZED_COUNT_K_MAX!r}|SIZED_COST={SIZED_COUNT_COST!r}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def design_code_digest() -> str:
    """The TRAIN-sizes design's simulation code (:func:`_code_text`), in every TRAIN-sizes
    cache key: a change to it misses every such entry and no fixed-design one
    (:func:`statistic_code_digest` still covers the live statistic and the fixed design,
    unchanged)."""
    parts = [
        _code_text(f)
        for f in (cluster_sizes_ok, as_cluster_sizes, cluster_sizes_digest,
                  simulate_sized_cluster_gains, _sized_rate, sized_size_check,
                  sized_power_check, sized_size_method, sized_count_k)
    ]  # fmt: skip
    parts.append(f"SIZED_K_MAX={SIZED_COUNT_K_MAX!r}|SIZED_COST={SIZED_COUNT_COST!r}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CalibrationKey:
    statistic_digest: str
    test: str
    n: int
    price_band: tuple[int, int]
    rho: float
    size: int
    trades_per_cluster: int
    #: The spec's cluster definition (``unit.cluster``) and payoff model (ADR-032 B5).
    cluster: str = ""
    payoff_digest: str = ""
    buffer: int = SLIPPAGE_BUFFER_CENTS
    #: The spec's TRAIN cluster-size distribution (:func:`train_cluster_sizes`); empty for
    #: the fixed design. Never in :meth:`text`: :func:`calibrate` keys a TRAIN-sizes check
    #: by its design, its :func:`cluster_sizes_digest` and :func:`design_code_digest`.
    cluster_sizes: ClusterSizes = ()
    #: The live test's variance inflation (κ · DE_ub, :func:`inflated_live_bound`): every
    #: check simulates the inflated test the look will run. Not in :meth:`text` at 1.0, so a
    #: weather key reads as it did; any other I is its own key (never I = 1's entry).
    inflation: float = 1.0

    def text(self) -> str:
        """The fixed design's key text, byte for byte the one written before #2670 (and
        before the inflation, at I = 1)."""
        skip = {"cluster_sizes"} | ({"inflation"} if self.inflation == 1.0 else set())
        return _canonical({k: v for k, v in self.__dict__.items() if k not in skip})

    @property
    def design(self) -> str:
        return DESIGN_TRAIN_SIZES if self.cluster_sizes else DESIGN_FIXED

    @property
    def sizes_digest(self) -> str:
        return cluster_sizes_digest(self.cluster_sizes) if self.cluster_sizes else ""

    @property
    def size_method(self) -> str:
        """The (c) size checks' method (:func:`size_method`): derived from the key's own
        test and trades per cluster, so it is not a field and the key text is unchanged
        (an index-method entry's cache key is the one written before the count path).
        Under the TRAIN-sizes design, :func:`sized_size_method` at the key's n. An inflated
        key always runs the index path: it runs the live test itself, inflated (the count
        path computes the uninflated bound from class counts)."""
        if self.inflation != 1.0:
            return SIZE_METHOD_INDEX
        if self.cluster_sizes:
            return sized_size_method(self.test, self.cluster_sizes, self.n)
        return size_method(self.test, self.trades_per_cluster)


class CalibrationCache:
    """(c) and (d) results by (statistic code digest, n, price band, latent rho, ...), the
    level and the price, in a JSON file. A hit counts only after :func:`_cached` has checked
    it is the check asked for; a changed statistic misses."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, Any]:
        try:
            return dict(json.loads(self.path.read_text()))
        except (OSError, ValueError):
            return {}

    def get(self, key: str) -> dict[str, Any] | None:
        hit = self._load().get(key)
        return dict(hit) if isinstance(hit, Mapping) else None

    def put(self, key: str, value: Mapping[str, Any]) -> None:
        data = self._load()
        data[key] = dict(value)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        tmp.replace(self.path)


def payoff_digest(
    price_band: tuple[int, int], size: int, trades_per_cluster: int,
    buffer: int = SLIPPAGE_BUFFER_CENTS,
) -> str:  # fmt: skip
    """The payoff model a calibration simulated: the price band, the size, the trades per
    cluster, the fee function's and the P&L function's code (:func:`_code_text`) and the
    buffer."""
    from sibyl.learning import alpha_event_ledger as ael

    blob = _canonical({
        "band": price_band, "size": size, "tpc": trades_per_cluster,
        "buffer": buffer, "fee": _code_text(ael.kalshi_fee_cents),
        "pnl": _code_text(trade_pnl_cents),
    })  # fmt: skip
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def declared_ns(spec: Mapping[str, Any], inflation: float = 1.0) -> list[int]:
    """Every decidable ``detectable_effect`` n, ascending: the candidates freeze sizes n
    from at the committed alpha (the smallest that passes (c) and (d)). An n counts against
    the cluster floor as ``n / inflation`` (:func:`hunt_clusters.effective_clusters`; 1.0
    outside :data:`KAPPA_DOMAINS`, where it is n)."""
    ns = sorted(
        int(e["n_clusters"])
        for e in spec.get("detectable_effect") or []
        if isinstance(e, Mapping) and e.get("decidable") is True
        and hunt_clusters.effective_clusters(int(e["n_clusters"]), inflation) >= CLUSTER_FLOOR
    )  # fmt: skip
    if not ns:
        raise SpecRefused(
            f"detectable_effect has no decidable n at the {CLUSTER_FLOOR}-cluster floor"
            + ("" if inflation == 1.0 else f" (n / {inflation:.4g}, the variance inflation)")
        )
    return ns


def calibration_key(
    spec: Mapping[str, Any],
    n: int | None = None,
    *,
    cluster_sizes: ClusterSizes | None = None,
    inflation: float = 1.0,
) -> CalibrationKey:
    """The cache key of a spec's (c)/(d) checks, from its ``calibration`` block
    (``price_band`` [lo, hi] in cents, latent ``rho``, ``trades_per_cluster``), its trade
    size, its test, its cluster definition, its payoff model and ``n`` (default: the first
    decidable n). The level and its B are part of each check's cache entry.
    ``cluster_sizes`` (the spec's TRAIN distribution, :func:`train_cluster_sizes`) selects
    the TRAIN-sizes design, which freeze and preflight always pass; without it the key is
    the fixed design at ``trades_per_cluster`` (a direct call, never a freeze)."""
    cal = spec.get("calibration") or {}
    band = cal.get("price_band")
    if not (isinstance(band, Sequence) and len(band) == 2):
        raise SpecRefused("calibration.price_band [lo, hi] is required")
    pb = (int(band[0]), int(band[1]))
    size = declared_size(spec)
    tpc = int(cal.get("trades_per_cluster", 1))
    buffer = spec_buffer(spec)
    return CalibrationKey(
        statistic_digest=statistic_code_digest(),
        test=str((spec.get("bar") or {}).get("test")),
        n=declared_n(spec) if n is None else n,
        price_band=pb,
        rho=float(cal.get("rho", 0.0)),
        size=size,
        trades_per_cluster=tpc,
        cluster=str((spec.get("unit") or {}).get("cluster") or ""),
        payoff_digest=payoff_digest(pb, size, tpc, buffer),
        buffer=buffer,
        cluster_sizes=() if cluster_sizes is None else as_cluster_sizes(cluster_sizes),
        inflation=inflation,
    )


def _checked_hit(
    hit: Mapping[str, Any], *, kind: str, alpha: float, price: int, reps_min: int,
    method: str = SIZE_METHOD_INDEX, design: str = DESIGN_FIXED, sizes_digest: str = "",
) -> SimCheck | None:  # fmt: skip
    """A cached check counts only when it IS the check asked for (ADR-032 A7): its kind,
    level, live B, price, limit and method are the requested ones, it ran at least the
    required reps and its near-tie count is a count (0 on the index path); its ``ok`` is
    recomputed from its rate, never read. Anything else is recomputed (an entry written
    before the count path reads as index, so it never counts as a multinomial one; one
    written before #2670 reads as the fixed design, so it never serves a TRAIN-sizes
    check, and a TRAIN-sizes entry serves only its own distribution's digest)."""
    try:
        c = SimCheck(**hit)
    except TypeError:
        return None
    limit = POWER_FLOOR if kind == "power" else size_limit(alpha)
    if (
        c.kind != kind or c.alpha != alpha or c.b != live_b(alpha) or c.price != price
        or c.limit != limit or not _real(c.rate) or type(c.reps) is not int or c.reps < reps_min
        or c.method != method or type(c.near_ties) is not int or not 0 <= c.near_ties <= c.reps
        or (c.method == SIZE_METHOD_INDEX and c.near_ties != 0)
        or c.design != design or c.sizes_digest != sizes_digest
    ):  # fmt: skip
        return None
    ok = c.rate >= limit if kind == "power" else c.rate <= limit
    return dataclasses.replace(c, ok=ok)


def _cached(
    cache: CalibrationCache | None, key: str, run: Callable[[], SimCheck], *, kind: str,
    alpha: float, price: int, reps_min: int, method: str = SIZE_METHOD_INDEX,
    design: str = DESIGN_FIXED, sizes_digest: str = "",
) -> SimCheck:  # fmt: skip
    label = {"kind": kind, "alpha": alpha, "price": price, "method": method}
    if cache is not None and (hit := cache.get(key)) is not None:
        checked = _checked_hit(
            hit,
            kind=kind,
            alpha=alpha,
            price=price,
            reps_min=reps_min,
            method=method,
            design=design,
            sizes_digest=sizes_digest,
        )
        if checked is not None:
            _emit({"event": "check_cached", **label, "rate": checked.rate})
            return checked
    _emit({"event": "check_start", **label})
    out = run()
    if cache is not None:
        cache.put(key, out.__dict__)
    _emit({"event": "check_done", **label, "rate": out.rate, "ok": out.ok,
           "near_ties": out.near_ties})  # fmt: skip
    return out


def band_prices(price_band: tuple[int, int]) -> list[int]:
    """The prices (c) certifies: the band's low, mid and high (ADR-032 A15)."""
    lo, hi = price_band
    return sorted({lo, (lo + hi) // 2, hi})


def calibrate(
    key: CalibrationKey,
    *,
    alpha: float,
    target_c: float,
    cache: CalibrationCache | None,
    reps_override: int | None = None,
    power_reps: int = POWER_REPS,
) -> list[SimCheck]:
    """The smoke size check at 0.05, the size CERTIFICATE at the committed ``alpha`` at the
    band's low, mid and high price, and the power check of the spec's target at the mid:
    each computed lazily per level and price and cached by key. ``reps_override`` and
    ``power_reps`` are for this function's own tests: :func:`freeze` takes neither, and a
    cached short run never counts at the full reps. The size checks run by
    ``key.size_method`` (:func:`size_certificate`): an index-method entry's key is the text
    written before the count path; a multinomial entry's adds its method and
    :func:`count_code_digest`. The power check is unchanged (index, full B).

    A TRAIN-sizes key (#2670) runs every check, size and power, under that design
    (:func:`size_certificate`, :func:`sized_power_check`), and each of its keys adds
    ``|design=train_sizes|sizes=<cluster_sizes_digest>|sim=<design_code_digest>`` after the
    reps, so a fixed-design entry (every entry written before #2670) never serves it and a
    certificate for one distribution never serves another."""
    mid = (key.price_band[0] + key.price_band[1]) // 2
    sized = bool(key.cluster_sizes)
    design_kw: dict[str, Any] = (
        {"cluster_sizes": key.cluster_sizes} if sized
        else {"trades_per_cluster": key.trades_per_cluster}
    )  # fmt: skip
    common: dict[str, Any] = {
        "test": key.test, "n": key.n, "size": key.size, "rho": key.rho, **design_kw,
        "buffer": key.buffer,
        # an inflated key runs only the index path, whose checks take it (size_method)
        **({} if key.inflation == 1.0 else {"inflation": key.inflation}),
    }  # fmt: skip
    dtag = (
        f"|design={DESIGN_TRAIN_SIZES}|sizes={key.sizes_digest}|sim={design_code_digest()}"
        if sized else ""
    )  # fmt: skip
    tag = f"{key.text()}|reps={reps_override}{dtag}"
    sm = key.size_method
    ident: dict[str, Any] = {"design": key.design, "sizes_digest": key.sizes_digest}
    power = sized_power_check if sized else power_check
    mtag = "" if sm == SIZE_METHOD_INDEX else f"|method={sm}|count={count_code_digest()}"

    def need(a: float) -> int:
        return size_reps(a) if reps_override is None else reps_override

    out = [
        _cached(cache, f"{tag}|size@0.05|B={live_b(0.05)}{mtag}|p={mid}", lambda: size_certificate(
            method=sm, **common, price=mid, alpha=0.05, reps=reps_override, smoke=True),
            kind="size_smoke", alpha=0.05, price=mid, reps_min=need(0.05), method=sm, **ident),
    ]  # fmt: skip
    for price in band_prices(key.price_band):
        out.append(_cached(
            cache, f"{tag}|size@{alpha!r}|B={live_b(alpha)}{mtag}|p={price}",
            functools.partial(size_certificate, method=sm, **common, price=price, alpha=alpha,
                              reps=reps_override),
            kind="size", alpha=alpha, price=price, reps_min=need(alpha), method=sm, **ident,
        ))  # fmt: skip
    out.append(_cached(
        cache, f"{tag}|power@{alpha!r}|B={live_b(alpha)}|t={target_c!r}|r={power_reps}|p={mid}",
        lambda: power(**common, price=mid, alpha=alpha, target_c=target_c, reps=power_reps),
        kind="power", alpha=alpha, price=mid, reps_min=power_reps, **ident,
    ))  # fmt: skip
    return out


# ── the ledger: research_verdicts rows, by STAGE, read fail-closed ─────────────

_LEDGER_COLUMNS = (
    "subject_fingerprint", "stage", "outcome", "reason_code", "reason_detail", "bar", "verdict_id",
)  # fmt: skip
_LEDGER_ROWS = f"""
    SELECT {", ".join(_LEDGER_COLUMNS)}
    FROM research_verdicts
    WHERE subject_kind = %s AND domain = %s
"""  # noqa: S608 — the columns are constants
_LOCK = "SELECT pg_advisory_xact_lock(hashtext(%s))"


def domain_lock(domain: str) -> str:
    """The ONE advisory lock of a domain's hunt ledger (ADR-032 A9): every charge, window
    and season write, and every look, takes it before its locked re-read, so a check that
    spans families (a holdout vs a forward span) runs under the lock that orders them."""
    return f"hunt:{domain}"


def _json_field(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _read_ledger(cur: Any, domain: str) -> list[dict[str, Any]]:
    """Every hunt row of ``domain``, on the caller's cursor. NOT fail-soft: an error raises
    (ADR-032 A12: an unreadable ledger is never "nothing spent")."""
    cur.execute(_LEDGER_ROWS, (HUNT_SUBJECT_KIND, domain))
    return [dict(zip(_LEDGER_COLUMNS, row, strict=True)) for row in cur.fetchall()]


@dataclass(frozen=True)
class LedgerState:
    charges: int
    passed: bool
    exposed: bool
    charged_fingerprints: frozenset[str]

    @property
    def retired(self) -> bool:
        return self.charges >= MAX_VALIDATES_PER_WINDOW or self.passed or self.exposed


def window_state(rows: Iterable[Mapping[str, Any]], window: str) -> LedgerState:
    """A validate window's spend from its rows: charges counted by STAGE (never outcome:
    ABANDONED has its ordinary meaning elsewhere), retired by its 10th charge, its first
    PASS, or a HOLDOUT_EXPOSED row (no refund)."""
    charges, passed, exposed, fps = 0, False, False, set()
    for r in rows:
        d = _json_field(r.get("reason_detail"))
        if d.get("window") != window:
            continue
        if r.get("stage") == STAGE_CHARGE:
            charges += 1
            fps.add(str(r.get("subject_fingerprint")))
        elif r.get("stage") == STAGE_VALIDATE and r.get("outcome") == "PASS":
            passed = True
        elif r.get("stage") == STAGE_RETIRE and r.get("reason_code") == HOLDOUT_EXPOSED:
            exposed = True
    return LedgerState(charges, passed, exposed, frozenset(fps))


def season_charges(rows: Iterable[Mapping[str, Any]], season: str) -> tuple[int, frozenset[str]]:
    """A domain-season's committed forward charges (by stage) and their fingerprints."""
    n, fps = 0, set()
    for r in rows:
        if (
            r.get("stage") == STAGE_FWD_CHARGE
            and _json_field(r.get("reason_detail")).get("season") == season
        ):
            n += 1
            fps.add(str(r.get("subject_fingerprint")))
    return n, frozenset(fps)


def family_k(rows: Iterable[Mapping[str, Any]]) -> int:
    """ADR-032 §7: K = the specs with a COMMITTED charge row (validate or forward). Freeze
    refusals and screen kills are not K (they are the graveyard's k of n)."""
    return len({str(r.get("subject_fingerprint")) for r in rows if r.get("stage") in CHARGE_STAGES})


@dataclass(frozen=True)
class Window:
    """An operator-opened validate window (ADR-032 §3): its holdout range (the TRAIN /
    holdout split), its season, and the unseen units (clusters) its holdout holds. ``status``
    is ``open`` as recorded; a later close record is its own row, never an edit of this one."""

    window: str
    start: str  # ISO date
    end: str  # ISO date
    season: str
    units: int
    status: str = "open"
    #: crypto only (plan step 1b): the sha256 of the holdout store's MANIFEST.jsonl bytes at
    #: window open; ``hunt_crypto.load_holdout`` refuses a manifest that is not it. None for
    #: every other domain (their records carry no such key).
    holdout_manifest_sha: str | None = None


#: The crypto window record's manifest key (:attr:`Window.holdout_manifest_sha`).
HOLDOUT_MANIFEST_SHA = "holdout_manifest_sha"


def crypto_window_problems(
    start: str, end: str, holdout_manifest_sha: Any, split: Any = None
) -> list[str]:
    """Why a CRYPTO window may not open (plan step 1b; empty: it may): its range must be
    the committed split's holdout range exactly (``configs/hunt/crypto_split.toml``, or
    ``split``), and it must record the holdout store's manifest sha256
    (``scripts/crypto_backfill.py``'s end line prints it). The units stay the operator's
    (a calendar count, plan §9.3)."""
    from sibyl.research import hunt_crypto_split  # noqa: PLC0415 — hunt.py's imports are cited

    split = split if split is not None else hunt_crypto_split.load_crypto_split()
    out: list[str] = []
    want = (split.holdout_start.isoformat(), split.holdout_end.isoformat())
    if (start, end) != want:
        out.append(f"a crypto window's holdout [{start}, {end}] is not the split's holdout"
                   f" [{want[0]}, {want[1]}]")  # fmt: skip
    if not (isinstance(holdout_manifest_sha, str) and _SHA256.match(holdout_manifest_sha)):
        out.append(f"a crypto window records the holdout manifest's sha256:"
                   f" {HOLDOUT_MANIFEST_SHA} {holdout_manifest_sha!r} is not one")  # fmt: skip
    return out


def windows_of(rows: Iterable[Mapping[str, Any]]) -> dict[str, Window]:
    """Every recorded window of the domain, by id. A malformed record refuses (it was
    written by :func:`open_window`, which parses everything it writes)."""
    out: dict[str, Window] = {}
    for r in rows:
        if r.get("stage") != STAGE_WINDOW:
            continue
        d = _json_field(r.get("reason_detail"))
        start, end = iso_range(d.get("holdout"), f"window record {d.get('window')!r}")
        units = d.get("units")
        if not d.get("window") or type(units) is not int:
            raise SpecRefused(f"malformed window_open record {d!r}")
        msha = d.get(HOLDOUT_MANIFEST_SHA)
        if msha is not None and not (isinstance(msha, str) and _SHA256.match(msha)):
            raise SpecRefused(f"malformed window_open record {d!r}: {HOLDOUT_MANIFEST_SHA}")
        out[str(d["window"])] = Window(str(d["window"]), start, end, str(d.get("season")),
                                       units, str(d.get("status") or "open"),
                                       msha)  # fmt: skip
    return out


def _prior_windows(rows: list[dict[str, Any]], window: str) -> list[tuple[str, str]]:
    """Every OTHER window's holdout range: its operator record, and the ``bar.window`` any
    charge row carries."""
    out = [(w.start, w.end) for w in windows_of(rows).values() if w.window != window]
    for r in rows:
        if r.get("stage") != STAGE_CHARGE:
            continue
        if _json_field(r.get("reason_detail")).get("window") == window:
            continue
        w = _json_field(r.get("bar")).get("window")
        if w:
            out.append(iso_range(w, "a charge row's bar.window"))
    return out


def _window_problem(rows: list[dict[str, Any]], window: str, start: str, end: str) -> str | None:
    """ADR-032 §3 / A5: a window's holdout range is disjoint from, and later than, every
    prior window's (dates parsed, never compared as caller text)."""
    for _, prior_end in _prior_windows(rows, window):
        if prior_end >= start:
            return (
                f"window {window} [{start}, {end}] is not later than a prior window"
                f" ending {prior_end}"
            )
    return None


# ── the strict writes ──────────────────────────────────────────────────────────


def _insert(cur: Any, **fields: Any) -> int | None:
    """The STRICT writer (verdicts.insert_verdict_on): an error raises; None means the
    idempotency key (a slot) is already taken."""
    return insert_verdict_on(
        cur,
        subject_kind=HUNT_SUBJECT_KIND,
        source="sibyl.research.hunt",
        write_trigger=fields.pop("write_trigger", "hunt"),
        **fields,
    )


def _not_passed_row(
    cur: Any, *, fp: str, name: str, domain: str, definition: Mapping[str, Any], stage: str,
    key: str, written_by: str, charge_id: Any, extra: Mapping[str, Any] | None = None,
    generator_fp: str,
) -> int | None:  # fmt: skip
    """Every non-PASS outcome (FAIL, INSUFFICIENT, a shortfall, a crash) as ONE value:
    outcome FAIL, reason_code ``HUNT_NON_PASS`` (ADR-032 §4), visible as that one value to
    ``recent_failures``. The only detail is the charge it binds to (§8), which is the same
    whatever happened; no bound, n, effect, runtime or B, in any column. Nothing else
    reports it either: no log line tells a crash from a FAIL (ADR-032 A13). ``extra`` is the
    spec's declared fill mode (``size_unverified``): a property of the SPEC, the same
    whatever happened, so it tells nothing about the outcome; so is ``generator_fp`` (the
    spec's :func:`generator_fingerprint`, audit gap 11, for audit). A FORWARD look's
    ``extra`` also carries its P&L and ``pnl_computed`` (ADR-032 Amendment 2026-10-24):
    stored on the row, never shown to a generator-facing reader before the season clock
    passes (``verdicts.GENERATOR_REASON_DETAIL_FIELDS``, ``pnl_released``); to the
    generator the row stays this one value."""
    return _insert(
        cur, subject_id=name, domain=domain, definition=definition, outcome="FAIL", stage=stage,
        reason_code=NOT_PASSED, idempotency_key=key, written_by=written_by,
        reason_detail={"charge_verdict_id": charge_id, **(extra or {}),
                       GENERATOR_FINGERPRINT: generator_fp},
    )  # fmt: skip


def record_holdout_exposure(
    db: Any, *, domain: str, window: str, written_by: str, why: str
) -> None:
    """ADR-032 A7: a read of a window's holdout rows outside a charged validate retires the
    window (HOLDOUT_EXPOSED), with no refund. ``why`` is kept off the row (one reason)."""
    del why  # logged by the caller only; the row carries the reason code alone
    with db.transaction() as conn, conn.cursor() as cur:
        _insert(
            cur, subject_id=f"window:{window}", domain=domain, definition={"window": window},
            outcome="ABANDONED", stage=STAGE_RETIRE, reason_code=HOLDOUT_EXPOSED,
            idempotency_key=f"hunt-exposed:{domain}:{window}", written_by=written_by,
            reason_detail={"window": window},
        )  # fmt: skip


# ── SEASONS: operator-recorded, one open per domain (ADR-032 B2) ───────────────


@dataclass(frozen=True)
class Season:
    season: str
    #: ISO date: the season clock; the season is open through this date. None: a
    #: FORWARD-ONLY season, open with no end (forward charges only; no validate window).
    clock_end: str | None


#: The day an open-ended range (a forward-only season's span) is compared as.
OPEN_END = date.max.isoformat()


def open_season_of(rows: Iterable[Mapping[str, Any]], today: date) -> Season | None:
    """The domain's OPEN season: its recorded season whose clock has not passed, or a
    forward-only one (a row recording ``forward_only: true`` with ``clock_end`` null, which
    never passes). None when no season is open (then nothing may be charged: fail-closed);
    a row with no clock that does not declare itself forward-only is not open."""
    open_: list[Season] = []
    for r in rows:
        if r.get("stage") != STAGE_SEASON:
            continue
        d = _json_field(r.get("reason_detail"))
        if not d.get("season"):
            continue
        if d.get("forward_only") is True and "clock_end" in d and d["clock_end"] is None:
            open_.append(Season(str(d["season"]), None))
            continue
        if not d.get("clock_end"):
            continue
        clock = iso_day(d["clock_end"], f"season {d['season']!r} clock")
        if clock >= today.isoformat():
            open_.append(Season(str(d["season"]), clock))
    return max(open_, key=lambda x: x.clock_end or OPEN_END) if open_ else None


def pnl_released(season_row: Mapping[str, Any] | None, today_et: date) -> bool:
    """Whether a forward verdict's stored P&L may reach a GENERATOR-facing reader (ADR-032
    Amendment 2026-10-24, dro: "Store it, hide from generator"): only once its season's
    clock has PASSED, i.e. the season record's ``clock_end`` is strictly before
    ``today_et`` (the hunt's day, :data:`HUNT_DAY_BASIS`: America/New_York). A season is
    open through its clock (:func:`open_season_of` keeps ``clock >= today``), so the clock
    day itself is not released. NEVER for a forward-only season (``forward_only`` recorded
    as anything but false, or no clock): it never passes. Fails CLOSED: no season row, a
    row that is not a ``season_open`` record, an unreadable detail or a malformed clock is
    not released."""
    if not isinstance(season_row, Mapping) or season_row.get("stage") != STAGE_SEASON:
        return False
    if type(today_et) is not date:  # a datetime has no single ET day here
        return False
    d = _json_field(season_row.get("reason_detail"))
    if "forward_only" in d and d["forward_only"] is not False:
        return False
    raw = d.get("clock_end")
    if not isinstance(raw, str):
        return False
    try:
        clock = iso_day(raw, "the season clock")
    except SpecRefused:
        return False
    return clock < today_et.isoformat()


def open_season(
    db: Any, *, domain: str, season: str, clock_end: str | None, opened_by: str, today: date
) -> Season:
    """Record a domain's season (an OPERATOR action, ADR-032 B2): an identifier never
    derived from, or equal to, a window id, with its clock. At most one season per domain
    is open: a new one opens only after the previous season's clock has passed.
    ``clock_end=None`` records a FORWARD-ONLY season (dro 2026-10-23): open with no end,
    for forward charges only. It never passes, so the domain opens no other season."""
    if domain not in HUNT_DOMAINS:
        raise SpecRefused(f"domain {domain!r} is not in the closed domain set")
    if clock_end is not None:
        clock_end = iso_day(clock_end, "the season clock")  # a malformed clock refuses
    if not season or (clock_end is not None and clock_end < today.isoformat()):
        raise SpecRefused("a season needs an id and a clock that has not passed")
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_LOCK, (domain_lock(domain),))
        rows = _read_ledger(cur, domain)
        windows = {str(_json_field(r.get("reason_detail")).get("window")) for r in rows}
        if season in windows:
            raise SpecRefused(f"season {season!r} is a window id: a season is never a window")
        current = open_season_of(rows, today)
        if current is not None:
            raise SpecRefused(
                f"season {current.season!r} is open until"
                f" {current.clock_end or 'no end (forward-only)'}: one at a time"
            )
        if any(
            r.get("stage") == STAGE_SEASON
            and _json_field(r.get("reason_detail")).get("season") == season
            for r in rows
        ):
            raise SpecRefused(f"season {season!r} was already recorded")
        _insert(
            cur, subject_id=f"season:{season}", domain=domain, definition={"season": season},
            outcome="ABANDONED", stage=STAGE_SEASON, reason_code="season_open",
            idempotency_key=f"hunt-season:{domain}:{season}", written_by=opened_by,
            write_trigger="operator", reason_detail={
                "season": season, "clock_end": clock_end,
                **({"forward_only": True} if clock_end is None else {}),
                "opened": today.isoformat(),
            },
        )  # fmt: skip
    return Season(season, clock_end)


def open_window(
    db: Any, *, domain: str, window: str, start: str, end: str, season: str, units: int,
    opened_by: str, today: date, holdout_manifest_sha: str | None = None, split: Any = None,
    holdout_vd_count: Any = None,
) -> Window:  # fmt: skip
    """Record a validate window (an OPERATOR action, ADR-032 §3): its holdout range, its
    season and the unseen units (clusters) the holdout holds, which bound a validate's n
    (§6). Under the domain lock: the dates parse and start <= end; the range is later than,
    and disjoint from, every prior window, and disjoint from every charged forward span;
    ``season`` is the domain's open season; the id is new and is never a season id. Only a
    recorded window is ever charged, and only with this range. A CRYPTO window also needs
    :func:`crypto_window_problems` empty (the split's holdout range, the manifest's sha256,
    which it records) and ``holdout_vd_count`` the int 0 (the operator's attested result of
    ``hunt_crypto.holdout_vd_count_sql``, recorded with who attested it and the sha256 of
    that SQL's exact text: ``hunt_crypto.holdout_vd_record``); every other domain takes no
    manifest sha and no count, and records neither."""
    if domain not in HUNT_DOMAINS:
        raise SpecRefused(f"domain {domain!r} is not in the closed domain set")
    if not window or not isinstance(window, str):
        raise SpecRefused("a window needs a window id")
    lo, hi = iso_range({"start": start, "end": end}, f"window {window}'s holdout")
    if type(units) is not int or units < 1:
        raise SpecRefused(f"units {units!r} is not an int >= 1 (the holdout's unseen clusters)")
    crypto: dict[str, Any] = {}
    if domain == "crypto":
        # local: hunt_crypto imports hunt
        from sibyl.research import hunt_crypto, hunt_crypto_split  # noqa: PLC0415

        split = split if split is not None else hunt_crypto_split.load_crypto_split()
        problems = crypto_window_problems(lo, hi, holdout_manifest_sha, split)
        vd = hunt_crypto.holdout_vd_problem(holdout_vd_count)
        if vd:
            problems.append(vd)
        if problems:
            raise SpecRefused("; ".join(problems))
        crypto = {HOLDOUT_MANIFEST_SHA: holdout_manifest_sha,
                  **hunt_crypto.holdout_vd_record(split)}  # fmt: skip
    elif holdout_manifest_sha is not None:
        raise SpecRefused(f"{HOLDOUT_MANIFEST_SHA} is a crypto window's record only")
    elif holdout_vd_count is not None:
        raise SpecRefused("holdout_vd_count is a crypto window's record only")
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_LOCK, (domain_lock(domain),))
        rows = _read_ledger(cur, domain)
        seasons = {
            str(_json_field(r.get("reason_detail")).get("season"))
            for r in rows if r.get("stage") == STAGE_SEASON
        }  # fmt: skip
        if window in seasons:  # (the season named must be open, so it is recorded)
            raise SpecRefused(f"window {window!r} is a season id: a window is never a season")
        current = open_season_of(rows, today)
        if current is None or current.season != season:
            raise SpecRefused(
                f"season {season!r} is not the domain's open season"
                f" ({current.season if current else 'none open'})"
            )
        if current.clock_end is None:
            raise SpecRefused(
                f"season {season!r} is forward-only (no clock): no validate window opens in it"
            )
        if window in windows_of(rows):
            raise SpecRefused(f"window {window!r} was already recorded")
        problem = _window_problem(rows, window, lo, hi)
        if problem:
            raise SpecRefused(problem)
        for s0, e0 in _spans(rows, STAGE_FWD_CHARGE, "span"):
            if s0 <= hi and e0 >= lo:
                raise SpecRefused(
                    f"window {window}'s holdout [{lo}, {hi}] overlaps a charged forward span"
                    f" [{s0}, {e0}]: a holdout must be unread"
                )
        _insert(
            cur, subject_id=f"window:{window}", domain=domain, definition={"window": window},
            outcome="ABANDONED", stage=STAGE_WINDOW, reason_code="window_open",
            idempotency_key=f"hunt-window:{domain}:{window}", written_by=opened_by,
            write_trigger="operator", reason_detail={
                "window": window, "holdout": {"start": lo, "end": hi}, "season": season,
                "units": units, "status": "open", "opened": today.isoformat(), **crypto,
            },
        )  # fmt: skip
    return Window(
        window, lo, hi, season, units, holdout_manifest_sha=crypto.get(HOLDOUT_MANIFEST_SHA)
    )


# ── FREEZE: refusals, controls, calibration at the candidate alpha, the charge ─


@dataclass(frozen=True)
class FreezeReceipt:
    """A frozen, charged spec: its slot ``i`` (or forward ``j``), the committed alpha, the
    n it was sized at, and the calibration it was admitted on."""

    kind: str  # "validate" or "forward"
    digest: str
    fingerprint: str
    slot: int
    alpha: float
    n: int
    controls: list[ControlResult]
    calibration: list[SimCheck]
    #: The committed charge row's ``verdict_id`` (a result binds to it, ADR-032 §8): the
    #: id ``hunt_crypto.load_holdout`` re-reads the charge by. None where unknown.
    charge_verdict_id: Any = None


class _ForwardFamilyRetired(Exception):
    pass


class AlreadyCharged(SpecRefused):
    """This fingerprint already holds its window's charge: resume its look with
    :func:`receipt_for` when it has no verdict (a crash between charge and look)."""


def _schedule(slot: int) -> float:
    return alpha_i(slot)  # beta_j has the same form: 0.05 * 6 / (pi^2 j^2)


def _size_n(
    spec: Mapping[str, Any], *, alpha: float, cache: CalibrationCache | None,
    cluster_sizes: ClusterSizes, fits: Callable[[int], str | None] | None = None,
    inflation: float = 1.0,
) -> tuple[int | None, list[SimCheck], list[dict[str, Any]], list[str]]:  # fmt: skip
    """n at ``alpha``: the smallest declared decidable n that fits the unseen units
    (``fits`` returns why it does not, §6) and whose size certificate and target power both
    pass there (ADR-032 A9, B6: n is computed at the alpha the charge commits). An n that
    does not fit is skipped, never calibrated, so a larger reachable n is still tried.
    Returns n (None if none passes), its checks, every calibrated n's checks (A26), and
    why each skipped n did not fit. Every check simulates the spec's TRAIN
    ``cluster_sizes`` (#2670; required, never the fixed design), through the live test at
    ``inflation`` (:func:`inflated_live_bound`): the test the look will run, at the real n."""
    sizes = as_cluster_sizes(cluster_sizes)
    target = float(spec["target_effect_c"])
    last: list[SimCheck] = []
    tried: list[dict[str, Any]] = []
    short: list[str] = []
    for n in declared_ns(spec, inflation):
        why = fits(n) if fits is not None else None
        if why:
            short.append(why)
            continue
        key = calibration_key(spec, n, cluster_sizes=sizes, inflation=inflation)
        last = calibrate(key, alpha=alpha, target_c=target, cache=cache)
        tried.append({"n": n, "checks": [c.__dict__ for c in last]})
        if all(c.ok for c in last):
            return n, last, tried, short
    return None, last, tried, short


def _train_fills(spec: Mapping[str, Any], rule: Rule, train: Book) -> list[Fill]:
    """The spec's own rule once over TRAIN, as freeze runs it: its quote age, buffer,
    declared size and fill mode, one exposure unit per event where the domain needs it
    (:func:`rule_fills`; a rule bug raises SpecRefused)."""
    return rule_fills(rule, train, census={}, **spec_scoring(spec))


def train_cluster_sizes(
    spec: Mapping[str, Any], rule: Rule, train: Book, train_outcomes: Mapping[str, str]
) -> ClusterSizes:
    """The spec's TRAIN cluster-size distribution (#2670): its OWN rule's TRAIN fills
    (:func:`_train_fills`, as :func:`train_estimate` counts them: settled fills only), each
    cluster's trade count ``m_g / size``, tallied as sorted ``(trades, clusters)`` pairs.
    Computed from TRAIN, never read from the spec, so a spec cannot declare a friendlier
    design; empty when no fill settles (:func:`train_problems` refuses that spec)."""
    size = declared_size(spec)
    tally: dict[int, int] = {}
    for m in cluster_contracts(_train_fills(spec, rule, train), train_outcomes).values():
        if m % size:
            raise SpecRefused(f"a TRAIN cluster's {m} contracts are not whole trades of {size}")
        tally[m // size] = tally.get(m // size, 0) + 1
    return tuple(sorted(tally.items()))


def _sizes_detail(sizes: ClusterSizes) -> dict[str, Any]:
    """The charge row's record of the design it was admitted on."""
    return {"cluster_sizes": [list(p) for p in sizes],
            "cluster_sizes_digest": cluster_sizes_digest(sizes)}  # fmt: skip


def train_estimate(
    spec: Mapping[str, Any], rule: Rule, train: Book, train_outcomes: Mapping[str, str]
) -> float | None:
    """ADR-032 §6's TRAIN estimate ``R = sum T_g / sum m_g``: net cents (after the fee and
    ``size * slippage_c``) per SETTLED contract, over the spec's own rule's TRAIN fills
    (:func:`_train_fills`; a fill on an unsettled ticker counts in neither sum). None when
    no contract settles. Read-only and deterministic: the cap a cycle applies before any
    alpha, ``min(5, 0.5 * R)``, is the one :func:`train_problems` enforces with it."""
    fills = _train_fills(spec, rule, train)
    contracts = sum(cluster_contracts(fills, train_outcomes).values())
    if contracts == 0:
        return None
    return sum(cluster_pnl(fills, train_outcomes, {}).values()) / contracts


# ── the sd-ratio guard (tau 2026-10-23): can the simulator model this population? ──
#
# (c) and (d) certify the live test on the TRAIN-sizes design (#2670). That is only
# meaningful if the design's per-cluster spread matches the population's: a simulation
# whose pooled-ratio sd is below TRAIN's makes power optimistic and a certified n too
# small. So, before ANY calibration check runs, freeze and preflight compare the two with
# exactly the quantities #2672's sd pin uses (test_hunt_cluster_sizes.py), and refuse when
# the simulated sd is below SD_RATIO_FLOOR x TRAIN's. The refusal says the simulator cannot
# model the population, nothing against the trade: it is UNBURIED (the class of #2665's
# N_FOR_TARGET_UNDERPOWERED), so the fingerprint stays free. Rho calibration is not done
# here; this is the tripwire. Only the bootstrap-t (the pooled ratio) is guarded.

#: Refuse when sd_sim / sd_train < this. Strict: a ratio of exactly 0.95 PASSES.
SD_RATIO_FLOOR = 0.95
#: The guard's simulation is ONE fixed draw: deterministic, and cheap at this size.
SD_GUARD_SEED = 0
SD_GUARD_CLUSTERS = 200_000
#: The refusal's code (never buries the fingerprint).
SD_RATIO_UNMODELLED = "SD_RATIO_UNMODELLED"
#: The stage of an unburied freeze refusal: not in ``verdicts.HUNT_VISIBLE_STAGES``, so
#: ``recent_failures`` never lists the spec as tried and failed.
STAGE_FREEZE_REFUSED = STAGE_FREEZE + "_refused"


def pooled_ratio_sd(gains: np.ndarray, contracts: np.ndarray) -> float | None:
    """The pooled ratio's effective per-cluster sd, #2672's pin formula: sd(T_g - R m_g,
    ddof=1) / mean(m), R = sum T / sum m. None for fewer than 2 clusters."""
    if gains.shape[0] < 2:
        return None
    r = gains.sum() / contracts.sum()
    return float(np.std(gains - r * contracts, ddof=1) / contracts.mean())


def sd_ratio_refused(sd_sim: float, sd_train: float | None) -> bool:
    """True unless ``sd_sim / sd_train >= SD_RATIO_FLOOR`` (strict ``<`` refuses, so the
    floor itself passes). An unmeasurable TRAIN sd (None, NaN, <= 0) refuses: fail
    closed."""
    if sd_train is None or not sd_train > 0:
        return True
    return sd_sim / sd_train < SD_RATIO_FLOOR


@dataclass(frozen=True)
class SdRatio:
    """The guard's measurement: both sds (cents per contract), their ratio, the inputs
    the simulation was matched to, and the verdict."""

    sd_sim_c: float
    sd_train_c: float | None
    ratio: float | None
    p_win: float
    price: int
    size: int
    rho: float
    buffer: int
    cluster_sizes: ClusterSizes
    seed: int
    clusters: int
    floor: float
    refused: bool

    def detail(self) -> dict[str, Any]:
        """The record in the preflight JSON, the refusal row and the charge row."""
        return {
            "sd_sim_c": self.sd_sim_c, "sd_train_c": self.sd_train_c, "ratio": self.ratio,
            "floor": self.floor, "refused": self.refused, "p_win": self.p_win,
            "price": self.price, "size": self.size, "rho": self.rho, "buffer": self.buffer,
            "cluster_sizes": [list(p) for p in self.cluster_sizes],
            "seed": self.seed, "clusters": self.clusters,
        }  # fmt: skip


def sd_ratio(
    gains: np.ndarray, contracts: np.ndarray, *, cluster_sizes: ClusterSizes, p_win: float,
    price: int, size: int, rho: float, buffer: int,
) -> SdRatio:  # fmt: skip
    """TRAIN's ``[T_g, m_g]`` against :func:`simulate_sized_cluster_gains` at TRAIN's
    cluster sizes, ``rho`` and the matched ``p_win`` / ``price`` (seed
    :data:`SD_GUARD_SEED`, :data:`SD_GUARD_CLUSTERS` clusters), each by
    :func:`pooled_ratio_sd`."""
    sizes = as_cluster_sizes(cluster_sizes)
    sd_train = pooled_ratio_sd(gains, contracts)
    g, _, m = simulate_sized_cluster_gains(
        np.random.default_rng(SD_GUARD_SEED), n_clusters=SD_GUARD_CLUSTERS,
        cluster_sizes=sizes, price=price, size=size, p_win=p_win, rho=rho, buffer=buffer,
    )  # fmt: skip
    sd_sim = pooled_ratio_sd(g, m)
    assert sd_sim is not None  # SD_GUARD_CLUSTERS >= 2
    ratio = sd_sim / sd_train if sd_train is not None and sd_train > 0 else None
    return SdRatio(sd_sim, sd_train, ratio, p_win, price, size, rho, buffer, sizes,
                   SD_GUARD_SEED, SD_GUARD_CLUSTERS, SD_RATIO_FLOOR,
                   sd_ratio_refused(sd_sim, sd_train))  # fmt: skip


def sd_guard(
    spec: Mapping[str, Any], rule: Rule, train: Book, train_outcomes: Mapping[str, str],
    cluster_sizes: ClusterSizes,
) -> SdRatio | None:  # fmt: skip
    """The guard freeze and preflight both run, on the spec's OWN rule's settled TRAIN
    fills (:func:`_train_fills`): T_g = :func:`cluster_pnl`, m_g = :func:`cluster_contracts`,
    p = their win rate, price = their mean ask (rounded), at the spec's declared size, rho
    and buffer. None for a spec it does not apply to (the exact test, which judges no
    ratio)."""
    if str(spec["bar"]["test"]) != BOOTSTRAP_TEST:
        return None
    fills = _train_fills(spec, rule, train)
    settled = [f for f in fills if train_outcomes.get(f.ticker) in SIDES]
    if not settled:
        raise SpecRefused("the rule settles no TRAIN trade: no sd to guard")
    pnl = cluster_pnl(fills, train_outcomes, {})
    contracts = cluster_contracts(fills, train_outcomes)
    keys = sorted(contracts)
    return sd_ratio(
        np.array([pnl[k] for k in keys], dtype=np.float64),
        np.array([contracts[k] for k in keys], dtype=np.float64),
        cluster_sizes=cluster_sizes,
        p_win=sum(1 for f in settled if train_outcomes[f.ticker] == f.side) / len(settled),
        price=round(sum(f.ask for f in settled) / len(settled)), size=declared_size(spec),
        rho=float(spec["calibration"]["rho"]), buffer=spec_buffer(spec),
    )  # fmt: skip


def sd_ratio_problem(check: SdRatio | None) -> str | None:
    """The refusal text (code first), or None when the guard passes or does not apply."""
    if check is None or not check.refused:
        return None
    shown = "unmeasurable" if check.ratio is None else f"{check.ratio:.4f}"
    return (
        f"{SD_RATIO_UNMODELLED}: the simulated per-cluster sd {check.sd_sim_c:.4g}c is"
        f" {shown} x TRAIN's {check.sd_train_c!r}c, below the {check.floor} floor: the"
        " simulator cannot model this population (nothing against the trade)"
    )


def train_problems(spec: Mapping[str, Any], rule: Rule, train: Book,
                   train_outcomes: Mapping[str, str]) -> list[str]:  # fmt: skip
    """ADR-032 §6 on TRAIN, before any charge. The spec's OWN rule runs once on TRAIN and
    must trade only the declared size (a size bug found after the alpha is spent is too
    late; a rule bug raises). Then: its fills lie inside ``calibration.price_band`` (where
    (c) certified the test, A15); the target is at most min(5¢, 0.5 x the TRAIN estimate
    ``R = sum T_g / sum m_g``), so an estimate <= 0 admits no target (plausibility); and a
    perfect-rule (exact test) admission has >= 1 traded TRAIN cluster and 0 losing ones.
    Every refusal but the band is ``UNDECIDABLE_AT_FREEZE`` (no charge; buries nothing)."""
    fills = _train_fills(spec, rule, train)
    problems: list[str] = []
    lo, hi = (int(x) for x in spec["calibration"]["price_band"])
    outside = sorted({f.ask for f in fills if not lo <= f.ask <= hi})
    if outside:
        problems.append(
            f"TRAIN fills at {outside[:5]}c lie outside calibration.price_band [{lo}, {hi}]:"
            " the size certificate does not cover them"
        )
    per = cluster_pnl(fills, train_outcomes, {})
    target = float(spec["target_effect_c"])
    r_train = train_estimate(spec, rule, train, train_outcomes)
    if r_train is None:
        problems.append(
            f"{UNDECIDABLE_AT_FREEZE}: the rule settles no TRAIN trade, so there is no TRAIN"
            " estimate to cap the target at"
        )
    else:
        cap = min(TARGET_CAP_C, 0.5 * r_train)
        if target > cap:
            problems.append(
                f"{UNDECIDABLE_AT_FREEZE}: target_effect_c {target} exceeds min(5, 0.5 x the"
                f" TRAIN estimate {r_train:.4g}c) = {cap:.4g}c"
            )
    if str(spec["bar"]["test"]) == EXACT_TEST:
        # >= 1 traded cluster is the estimate's own condition above (no settled contract,
        # no cluster); here, 0 of them may lose.
        losing = sum(1 for g in per.values() if g < 0)
        if losing:
            problems.append(
                f"{UNDECIDABLE_AT_FREEZE}: a perfect-rule admission needs >= 1 traded TRAIN"
                f" cluster and 0 losing ones ({losing} of {len(per)} lost)"
            )
    return problems


def _record_undecidable(
    db: Any, spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, kind: str,
    written_by: str, *, checks: list[dict[str, Any]], slot: int | None,
    why: Sequence[str] = (),
) -> None:  # fmt: skip
    """ADR-032 §6: a spec with no decidable n spends no alpha and is recorded as
    ABANDONED, ``UNDECIDABLE_AT_FREEZE``, with its ``detectable_effect`` table, why, and
    (when it got that far) every tried n's checks at the candidate slot. TRAIN-only and
    simulation evidence: nothing here depends on the holdout. Only a closed-set domain is
    written.

    It does NOT bury (tau 2026-10-23, ruling b): power/size evidence, the class of
    ``N_FOR_TARGET_UNDERPOWERED`` and ``SD_RATIO_UNMODELLED``, never a verdict on the trade.
    The row carries no ``generator_fingerprint`` and its stage is not a charge stage, so the
    packet's ledger read (``scripts/hunt/sql/hunt_charges.sql``) never returns it and the
    same spec may be proposed again."""
    domain = str(spec.get("domain") or "")
    if domain not in HUNT_DOMAINS:
        return
    try:
        fp = spec_fingerprint(spec, card, rule, kind)
        definition = fingerprint_definition(spec, card, rule, kind)
    except Exception:  # noqa: BLE001 — a spec too malformed to fingerprint has no row
        return
    with db.transaction() as conn, conn.cursor() as cur:
        _insert(
            cur, subject_id=str(spec.get("name") or fp[:12]), domain=domain,
            definition=definition, outcome="ABANDONED", stage=STAGE_FREEZE,
            reason_code=UNDECIDABLE_AT_FREEZE, written_by=written_by, write_trigger="freeze",
            idempotency_key=f"hunt-undecidable:{fp}:{slot}",
            reason_detail={
                "detectable_effect": list(spec.get("detectable_effect") or []),
                "slot": slot, "checks": checks, "why": list(why),
            },
        )  # fmt: skip


def _record_unburied(
    db: Any, spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, kind: str,
    written_by: str, *, code: str, why: str, detail: Mapping[str, Any],
) -> None:  # fmt: skip
    """A freeze refusal that says nothing against the trade (the class of #2665's
    ``N_FOR_TARGET_UNDERPOWERED``): recorded ABANDONED at :data:`STAGE_FREEZE_REFUSED`
    (never a stage ``recent_failures`` reads) with ``fingerprint: null`` and the spec's
    fingerprint under ``unburied_fingerprint``, so the same spec may be proposed again.
    Idempotent per (fingerprint, measurement): a repeat writes nothing."""
    domain = str(spec.get("domain") or "")
    fp = spec_fingerprint(spec, card, rule, kind)
    body = {"why": why, "fingerprint": None, "unburied_fingerprint": fp, **detail}
    key = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()[:16]
    with db.transaction() as conn, conn.cursor() as cur:
        _insert(
            cur, subject_id=str(spec.get("name") or fp[:12]), domain=domain,
            definition=fingerprint_definition(spec, card, rule, kind), outcome="ABANDONED",
            stage=STAGE_FREEZE_REFUSED, reason_code=code, written_by=written_by,
            write_trigger="freeze", idempotency_key=f"hunt-unburied:{code}:{fp}:{key}",
            reason_detail=body,
        )  # fmt: skip


def _undecidable(problems: Sequence[str]) -> list[str]:
    return [p for p in problems if p.startswith(UNDECIDABLE_AT_FREEZE)]


def _availability_problem(
    spec: Mapping[str, Any], *, kind: str, n: int, record: Window | None, clock: str | None
) -> str | None:
    """ADR-032 §6: n may not exceed the unseen units available to the charge: the window's
    recorded holdout units for a validate; for a forward look, the admitting
    ``detectable_effect`` row's ``date_reached`` (ISO date; the column spec_validate's
    ``hunt_spec.EFFECT_COLUMNS`` checks and the generator emits) must not be after the
    season clock (a forward-only season has none: any parsed date_reached fits)."""
    if kind == "validate":
        units = record.units if record is not None else 0
        if n > units:
            return (
                f"{UNDECIDABLE_AT_FREEZE}: n {n} exceeds the window's {units} unseen holdout units"
            )
        return None
    row = next(
        (e for e in spec.get("detectable_effect") or []
         if isinstance(e, Mapping) and e.get("decidable") is True and e.get("n_clusters") == n),
        None,
    )  # fmt: skip
    try:
        reached = iso_day((row or {}).get("date_reached"), f"detectable_effect n={n} date_reached")
    except SpecRefused as exc:
        return f"{UNDECIDABLE_AT_FREEZE}: {exc.reason}"
    if clock is not None and reached > clock:
        return (
            f"{UNDECIDABLE_AT_FREEZE}: n {n} is reached by {reached} (date_reached), after the"
            f" season clock {clock}"
        )
    return None


def _validate_window(
    rows: list[dict[str, Any]], *, window: str, season: str, lo: str, hi: str
) -> Window:
    """The operator's record of a validate's window (ADR-032 §3): it must exist, be in the
    card's season, and its range must BE the card's holdout. No card mints a window."""
    record = windows_of(rows).get(window)
    if record is None:
        raise SpecRefused(
            f"window {window!r} has no window_open record: the operator opens a window"
            " (run_spec.py --open-window); a card never mints one"
        )
    if record.season != season:
        raise SpecRefused(
            f"window {window!r} is recorded in season {record.season!r}, not {season!r}"
        )
    if (record.start, record.end) != (lo, hi):
        raise SpecRefused(
            f"the card's holdout [{lo}, {hi}] is not window {window}'s record"
            f" [{record.start}, {record.end}]"
        )
    return record


# ── the burial, enforced at freeze (audit gap 11, review 1) ───────────────────────

#: A freeze refusal: the spec's generator fingerprint already holds a CHARGE row (another
#: window's validate, another season's forward look, ...). The idea spent alpha; it is
#: never charged again. Recorded at :data:`STAGE_FREEZE_REFUSED`, so the refusal itself
#: buries nothing new and is no charge.
GENERATOR_FINGERPRINT_CHARGED = "GENERATOR_FINGERPRINT_CHARGED"
#: A freeze refusal: a charge row of the domain's hunt ledger carries no valid generator
#: fingerprint (written before the field), so freeze cannot say which idea it spent alpha
#: on. The same code ``scripts/hunt/build_packets.py`` refuses the packet with (V2).
LEDGER_CHARGE_UNKEYED = "LEDGER_CHARGE_UNKEYED"
#: The canonical generator key: ``hashlib.sha256(...).hexdigest()``, 64 lowercase hex.
#: Always used with ``fullmatch`` (no ``$``, which also matches before a final newline).
_GENERATOR_FP_RE = re.compile(r"[0-9a-f]{64}")


class _GeneratorCharged(Exception):
    """Raised inside freeze's ledger reads (the locked one included, so the transaction
    holding the lock rolls back and writes nothing); recorded and re-raised as SpecRefused
    after it. ``ids`` (the blocking rows' verdict ids) are SORTED here: the ledger SELECT
    has no ORDER BY and :func:`_canonical` sorts dict keys, never lists, so the refusal
    row's idempotency key and its message must not depend on the row order PG returns."""

    def __init__(self, code: str, ids: list[Any]) -> None:
        super().__init__(code)
        self.code, self.ids = code, sorted(ids, key=_id_order)


def _id_order(v: Any) -> tuple[int, int, str]:
    """A total order over verdict ids (ints, in number order; anything else after them,
    by text), keeping each id's own type in the row."""
    if isinstance(v, int) and not isinstance(v, bool):
        return (0, v, "")
    return (1, 0, str(v))


def _own_charge(r: Mapping[str, Any], *, kind: str, fp: str, window: str, season: str) -> bool:
    """Exception (a): THIS slot's own committed charge, the row :func:`_next_slot` resumes
    (``AlreadyCharged`` for a validate, the season's "already has a forward charge" for a
    forward look) and :func:`receipt_for` rebuilds: this kind's charge stage, this harness
    fingerprint, and this card's window (validate) or season (forward), exactly the
    predicates of :func:`window_state` / :func:`season_charges`. A re-run after a crash or a
    lost COMMIT acknowledgement spends nothing new (ADR-032 A12), so it is never a burial."""
    if str(r.get("subject_fingerprint")) != fp:
        return False
    d = _json_field(r.get("reason_detail"))
    if kind == "validate":
        return r.get("stage") == STAGE_CHARGE and d.get("window") == window
    return r.get("stage") == STAGE_FWD_CHARGE and d.get("season") == season


#: Exception (b)'s CLOSED set of :func:`fingerprint_definition` fields that legitimately
#: differ between a validated spec's validate charge and its forward look (review 2). Every
#: other field (the TRADE_FIELDS, ``signal`` without ``rule_digest``, ``rule_ast``,
#: ``season_id``) stays COMPARED: a forward look promotes only the spec that passed.
#:
#: - ``kind``: the definition's own charge-type tag (``fingerprint_definition``,
#:   ``out["kind"] = kind``), "validate" vs "forward" by construction; ADR-032 §5
#:   (``docs/adr/032-hunt-error-budget.md:114``) gives the validate-PASS spec a forward
#:   look, a charge of the other type (``:160``: ``validate_charge`` / ``forward_charge``).
#: - ``window_id``: ``:119`` "the forward fingerprint excludes the window id" (B11), so the
#:   forward definition always carries None where the validate one names its window.
#:
#: Not cleared, and why: n is re-sized at beta_j (``:117``, ``:72``) but n is no
#: definition field (it is the charge's ``reason_detail.n``), so nothing size-derived needs
#: clearing; ``season_id`` is kept compared because no ADR-032 line licenses a promotion
#: across seasons (``:119``: one forward look per fingerprint per (domain, season)).
#:
#: The boundary is the harness definition, by ruling (tau, review 2): identity is "every
#: field that can change a trade" (ADR-032 A17, ``:53``). Spec fields outside it
#: (``target_effect_c``, ``calibration``, ``detectable_effect``) are NOT pinned across a
#: promotion and may differ: they change no trade, freeze re-runs its own power and sizing
#: checks at beta_j on the forward look, and the target stays capped at min(5c, 0.5 x the
#: TRAIN estimate) (``:130``). Pinning them would need a new stored field (a ledger-shape
#: change) for no trade-level difference.
PROMOTION_CLEARED_FIELDS: tuple[str, ...] = ("kind", "window_id")

#: How the validate charge row (as :func:`_claim` writes it, ``reason_detail``) records each
#: definition field a promotion may clear. The ledger stores only the definition's sha
#: (``subject_fingerprint``), so a cleared field is restored to the VALIDATE side's value
#: from the row and the forward spec's definition re-hashed; a cleared field the row does
#: not record cannot be restored, and refuses (fail closed).
_VALIDATE_CHARGE_RECORDS: dict[str, Callable[[Mapping[str, Any]], Any]] = {
    "kind": lambda d: "validate",  # the row's stage is STAGE_CHARGE (checked first)
    "window_id": lambda d: d.get("window"),  # _claim: detail["window"]
    "season_id": lambda d: d.get("season"),  # _claim: detail["season"]
}


def _validated_this_spec(r: Mapping[str, Any], definition: Mapping[str, Any], domain: str) -> bool:
    """The forward spec's :func:`fingerprint_definition`, its :data:`PROMOTION_CLEARED_FIELDS`
    restored to the validate charge row's recorded values, hashes to that row's
    ``subject_fingerprint``: the SAME rule, spec and card fields as the spec that passed."""
    detail = _json_field(r.get("reason_detail"))
    restored = {k: v for k, v in definition.items() if k not in PROMOTION_CLEARED_FIELDS}
    for name in PROMOTION_CLEARED_FIELDS:
        record = _VALIDATE_CHARGE_RECORDS.get(name)
        if record is None:
            return False
        restored[name] = record(detail)
    fp = subject_fingerprint(subject_kind=HUNT_SUBJECT_KIND, domain=domain, definition=restored)
    return fp == str(r.get("subject_fingerprint"))


def _promoted(
    r: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], *,
    definition: Mapping[str, Any], domain: str,
) -> bool:  # fmt: skip
    """Exception (b), forward freezes only: a VALIDATE charge whose look PASSed, the PASS
    bound to it, of THIS spec (:func:`_validated_this_spec`; review 2: the generator key is
    the idea, so another rule or a canonical twin of the spec shares it). ADR-032 §5
    (``docs/adr/032-hunt-error-budget.md:114``: "A spec that passes validate ... gets one
    fixed forward look"; ``:117`` and ``:72``: it "is re-sized at beta_j and re-checked
    against §6 at registration") and §8 (``:167``: "A result row promotes only if
    ``reason_detail.charge_verdict_id`` names a committed charge row of the same
    fingerprint"). Only that PASS row promotes: a FAIL, a shortfall, an unread charge, a
    PASS naming another charge, or another spec of the idea does not."""
    if r.get("stage") != STAGE_CHARGE or r.get("verdict_id") is None:
        return False
    if not _validated_this_spec(r, definition, domain):
        return False
    return any(
        v.get("stage") == STAGE_VALIDATE
        and v.get("outcome") == "PASS"
        and str(v.get("subject_fingerprint")) == str(r.get("subject_fingerprint"))
        and _json_field(v.get("reason_detail")).get("charge_verdict_id") == r.get("verdict_id")
        for v in rows
    )


def _refuse_charged(
    rows: Sequence[Mapping[str, Any]], *, gen_fp: str, kind: str, fp: str, window: str,
    season: str, definition: Mapping[str, Any], domain: str,
) -> None:  # fmt: skip
    """Freeze's burial check (audit gap 11, review 1), on the SAME ledger snapshot
    :func:`_next_slot` reads (the locked re-read included: no TOCTOU). V2 refuses a charged
    idea only as of its packet build; this is the authoritative check, and it covers every
    caller of :func:`freeze` (``run_spec.py`` never passes V2).

    Every CHARGE row (:data:`CHARGE_STAGES`, the stages ``hunt_charges.sql`` reads; never a
    refusal, an UNDECIDABLE row or a look, whatever key they carry) other than exception
    (a)'s row is read. One carrying ``gen_fp`` refuses
    (:data:`GENERATOR_FINGERPRINT_CHARGED`) unless exception (b) promotes it. One with no
    valid key refuses (:data:`LEDGER_CHARGE_UNKEYED`): fail CLOSED, as V2's build does,
    because an unkeyed charge may be this very idea. Scoped as ``hunt_charges.sql`` is (the
    domain's ``hunt_spec`` rows, :func:`_read_ledger`). It cannot refuse every freeze on
    gmk: tau read 0 ``hunt_spec`` rows of 315 in ``research_verdicts`` there
    (2026-10-23T23:27Z), and every charge since is written by :func:`_claim` with the key."""
    unkeyed: list[Any] = []
    charged: list[Any] = []
    for r in rows:
        if r.get("stage") not in CHARGE_STAGES:
            continue
        if _own_charge(r, kind=kind, fp=fp, window=window, season=season):
            continue
        key = _json_field(r.get("reason_detail")).get(GENERATOR_FINGERPRINT)
        if not (isinstance(key, str) and _GENERATOR_FP_RE.fullmatch(key)):
            unkeyed.append(r.get("verdict_id"))
        elif key == gen_fp and not (
            kind == "forward" and _promoted(r, rows, definition=definition, domain=domain)
        ):
            charged.append(r.get("verdict_id"))
    if unkeyed:
        raise _GeneratorCharged(LEDGER_CHARGE_UNKEYED, unkeyed)
    if charged:
        raise _GeneratorCharged(GENERATOR_FINGERPRINT_CHARGED, charged)


def _record_charged_refusal(
    db: Any, exc: _GeneratorCharged, *, name: str, domain: str, definition: Mapping[str, Any],
    fp: str, kind: str, window: str, season: str, written_by: str,
) -> SpecRefused:  # fmt: skip
    """Record a :func:`_refuse_charged` refusal the way freeze records its other refusals
    that spend no alpha (:func:`_record_unburied`): ONE row, ABANDONED, at
    :data:`STAGE_FREEZE_REFUSED` (not a charge stage, so ``hunt_charges.sql``, K and the
    slot counts never read it; not in ``verdicts.HUNT_VISIBLE_STAGES``), in its own
    transaction AFTER the locked one rolled back (no charge row is ever written). It names
    the blocking charge rows and carries no ``generator_fingerprint`` key, so nothing reads
    it as a burial. Idempotent per (code, fingerprint, rows): a repeat writes nothing."""
    if kind == "validate":
        what = f"a {kind} in window {window}"
    else:
        what = f"a {kind} look in season {season}"
    if exc.code == LEDGER_CHARGE_UNKEYED:
        why = (
            f"{LEDGER_CHARGE_UNKEYED}: charge row(s) {exc.ids} carry no valid reason_detail."
            f"{GENERATOR_FINGERPRINT} (written before the field): freeze cannot say which idea"
            f" spent alpha, so {what} is not charged"
        )
    else:
        why = (
            f"{GENERATOR_FINGERPRINT_CHARGED}: this spec's idea was already charged (row(s)"
            f" {exc.ids}); alpha is never spent twice on it, so {what} is not charged"
        )
    body = {"why": why, "kind": kind, "charge_verdict_ids": exc.ids,
            "card": {"window_id": window, "season_id": season}}  # fmt: skip
    key = hashlib.sha256(_canonical({"ids": exc.ids, "card": body["card"]}).encode()).hexdigest()
    with db.transaction() as conn, conn.cursor() as cur:
        _insert(
            cur, subject_id=name, domain=domain, definition=definition, outcome="ABANDONED",
            stage=STAGE_FREEZE_REFUSED, reason_code=exc.code, written_by=written_by,
            write_trigger="freeze", idempotency_key=f"hunt-buried:{exc.code}:{fp}:{key[:16]}",
            reason_detail=body,
        )  # fmt: skip
    return SpecRefused(why)


def freeze(
    spec: Mapping[str, Any],
    card: Mapping[str, Any],
    rule: Rule,
    *,
    train: Book,
    train_outcomes: Mapping[str, str],
    db: Any,
    cache: CalibrationCache | None,
    kind: str = "validate",
    today: date | None = None,
    rule_ref: str | None = None,
    written_by: str = "hunt_harness",
    bundle_sha256: str | None = None,
    cycle_run_dir: Path | None = None,
) -> FreezeReceipt:
    """Freeze ``spec`` and CHARGE its slot (ADR-032 §2, §6, A8, A9, B1, B2, B7, B8). In order:

    1. the freeze refusals (a §6 one burying nothing); a validate's window must be an
       operator record whose range is the card's holdout, and a card of EITHER kind naming
       a recorded window must carry that record's range (checked before the exposure
       check, so no card's own range retires a real window); the TRAIN slice may not touch
       the holdout (a TRAIN decision inside the range retires the window, HOLDOUT_EXPOSED);
    2. controls (a) and (b) on TRAIN, then the spec's own rule on TRAIN and §6's TRAIN
       checks (:func:`train_problems`);
    3. the CANDIDATE slot from the ledger, read fail-closed: ``i`` in the (domain, window)
       for ``kind='validate'``, ``j`` in the (domain, season) for ``kind='forward'`` (at
       most 10, then FORWARD_FAMILY_RETIRED); the card's season must be the domain's OPEN
       season; a window's holdout may not overlap any forward span already charged, and a
       forward span (today through the season clock) may not overlap any holdout;
    4. n at the candidate's alpha: the smallest declared n that fits the unseen units and
       passes the size certificate and the target-power check there (an n that does not
       fit is skipped; none left is §6, burying nothing);
    5. under the domain's advisory lock, re-read; a moved slot or a taken idempotency key
       (another freeze won the race) goes back to 3, so the checks rerun at the new alpha.
       Else the slot is claimed through the STRICT writer. A forward charge records its
       registration instant, the hunt clock (:func:`_utcnow`, never a caller's) read under
       the lock, and refuses unless that instant's ET day IS ``today`` (the span start the
       firewall checked): its look reads only after it, and never before ``span.start``.

    Before 3, on each ledger read (the locked re-read of 5 included), the burial
    (:func:`_refuse_charged`, audit gap 11): a spec whose generator fingerprint already
    holds a charge row, other than this slot's own (a resume) or a validate PASS promoted
    to its forward look (ADR-032 §5), is refused GENERATOR_FINGERPRINT_CHARGED; an unkeyed
    charge row refuses LEDGER_CHARGE_UNKEYED. Either is recorded unburied, no charge.

    ``bundle_sha256`` (a forward charge only; tau 2026-10-23, the daily look): the sha256 of
    the registration bundle the operator commits (``hunt_forward``), recorded on the charge
    as ``registration_bundle_sha256`` so the timer runs only that bundle's bytes.

    ``cycle_run_dir`` (crypto; ADR-032 Amendment 2026-10-29 (c), fold 2 M2): the hunt cycle
    run dir the spec came from (``run_spec --from-cycle``). A crypto VALIDATE must name one,
    verified FIRST (fold 5: before :func:`freeze_problems`, so a hand-written crypto spec
    writes no row of any kind, not even an UNDECIDABLE_AT_FREEZE one) and recorded as
    ``reason_detail.provenance`` (``hunt_crypto_provenance``); else it refuses
    ``CRYPTO_SPEC_NOT_FROM_CYCLE``.

    Every refusal raises SpecRefused before any charge."""
    if kind not in ("validate", "forward"):
        raise ValueError(kind)
    if bundle_sha256 is not None and (kind != "forward" or not (
        isinstance(bundle_sha256, str) and _SHA256.match(bundle_sha256)
    )):  # fmt: skip
        raise SpecRefused(f"bundle_sha256 {bundle_sha256!r}: a forward charge's sha256 only")
    today = today or hunt_today()
    # FIRST (fold 5, tau): a crypto spec's cycle (crypto only; it reads no ledger and writes
    # nothing), so a hand-written crypto spec refuses before any step that writes a row
    # (freeze_problems' UNDECIDABLE_AT_FREEZE graveyard row, the exposure retirement, ...).
    provenance = _provenance_detail(spec, kind, cycle_run_dir)
    problems = freeze_problems(spec, card, rule, rule_ref, today=today, kind=kind)
    if problems:
        if _undecidable(problems):
            _record_undecidable(db, spec, card, rule, kind, written_by, checks=[], slot=None,
                                why=_undecidable(problems))  # fmt: skip
        raise SpecRefused("; ".join(problems))
    domain = str(spec["domain"])
    # A forward card may name no window (freeze_problems): then there is no card holdout to
    # check TRAIN or the span against, and only the ledger's holdouts bound the span.
    window = str(card.get("window_id") or "")
    hold: dict[str, str] | None = None
    if card.get("holdout"):
        lo, hi = iso_range(card["holdout"], "the card's holdout")
        hold = {"start": lo, "end": hi}
    season = str(card.get("season_id") or "")
    if not season:
        raise SpecRefused("the card names no season_id (an operator-recorded season)")
    clusters = _cluster_detail(domain, card)  # before the ledger read: nothing charged
    clusters.update(_source_detail(domain, card, kind))  # and the sources the look reads from
    clusters.update(provenance)
    with db.transaction() as conn, conn.cursor() as cur:
        recorded = _read_ledger(cur, domain)
    if hold is None:
        assert kind == "forward" and not window  # freeze_problems: a validate names both
        lo = hi = ""
    elif kind == "validate":
        _validate_window(recorded, window=window, season=season, lo=lo, hi=hi)
    else:
        _card_matches_record(recorded, window=window, lo=lo, hi=hi)
    exposed = [
        d.decision_id for d in train.decisions
        if hold is not None and lo <= hunt_day(d.decision_ts) <= hi
    ]  # fmt: skip
    if exposed:
        record_holdout_exposure(
            db, domain=domain, window=window, written_by=written_by,
            why=f"TRAIN decisions inside the holdout: {exposed[:3]}",
        )  # fmt: skip
        raise SpecRefused(
            f"{HOLDOUT_EXPOSED}: the TRAIN slice reads the holdout; window {window} retired"
        )
    seen = (spec.get("provenance") or {}).get("inspired_by_data_seen") or []
    if kind == "validate" and _overlaps(seen, lo, hi):
        raise SpecRefused("inspired_by_data_seen overlaps the holdout: FORWARD only")
    test = str(spec["bar"]["test"])
    controls = controls_ab(
        train, train_outcomes, quote_max_age_s=quote_max_age(spec), test=test, b=live_b(0.05),
        buffer=spec_buffer(spec), size_unverified=size_unverified(spec),
        fill_at_trigger=fills_at_trigger(spec), domain=spec_scoring(spec)["domain"],
        pick_one=spec_scoring(spec)["pick_one"],
    )  # fmt: skip
    bad = [c.name for c in controls if not c.ok]
    if bad:
        raise SpecRefused("calibration failed: " + ", ".join(bad))
    trained = train_problems(spec, rule, train, train_outcomes)
    if trained:
        if _undecidable(trained):
            _record_undecidable(db, spec, card, rule, kind, written_by, checks=[], slot=None,
                                why=_undecidable(trained))  # fmt: skip
        raise SpecRefused("; ".join(trained))
    sizes = train_cluster_sizes(spec, rule, train, train_outcomes)
    # The sd-ratio guard, BEFORE any (c)/(d) check: preflight runs the same function.
    guard = sd_guard(spec, rule, train, train_outcomes, sizes)
    unmodelled = sd_ratio_problem(guard)
    if unmodelled:
        assert guard is not None
        _record_unburied(db, spec, card, rule, kind, written_by, code=SD_RATIO_UNMODELLED,
                         why=unmodelled, detail={"sd_ratio": guard.detail()})  # fmt: skip
        raise SpecRefused(unmodelled)
    fp = spec_fingerprint(spec, card, rule, kind)
    # the IDEA's key (audit gap 11): window-agnostic, what V2 buries a charged spec by
    gen_fp = generator_fingerprint(spec)
    digest = spec_digest(spec, card, rule)
    definition = fingerprint_definition(spec, card, rule, kind)
    name = str(spec.get("name") or digest[:12])

    def family_retired() -> SpecRefused:
        with db.transaction() as conn, conn.cursor() as cur:
            _insert(
                cur, subject_id=name, domain=domain, definition=definition,
                outcome="ABANDONED", stage=STAGE_FWD_CHARGE + "_refused",
                reason_code=FORWARD_FAMILY_RETIRED, written_by=written_by,
                idempotency_key=f"hunt-fwd-retired:{domain}:{season}:{fp}",
                reason_detail={"season": season},
            )  # fmt: skip
        return SpecRefused(
            f"{FORWARD_FAMILY_RETIRED}: season {season} has its "
            f"{MAX_FORWARD_PER_SEASON} forward charges"
        )

    def buried(exc: _GeneratorCharged) -> SpecRefused:
        return _record_charged_refusal(
            db, exc, name=name, domain=domain, definition=definition, fp=fp, kind=kind,
            window=window, season=season, written_by=written_by,
        )  # fmt: skip

    for _ in range(MAX_CLAIM_ATTEMPTS):
        with db.transaction() as conn, conn.cursor() as cur:
            rows = _read_ledger(cur, domain)
        try:
            # a buried idea is refused before any calibration is spent on it
            _refuse_charged(rows, gen_fp=gen_fp, kind=kind, fp=fp, window=window, season=season,
                            definition=definition, domain=domain)  # fmt: skip
            slot, clock, record = _next_slot(rows, kind=kind, window=window, season=season, fp=fp,
                                             hold=hold, today=today)  # fmt: skip
        except _ForwardFamilyRetired:
            raise family_retired() from None
        except _GeneratorCharged as exc:
            raise buried(exc) from None
        a = _schedule(slot)
        n, checks, tried, short = _size_n(
            spec, alpha=a, cache=cache, cluster_sizes=sizes,
            fits=lambda m: _availability_problem(spec, kind=kind, n=m, record=record, clock=clock),
            inflation=floor_inflation(domain, card),
        )  # fmt: skip
        if n is None:
            if not tried and short:  # no declared n fits the unseen units: none calibrated
                _record_undecidable(db, spec, card, rule, kind, written_by, checks=tried,
                                    slot=slot, why=short[:1])  # fmt: skip
                raise SpecRefused(short[0])
            failed = [f"{c.kind}@{c.alpha:.4g}" for c in checks if not c.ok]
            why = f"{UNDECIDABLE_AT_FREEZE}: calibration failed: " + ", ".join(failed)
            _record_undecidable(db, spec, card, rule, kind, written_by, checks=tried, slot=slot,
                                why=[why, *short])  # fmt: skip
            raise SpecRefused(why)
        admitted = [c.__dict__ for c in checks]  # the pre-read simulation facts (A7)
        extra = {**_unverified_detail(spec), **_sizes_detail(sizes)}  # and the design (#2670)
        extra.update(clusters)  # and the partition the look stamps cluster_key under
        if bundle_sha256 is not None:  # and the registration bundle the timer runs
            extra["registration_bundle_sha256"] = bundle_sha256
        if guard is not None:  # and the sd ratio it was admitted on
            extra["sd_ratio"] = guard.detail()
        try:
            with db.transaction() as conn, conn.cursor() as cur:
                cur.execute(_LOCK, (domain_lock(domain),))
                locked = _read_ledger(cur, domain)
                # the authoritative burial check: the locked snapshot _next_slot reads
                _refuse_charged(locked, gen_fp=gen_fp, kind=kind, fp=fp, window=window,
                                season=season, definition=definition, domain=domain)  # fmt: skip
                again, _, _ = _next_slot(locked, kind=kind, window=window, season=season, fp=fp,
                                         hold=hold, today=today)  # fmt: skip
                if again != slot:
                    continue  # another freeze took the slot between the read and the lock
                vid = _claim(cur, kind=kind, domain=domain, window=window, season=season,
                             slot=slot, alpha=a, n=n, test=test, lo=lo, hi=hi, clock=clock,
                             today=today, admitted=admitted, name=name, definition=definition,
                             written_by=written_by, extra=extra,
                             generator_fp=gen_fp)  # fmt: skip
                if vid is None:
                    continue  # the slot was taken (the UNIQUE key): back to 3 at the next alpha
        except _ForwardFamilyRetired:
            raise family_retired() from None
        except _GeneratorCharged as exc:  # the locked transaction rolled back: no charge
            raise buried(exc) from None
        return FreezeReceipt(kind, digest, fp, slot, a, n, controls, checks, vid)
    raise SpecRefused("could not claim a slot (contended)")


def _card_matches_record(rows: list[dict[str, Any]], *, window: str, lo: str, hi: str) -> None:
    """A card naming a RECORDED window (either kind) carries that record's range: a card
    never speaks for a real window with a range no record holds (so its own range can
    never retire it, HOLDOUT_EXPOSED). An unrecorded id is the card's own."""
    record = windows_of(rows).get(window)
    if record is not None and (record.start, record.end) != (lo, hi):
        raise SpecRefused(
            f"the card's holdout [{lo}, {hi}] is not window {window}'s record"
            f" [{record.start}, {record.end}]"
        )


def _claim(
    cur: Any, *, kind: str, domain: str, window: str, season: str, slot: int, alpha: float,
    n: int, test: str, lo: str, hi: str, clock: str | None, today: date,
    admitted: list[dict[str, Any]], name: str, definition: dict[str, Any], written_by: str,
    extra: Mapping[str, Any] | None = None, generator_fp: str,
) -> int | None:  # fmt: skip
    """Write the charge row under the lock (the strict writer; None: the key was taken).
    A forward charge's registration instant is the hunt clock, read HERE, and its ET day
    must be ``today``: the span start the firewall checked is the day the look reads from
    (a caller can neither backdate the cutoff nor register on another day)."""
    a = alpha
    if kind == "validate":
        slot_key = f"hunt-charge:{domain}:{window}:{slot}"
        detail: dict[str, Any] = {"alpha": a, "n": n, "window": window, "i": slot,
                                  "season": season, "calibration": admitted}  # fmt: skip
        bar: dict[str, Any] = {"alpha": a, "slot": slot, "test": test,
                               "window": {"start": lo, "end": hi}}  # fmt: skip
    else:
        at = _utcnow()
        if at.tzinfo is None or at.utcoffset() is None:
            raise SpecRefused(f"the hunt clock gave {at!r}, an instant with no zone")
        if hunt_day(at) != today.isoformat():
            raise SpecRefused(
                f"the hunt clock's ET day {hunt_day(at)} is not today {today.isoformat()}:"
                " a forward charge registers on the day its span starts"
            )
        stamp = at.astimezone(UTC).isoformat()
        slot_key = f"hunt-fwd:{domain}:{season}:{slot}"
        detail = {"alpha": a, "n": n, "season": season, "j": slot,
                  "registered": today.isoformat(), "registered_at": stamp,
                  "clock_end": clock, "calibration": admitted}  # fmt: skip
        span = {"start": today.isoformat(), "end": clock, "start_ts": stamp}
        bar = {"season": season, "alpha": a, "slot": slot, "test": test, "span": span}
    detail.update(extra or {})  # the spec's declared fill mode (size_unverified), if any
    # The idea this charge spends alpha on (audit gap 11, ruling a): the packet's graveyard
    # buries this key at V2 whatever the look does. Written last: nothing overrides it.
    detail[GENERATOR_FINGERPRINT] = generator_fp
    detail[PYTHON_MINOR] = python_minor()
    return _insert(
        cur, subject_id=name, domain=domain, definition=definition, outcome=CHARGE_OUTCOME,
        stage=STAGE_CHARGE if kind == "validate" else STAGE_FWD_CHARGE,
        reason_code=CHARGE_REASON, idempotency_key=slot_key, written_by=written_by,
        write_trigger="freeze", reason_detail=detail, bar=bar,
    )  # fmt: skip


def _spans(rows: Iterable[Mapping[str, Any]], stage: str, field: str) -> list[tuple[str, str]]:
    """Every ``stage`` row's ``bar.{field}`` range. A row whose range is missing or has a
    missing bound refuses, never skipped (as :func:`windows_of` refuses a malformed record):
    a skipped span is a firewall that reads nothing. The one exception is a forward
    charge's span recording ``end`` null (a forward-only season's): it never ends, so it is
    read as ending at :data:`OPEN_END`, overlapping every later range."""
    out: list[tuple[str, str]] = []
    for r in rows:
        if r.get("stage") != stage:
            continue
        raw = _json_field(r.get("bar")).get(field)
        what = f"a {stage} row's bar.{field}"
        if stage == STAGE_FWD_CHARGE and isinstance(raw, Mapping) and _open_span(raw):
            out.append((iso_day(raw["start"], f"{what} start"), OPEN_END))
        else:
            out.append(iso_range(raw, what))
    return out


def _open_span(raw: Any) -> bool:
    """A range that RECORDS its end as null (the key present): a forward-only season's."""
    return isinstance(raw, Mapping) and "end" in raw and raw["end"] is None


#: Freeze's refusal of a NEW validate charge in a window that has its first PASS (ADR-032
#: §3). A charge committed before that PASS keeps its one look (its spec was frozen before
#: the PASS bit existed; its alpha is in the union bound): ``hunt_crypto.load_holdout``
#: orders the two by the ledger's ``verdict_id`` (ADR-032 Amendment 2026-10-29).
WINDOW_CLOSED_BY_PASS = "WINDOW_CLOSED_BY_PASS"


def _next_slot(
    rows: list[dict[str, Any]], *, kind: str, window: str, season: str, fp: str,
    hold: Mapping[str, Any] | None, today: date,
) -> tuple[int, str | None, Window | None]:  # fmt: skip
    """The candidate slot, the open season's clock (None: forward-only) and (for a
    validate) the window's operator record, or SpecRefused. ``hold``: the card's holdout
    (None only for a forward card naming no window)."""
    current = open_season_of(rows, today)
    if current is None or current.season != season:
        raise SpecRefused(
            f"season {season!r} is not the domain's open season"
            f" ({current.season if current else 'none open'}): nothing is charged"
        )
    if kind == "validate":
        if hold is None:
            raise SpecRefused("a validate needs the card's holdout")
        lo, hi = str(hold["start"]), str(hold["end"])
        if current.clock_end is None:
            raise SpecRefused(
                f"season {season!r} is forward-only (no clock): nothing is validated in it"
            )
        record = _validate_window(rows, window=window, season=season, lo=lo, hi=hi)
        state = window_state(rows, window)
        # Before retirement: a charge already committed (its window's 10th, say) is resumed
        # by receipt_for, never stranded behind the retirement its own charge caused.
        if fp in state.charged_fingerprints:
            raise AlreadyCharged(
                "this fingerprint was already charged: one validate per fingerprint"
            )
        if state.passed:  # ADR-032 §3: no NEW charge after the window's first PASS
            raise SpecRefused(
                f"{WINDOW_CLOSED_BY_PASS}: window {window} is retired by its first PASS"
                f" ({state.charges} charges, exposed={state.exposed}): no new validate charge"
            )
        if state.retired:
            raise SpecRefused(
                f"window {window} is retired ({state.charges} charges, passed={state.passed},"
                f" exposed={state.exposed})"
            )
        problem = _window_problem(rows, window, record.start, record.end)
        if problem:
            raise SpecRefused(problem)
        for s0, e0 in _spans(rows, STAGE_FWD_CHARGE, "span"):
            if s0 <= record.end and e0 >= record.start:
                raise SpecRefused(
                    f"window {window}'s holdout [{lo}, {hi}] overlaps a charged forward span"
                    f" [{s0}, {e0}]: a holdout must be unread"
                )
        return state.charges + 1, current.clock_end, record
    n, fps = season_charges(rows, season)
    if fp in fps:
        raise SpecRefused("this fingerprint already has a forward charge this season")
    span = (today.isoformat(), current.clock_end or OPEN_END)
    card_hold = [] if hold is None else [(str(hold["start"]), str(hold["end"]))]
    holdouts = [*card_hold, *_spans(rows, STAGE_CHARGE, "window"),
                *[(w.start, w.end) for w in windows_of(rows).values()]]  # fmt: skip
    for s0, e0 in holdouts:
        if s0 <= span[1] and e0 >= span[0]:
            raise SpecRefused(
                f"the forward span [{span[0]}, {current.clock_end or 'open'}] overlaps a"
                f" declared holdout [{s0}, {e0}]"
            )
    if n >= MAX_FORWARD_PER_SEASON:
        raise _ForwardFamilyRetired
    return n + 1, current.clock_end, None


def _overlaps(seen: Iterable[Any], start: str, end: str) -> bool:
    for item in seen:
        if isinstance(item, Mapping) and item.get("start") and item.get("end"):
            s0, e0 = iso_range(item, "inspired_by_data_seen entry")
            if s0 <= end and e0 >= start:
                return True
    return False


# ── VALIDATE and FORWARD: read once, after the committed charge ────────────────


@dataclass(frozen=True)
class Verdict:
    """A PASS carries its bound and n; every other outcome is the pass bit ONLY."""

    passed: bool
    lb: float | None = None
    n_clusters: int | None = None

    def public(self) -> dict[str, Any]:
        if not self.passed:
            return {"pass": False}
        return {"pass": True, "lb": self.lb, "n_clusters": self.n_clusters}


def _committed_charge(
    rows: Iterable[Mapping[str, Any]], fp: str, stage: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The fingerprint's ONE committed charge row: its ``reason_detail`` (with the row's id,
    which a result binds to, §8) and its ``bar``."""
    mine = [r for r in rows if r.get("stage") == stage and str(r.get("subject_fingerprint")) == fp]
    if len(mine) != 1:
        raise SpecRefused(f"no committed {stage} row for this fingerprint ({len(mine)} found)")
    detail = _json_field(mine[0].get("reason_detail"))
    # A result binds to its charge (ADR-032 §8): the row's id travels on the verdict.
    detail["charge_verdict_id"] = mine[0].get("verdict_id")
    return detail, _json_field(mine[0].get("bar"))


def _registration(charge: Mapping[str, Any]) -> datetime:
    """A forward charge's own registration instant (its ``registered_at``): fail-closed."""
    raw = charge.get("registered_at")
    try:
        at = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        raise SpecRefused(f"the forward charge records no registration instant ({raw!r})") from None
    if at.tzinfo is None:
        raise SpecRefused(f"the forward charge's registration instant {raw!r} has no zone")
    return at


def _lazy(book: Book | Callable[[], Book]) -> Callable[[], Book]:
    return (lambda: book) if isinstance(book, Book) else book


def forward_pnl(
    fills: Sequence[Fill], outcomes: Mapping[str, str], clusters: Sequence[str]
) -> dict[str, Any]:
    """The forward look's OWN accounting over the clusters it counted (ADR-032 Amendment
    2026-10-24): the settled fills of ``clusters``, each held to settlement as
    :func:`trade_pnl_cents` scores it, split into ``gross_cents`` (``size * (100 * won -
    ask)``), ``fee_cents`` (the fills' own ``fee_cents``: the one ``kalshi_fee_cents(ask,
    size)`` :func:`run_rule` charged on each order aggregate, never recomputed) and
    ``slippage_cents`` (``size * buffer``), so ``gross - fee - slippage == net`` exactly;
    ``net_cents`` is the sum of :func:`cluster_pnl` over ``clusters`` (the look's
    numbers). Integer cents only; ``mean_net_per_contract`` is ``net / contracts`` as an
    exact :class:`~fractions.Fraction` string (``"-123/50"``), None with no contract."""
    from fractions import Fraction  # local: hunt.py's import block is line-cited by tests

    counted = set(clusters)
    settled = [f for f in fills if f.cluster in counted and outcomes.get(f.ticker) in SIDES]
    gross = sum(f.size * (100 * (f.side == outcomes[f.ticker]) - f.ask) for f in settled)
    fee = sum(f.fee_cents for f in settled)
    slippage = sum(f.size * f.buffer for f in settled)
    per = cluster_pnl(settled, outcomes, {})
    net = sum(per.get(c, 0) for c in counted)
    contracts = sum(f.size for f in settled)
    # n_trades counts the SETTLED fills of the counted clusters, the ones the P&L sums, so
    # it is not Judgement.n_trades (len(fills): every fill the look made, settled or not).
    return {
        "gross_cents": gross, "fee_cents": fee, "slippage_cents": slippage, "net_cents": net,
        "n_trades": len(settled), "n_clusters": len(counted), "n_contracts": contracts,
        "mean_net_per_contract": str(Fraction(net, contracts)) if contracts else None,
    }  # fmt: skip


@dataclass
class Look:
    """One running look on a ledger session (:func:`_judge_once`, under the domain lock, in
    its own transaction): its ``stage``, and once its locked re-read is done, the ``rows``
    it read, the ``charge_verdict_id`` of the committed charge it reads for, and the
    ``cursor`` of its own transaction (a loader re-reads the ledger on it, in that
    transaction, rather than trusting ``rows``). Only :func:`_look_scope` makes one, and
    only :func:`_judge_once` opens that scope: a loader (``hunt_crypto.load_holdout``) asks
    :func:`current_look` whether it runs inside the look of ITS charge before it reads
    anything. Code outside this module never names :data:`_LOOKS`, :func:`_look_scope` or
    this class, nor writes a look's field (a static scan, the holdout firewall's tests)."""

    stage: str
    rows: list[dict[str, Any]] | None = None
    charge_verdict_id: Any = None
    cursor: Any = None


import contextvars  # noqa: E402 — here: hunt.py's import block is line-cited by tests
import threading  # noqa: E402

#: The running look (:func:`current_look`): this context's, and only on the thread that
#: opened it and only for its own ledger session (``(id(db), thread id, look)``). A
#: second thread holding the same ``db`` is not inside the look, nor is a copy of the
#: context run on another thread.
_LOOKS: contextvars.ContextVar[tuple[int, int, Look] | None] = contextvars.ContextVar(
    "hunt_look", default=None
)


@contextlib.contextmanager
def _look_scope(db: Any, stage: str) -> Iterator[Look]:
    """The scope of one ``stage`` look on ``db``: :func:`current_look` serves it (once the
    look has filled in its locked read), on this thread, until the look's transaction ends,
    however it ends."""
    look = Look(stage)
    token = _LOOKS.set((id(db), threading.get_ident(), look))
    try:
        yield look
    finally:
        _LOOKS.reset(token)


def current_look(db: Any) -> Look | None:
    """The look running on ``db`` in this context AND on this thread whose locked re-read
    is done; None outside one."""
    entry = _LOOKS.get()
    if entry is None:
        return None
    db_id, thread_id, look = entry
    if db_id != id(db) or thread_id != threading.get_ident():
        return None
    return look if look.rows is not None else None


def locked_ledger_rows(db: Any) -> list[dict[str, Any]] | None:
    """Inside a look on ``db`` (:func:`_judge_once`), the ledger rows that look read under
    the domain lock, in its own transaction; None outside one. A loader called inside the
    look (``hunt_crypto.load_holdout``) re-reads its charge from these rows: a second
    transaction on the same ledger would nest (``GmkLedger`` refuses that)."""
    look = current_look(db)
    return None if look is None else look.rows


#: The validate row's record of what the holdout loader read (``read_source``): counts and
#: shas only (crypto: ``hunt_crypto.load_holdout``'s ``{manifest_sha256, n_files,
#: window_id, charge_verdict_id}``; None when the read did not complete). Not in
#: ``verdicts.GENERATOR_REASON_DETAIL_FIELDS``: no generator-facing reader sees it.
HOLDOUT_READ = "holdout_read"

#: The domains whose holdout has ONE declared reader (crypto: ``hunt_crypto.load_holdout``,
#: run inside the look by ``run_spec --holdout-source``). A validate for one of them takes
#: its holdout only as that reader's ``hunt_crypto.holdout_reader`` (:func:`validate`), else
#: it refuses ``hunt_crypto.HOLDOUT_LOAD_REQUIRED`` before the look: a caller's own book and
#: outcomes would skip the reader's retired / exposed / after-PASS / manifest checks (tau
#: 2026-10-29). ``run_spec`` refuses the ``--holdout-*`` files for one of them
#: (HOLDOUT_SOURCE_REQUIRED) before freeze.
HOLDOUT_SOURCE_DOMAINS = frozenset({"crypto"})
HOLDOUT_SOURCE_REQUIRED = "HOLDOUT_SOURCE_REQUIRED"
#: Any other domain's validate without ``read_holdout_outcomes``: refused before the look.
HOLDOUT_OUTCOMES_REQUIRED = "HOLDOUT_OUTCOMES_REQUIRED"


def _judge_once(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, receipt: FreezeReceipt, *,
    load_book: Callable[[], Book], read_outcomes: Callable[[], Mapping[str, str]], db: Any,
    stage: str, charge_stage: str, key: str, written_by: str,
    read_source: Callable[[], Mapping[str, Any]] | None = None,
) -> Verdict:  # fmt: skip
    """The one read, in ONE transaction under the domain lock (ADR-032 A8): re-read the
    ledger, re-check the committed charge (fail-closed), refuse a second look, take the
    range from the CHARGE (a validate's ``bar.window``, which the card must match; a forward
    look's registration instant), then build the book, read the outcomes, judge at the
    COMMITTED alpha on exactly the declared n clusters, and write the verdict. A forward
    look also counts no decision before its charge's ``bar.span.start`` day (the span the
    firewall checked); a charge without one refuses with no row. Fewer than n clusters, a
    FAIL or any error after the read is the same one non-PASS bit; the alpha
    stays spent. A verdict insert that finds the key taken (a concurrent look won) returns
    nothing.

    A FORWARD verdict (PASS or not) also stores the look's P&L (:func:`forward_pnl`, the
    v4 extract's sha256 from ``read_source``, ``pnl_computed: true``) when the look
    completed; a crash stores ``pnl_computed: false`` and no P&L field (ADR-032
    Amendment 2026-10-24: stored, hidden from every generator-facing reader until the
    season clock passes). The outcome and reason code stay the one value."""
    from sibyl.research.verdicts import PNL_COMPUTED

    domain = str(spec["domain"])
    fp = spec_fingerprint(spec, card, rule, receipt.kind)
    if fp != receipt.fingerprint:
        raise SpecRefused("the spec, card or rule changed since freeze")
    definition = fingerprint_definition(spec, card, rule, receipt.kind)
    gen_fp = generator_fingerprint(spec)  # for audit: the idea the verdict is about
    name = str(spec.get("name") or fp[:12])
    with db.transaction() as conn, conn.cursor() as cur, _look_scope(db, stage) as look:
        cur.execute(_LOCK, (domain_lock(domain),))
        rows = _read_ledger(cur, domain)
        charge, charge_bar = _committed_charge(rows, fp, charge_stage)
        if any(r.get("stage") == stage and str(r.get("subject_fingerprint")) == fp for r in rows):
            raise SpecRefused(f"this fingerprint already has a {stage} verdict: one look")
        # what a loader inside this look re-reads (current_look), and for which charge
        look.rows, look.charge_verdict_id = rows, charge.get("charge_verdict_id")
        look.cursor = cur  # the look's own ledger handle: a loader re-reads on it
        a = float(charge["alpha"])
        n = int(charge["n"])
        inflation = charge_inflation(domain, charge)  # what the charge cut, before any read
        # The units that count (ADR-032 B9), from the CHARGE: a validate reads only decisions
        # inside its charged window; a forward look only those after its registration.
        if receipt.kind == "validate":
            lo, hi = iso_range(charge_bar.get("window"), "the charge's bar.window")
            if iso_range(card.get("holdout"), "the card's holdout") != (lo, hi):
                raise SpecRefused(
                    f"the card's holdout is not the charged window [{lo}, {hi}]: the look"
                    " reads the charged window only"
                )

            def in_window(d: Decision) -> bool:
                return lo <= hunt_day(d.decision_ts) <= hi

            counts: Callable[[Decision], bool] = in_window
        else:
            counts = _forward_counts(charge, charge_bar)

        pnl: dict[str, Any] | None = None  # set only once the look completes
        hread: dict[str, Any] = {}  # a validate's holdout_read, when the loader names one
        if stage == STAGE_VALIDATE and read_source is not None:
            hread = {HOLDOUT_READ: None}  # a read that did not complete
        try:
            full = load_book()
            book = Book([d for d in full.decisions if counts(d)], full.snapshots)
            outcomes = read_outcomes()
            if hread:
                assert read_source is not None
                hread = {HOLDOUT_READ: dict(read_source())}
            bar = spec["bar"]
            census: dict[str, int] = {}
            fills = rule_fills(rule, book, census=census, **spec_scoring(spec))
            per = cluster_pnl(fills, outcomes, census)
            # Exactly the declared n (fixed at freeze): the first n clusters in decision order.
            order = list(dict.fromkeys(d.cluster for d in book.decisions))
            clusters = [c for c in order if c in per][:n]
            if stage == STAGE_FORWARD:
                source = dict(read_source()) if read_source is not None else {}
                acct = {**forward_pnl(fills, outcomes, clusters),
                        "extract_sha256": source.get("extract_sha256")}  # fmt: skip
            if len(clusters) < n:
                verdict = Verdict(False)
            else:
                gains = np.asarray([per[c] for c in clusters], dtype=np.float64)
                cost, m = cluster_costs(fills, outcomes), cluster_contracts(fills, outcomes)
                costs = np.asarray([cost[c] for c in clusters], dtype=np.float64)
                contracts = np.asarray([m[c] for c in clusters], dtype=np.float64)
                lb = inflated_live_bound(str(bar["test"]), gains, costs, contracts, a, inflation)
                ok = lb is not None and lb > float(bar["lb_gt_c"])
                verdict = Verdict(ok, lb if ok else None, n if ok else None)
            if stage == STAGE_FORWARD:
                pnl = {**acct, PNL_COMPUTED: True}
        except Exception:  # noqa: BLE001 — a crash after the charge is the same non-PASS bit
            verdict, pnl = Verdict(False), None
        fwd: dict[str, Any] = {}
        if stage == STAGE_FORWARD:  # a crash: the flag alone, no P&L field
            fwd = pnl if pnl is not None else {PNL_COMPUTED: False}
        if verdict.passed:
            vid = _insert(
                cur, subject_id=name, domain=domain, definition=definition, outcome="PASS",
                stage=stage, reason_code="lb_above_bar", idempotency_key=key,
                written_by=written_by, n_observations=verdict.n_clusters,
                reason_detail={
                    **charge, "pass": True, "lb": verdict.lb, "n_clusters": verdict.n_clusters,
                    **fwd, **hread, GENERATOR_FINGERPRINT: gen_fp,
                },
            )  # fmt: skip
        else:
            vid = _not_passed_row(cur, fp=fp, name=name, domain=domain, definition=definition,
                                  stage=stage, key=key, written_by=written_by,
                                  charge_id=charge.get("charge_verdict_id"),
                                  extra={**_unverified_detail(spec), **fwd, **hread},
                                  generator_fp=gen_fp)  # fmt: skip
        if vid is None:
            raise SpecRefused("a concurrent look won: this look's verdict was not recorded")
    return verdict


def _forward_counts(
    charge: Mapping[str, Any], charge_bar: Mapping[str, Any]
) -> Callable[[Decision], bool]:
    """The decisions a forward look counts, from its CHARGE (fail-closed): after the
    registration instant, on or after ``bar.span.start``'s day, on or before the clock.
    The ONE predicate: the look and its outcome-blind readiness census both use it."""
    after = _registration(charge)
    span = charge_bar.get("span")
    if not isinstance(span, Mapping):
        raise SpecRefused("the forward charge records no bar.span: nothing is read")
    # A forward-only season's charge records BOTH its clock and its span end null.
    if _open_span(span) and "clock_end" in charge and charge["clock_end"] is None:
        clock = OPEN_END
    else:
        clock = iso_day(charge.get("clock_end"), "the forward charge's clock")
    first = iso_day(span.get("start"), "the forward charge's bar.span.start")

    def counts(d: Decision) -> bool:
        day = hunt_day(d.decision_ts)
        return d.decision_ts > after and first <= day <= clock

    return counts


def forward_readiness(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, receipt: FreezeReceipt, *,
    book: Book, settled: frozenset[str], db: Any,
) -> dict[str, Any]:  # fmt: skip
    """OUTCOME-BLIND (tau 2026-10-23, B2): is a forward look ready to run? A look run
    before its n clusters have settled is a spent shortfall FAIL (A10), so the operator
    asks first. From the committed charge (read, never written) and the rule run on the
    decisions the look would count: those decisions, the clusters the rule fills (in
    decision order, as the look takes them) and how many of them have a SETTLED fill, the
    look's own count, against the charged n. ``settled`` is the set of tickers the venue
    has settled, without their result; nothing here reads an outcome, a P&L, a bound or a
    pass bit, and nothing is written. Refuses as the look would: no committed charge, or a
    look already recorded."""
    if receipt.kind != "forward":
        raise SpecRefused("not a forward receipt")
    fp = spec_fingerprint(spec, card, rule, "forward")
    if fp != receipt.fingerprint:
        raise SpecRefused("the spec, card or rule changed since freeze")
    with db.transaction() as conn, conn.cursor() as cur:
        rows = _read_ledger(cur, str(spec["domain"]))
    charge, charge_bar = _committed_charge(rows, fp, STAGE_FWD_CHARGE)
    if any(r.get("stage") == STAGE_FORWARD and str(r.get("subject_fingerprint")) == fp
           for r in rows):  # fmt: skip
        raise SpecRefused(f"this fingerprint already has a {STAGE_FORWARD} verdict: one look")
    counts = _forward_counts(charge, charge_bar)
    counted = Book([d for d in book.decisions if counts(d)], book.snapshots)
    census: dict[str, int] = {}
    fills = rule_fills(rule, counted, census=census, **spec_scoring(spec))
    order = list(dict.fromkeys(d.cluster for d in counted.decisions))
    filled = {f.cluster for f in fills}
    ready = {f.cluster for f in fills if f.ticker in settled}
    n = int(charge["n"])
    return {
        "n": n, "decisions": len(counted.decisions),
        "clusters_filled": sum(c in filled for c in order),
        "clusters_settled": sum(c in ready for c in order),
        "ready": sum(c in ready for c in order) >= n,
    }  # fmt: skip


def validate(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, receipt: FreezeReceipt, *,
    holdout: Any, read_holdout_outcomes: Callable[[], Mapping[str, str]] | None = None,
    db: Any, written_by: str = "hunt_harness",
    read_source: Callable[[], Mapping[str, Any]] | None = None,
) -> Verdict:  # fmt: skip
    """VALIDATE: the frozen spec's one read of its window's sealed holdout, at the alpha_i
    its charge row committed at freeze, inside the charge's ``bar.window``. ``holdout`` may
    be a loader, called inside the look (a crash building it is the one non-PASS bit). The
    ONLY reader of holdout outcomes (ADR-032 A7). ``read_source`` (called inside the look,
    after the book and the outcomes) names what the loader read: stored on the row as
    :data:`HOLDOUT_READ` (None when the read did not complete); without it the row is
    unchanged.

    A domain in :data:`HOLDOUT_SOURCE_DOMAINS` (crypto) takes its holdout ONLY as a
    ``hunt_crypto.holdout_reader`` (whose one product is ``hunt_crypto.load_holdout``'s
    minted ``HoldoutLoad``), with no outcomes and no read record of the caller's own
    (``hunt_crypto.validate_source``): anything else refuses HOLDOUT_LOAD_REQUIRED before
    the look (no transaction, no loader called, no row written). Every other domain passes
    ``holdout`` and ``read_holdout_outcomes`` (HOLDOUT_OUTCOMES_REQUIRED without them)."""
    if receipt.kind != "validate":
        raise SpecRefused("not a validate receipt")
    if spec.get("domain") in HOLDOUT_SOURCE_DOMAINS:
        from sibyl.research import hunt_crypto  # noqa: PLC0415 — hunt_crypto imports hunt

        load_book, read_outcomes, read_source = hunt_crypto.validate_source(
            holdout, read_holdout_outcomes, read_source, receipt=receipt, db=db, spec=spec
        )
    elif read_holdout_outcomes is None:
        raise SpecRefused(f"{HOLDOUT_OUTCOMES_REQUIRED}: a {spec.get('domain')} validate"
                          " names its holdout outcomes (read_holdout_outcomes)")  # fmt: skip
    else:
        load_book, read_outcomes = _lazy(holdout), read_holdout_outcomes
    return _judge_once(
        spec, card, rule, receipt, load_book=load_book, read_outcomes=read_outcomes,
        db=db, stage=STAGE_VALIDATE, charge_stage=STAGE_CHARGE, written_by=written_by,
        key=f"hunt-validate:{receipt.fingerprint}", read_source=read_source,
    )  # fmt: skip


def forward_look(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, receipt: FreezeReceipt, *,
    book: Book | Callable[[], Book], read_outcomes: Callable[[], Mapping[str, str]], db: Any,
    written_by: str = "hunt_harness", read_source: Callable[[], Mapping[str, Any]] | None = None,
) -> Verdict:  # fmt: skip
    """FORWARD: one look at the declared n, on decisions AFTER the forward charge's own
    registration instant (read from the charge row, never from the caller), at the beta_j
    it committed. A shortfall of n is the non-PASS bit, spent, never rerun (ADR-032 A10).
    ``read_source`` (called inside the look, after the book) names what was read: its
    ``extract_sha256`` (``look_reader.v4_quote_rows``: the v4 extract file's sha256) is
    stored with the P&L, None for a non-v4 source."""
    if receipt.kind != "forward":
        raise SpecRefused("not a forward receipt")
    return _judge_once(
        spec, card, rule, receipt, load_book=_lazy(book), read_outcomes=read_outcomes, db=db,
        stage=STAGE_FORWARD, charge_stage=STAGE_FWD_CHARGE, written_by=written_by,
        key=f"hunt-forward:{receipt.fingerprint}", read_source=read_source,
    )  # fmt: skip


#: The charge row's record of the interpreter's ``major.minor`` (#2721): the rule identity
#: and the calibration cache key hash ``ast.dump`` text, which is stable within a Python
#: minor only, so a look under another minor refuses by name (:func:`python_minor_problem`).
PYTHON_MINOR = "python_minor"


def python_minor() -> str:
    """This interpreter's ``major.minor`` (what a charge records)."""
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def python_minor_problem(
    db: Any, domain: str, fingerprint: str, stage: str = STAGE_FWD_CHARGE
) -> str | None:
    """PYTHON_MINOR_CHANGED when ``fingerprint``'s one committed ``stage`` charge was written
    under another Python minor than this one. Read before the look recomputes its
    fingerprint: under another minor the ``ast.dump`` text, and so the fingerprint, may
    differ, and the look would refuse "no committed charge" or "changed since freeze" with
    nothing saying why. None when the minors match, the charge records none (written
    before #2721) or there is no one committed charge (the look's own refusals speak)."""
    with db.transaction() as conn, conn.cursor() as cur:
        rows = _read_ledger(cur, domain)
    mine = [
        r for r in rows
        if r.get("stage") == stage and str(r.get("subject_fingerprint")) == fingerprint
    ]  # fmt: skip
    if len(mine) != 1:
        return None
    recorded = _json_field(mine[0].get("reason_detail")).get(PYTHON_MINOR)
    if recorded is None or recorded == python_minor():
        return None
    return (
        f"PYTHON_MINOR_CHANGED: the charge was written under Python {recorded}, this is"
        f" {python_minor()}: the rule identity hashes ast.dump text, stable within a minor"
        " only; look under the charge's minor"
    )


def receipt_for(
    db: Any, spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, kind: str = "validate"
) -> FreezeReceipt:
    """The receipt of a COMMITTED, UNREAD charge, rebuilt from its row (ADR-032 A12): a
    crash between the charge and its look must not strand the one bit. Refuses when the
    fingerprint has no committed charge or already has its verdict."""
    if kind not in ("validate", "forward"):
        raise ValueError(kind)
    domain = str(spec.get("domain") or "")
    fp = spec_fingerprint(spec, card, rule, kind)
    with db.transaction() as conn, conn.cursor() as cur:
        rows = _read_ledger(cur, domain)
    charge_stage = STAGE_CHARGE if kind == "validate" else STAGE_FWD_CHARGE
    charge, _ = _committed_charge(rows, fp, charge_stage)
    stage = STAGE_VALIDATE if kind == "validate" else STAGE_FORWARD
    if any(r.get("stage") == stage and str(r.get("subject_fingerprint")) == fp for r in rows):
        raise SpecRefused(f"this fingerprint already has a {stage} verdict: one look")
    checks = [SimCheck(**c) for c in charge.get("calibration") or []]
    slot = int(charge["i"] if kind == "validate" else charge["j"])
    return FreezeReceipt(kind, spec_digest(spec, card, rule), fp, slot, float(charge["alpha"]),
                         int(charge["n"]), [], checks,
                         charge.get("charge_verdict_id"))  # fmt: skip


@dataclass(frozen=True)
class Preflight:
    """A dry freeze: everything up to the charge, at a prospective ``slot``, writing
    nothing. ``refused`` names why the spec would not freeze."""

    digest: str
    fingerprint: str
    slot: int
    alpha: float
    controls: list[ControlResult]
    calibration: list[SimCheck]
    refused: str | None
    n: int | None = None
    #: The TRAIN cluster-size distribution (c)/(d) simulated (#2670); empty if none.
    cluster_sizes: ClusterSizes = ()
    #: The sd-ratio guard's measurement (None: not run, or not a bootstrap-t spec).
    sd_ratio: SdRatio | None = None


def preflight(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: Rule, *, train: Book,
    train_outcomes: Mapping[str, str], cache: CalibrationCache | None, slot: int = 1,
    rule_ref: str | None = None, today: date | None = None,
) -> Preflight:  # fmt: skip
    """Freeze's checks without the ledger or the charge: the refusals, controls (a) and
    (b) on TRAIN, the spec's rule on TRAIN with §6's TRAIN checks (as freeze runs them), and
    (c)/(d) at ``alpha_i(slot)``. Read-only (nothing is written)."""
    digest = spec_digest(spec, card, rule)
    problems = freeze_problems(spec, card, rule, rule_ref, today=today or hunt_today())
    if not problems:  # the inflation freeze cuts n at (a crypto card's certified map)
        try:
            inflation = floor_inflation(str(spec["domain"]), card)
        except SpecRefused as exc:
            problems = [exc.reason]
    fp = spec_fingerprint(spec, card, rule) if not problems else ""
    a = alpha_i(slot)
    if problems:
        return Preflight(digest, fp, slot, a, [], [], "; ".join(problems))
    controls = controls_ab(
        train, train_outcomes, quote_max_age_s=quote_max_age(spec),
        test=str(spec["bar"]["test"]), b=live_b(0.05), buffer=spec_buffer(spec),
        size_unverified=size_unverified(spec), fill_at_trigger=fills_at_trigger(spec),
        domain=spec_scoring(spec)["domain"], pick_one=spec_scoring(spec)["pick_one"],
    )  # fmt: skip
    try:
        trained = train_problems(spec, rule, train, train_outcomes)
        sizes = train_cluster_sizes(spec, rule, train, train_outcomes)
    except SpecRefused as exc:
        trained, sizes = [exc.reason], ()
    n: int | None = None
    checks: list[SimCheck] = []
    guard: SdRatio | None = None
    if sizes:  # non-empty sizes: some TRAIN fill settled, so the guard can measure
        # freeze's guard, the same function, BEFORE any (c)/(d) check
        guard = sd_guard(spec, rule, train, train_outcomes, sizes)
        unmodelled = sd_ratio_problem(guard)
        if unmodelled:
            prior = [c.name for c in controls if not c.ok] + trained
            return Preflight(digest, fp, slot, a, controls, [], "; ".join([unmodelled, *prior]),
                             None, sizes, guard)  # fmt: skip
        n, checks, _, _ = _size_n(
            spec, alpha=a, cache=cache, cluster_sizes=sizes, inflation=inflation
        )
    bad = (
        [c.name for c in controls if not c.ok]
        + trained
        + ([] if sizes else ["no TRAIN cluster sizes: (c)/(d) not run"])
        + [f"{c.kind}@{c.alpha:.4g}" for c in checks if not c.ok]
    )
    return Preflight(digest, fp, slot, a, controls, checks,
                     ("calibration failed: " + ", ".join(bad)) if bad else None, n,
                     sizes, guard)  # fmt: skip
