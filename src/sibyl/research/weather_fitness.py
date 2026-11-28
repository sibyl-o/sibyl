"""Venue-anchored fitness for the weather research tournament.

WHY THIS EXISTS. The weather tournament scored ``1 - Brier`` against
``data/validator_outcomes.jsonl``, whose ``actual_outcome_yes`` is whatever our own
settler decided. That settler read the ticker letter as a direction and was wrong
346 of 750 times over 2026-09-20..23 (gmk, measured 2026-09-23 23:58Z); across the
file, 797 of 1,752 weather rows carrying ``yes_prob`` disagree with Kalshi's own
verdict (measured 2026-09-24 00:06Z). The file is append-only, so #2313 fixing the
settler going forward did not repair it. A tournament scored on those labels ranks
challengers by agreement with a coin-flip-quality label, and an RSI loop pointed at
it would optimise toward the settler's bug. This module scores against the venue.

WHAT IS SCORED, and why each filter is there:

* **The record-only cohort** (``strategy='weather_baseline'``, ``record_only``).
  Directional rows are selected by edge and are the model grading its own picks;
  this cohort is not. It is not selection-FREE either, and an earlier version of
  this docstring said it recorded "every leg of every ladder at each pass", which
  is false: a pass records a leg only if the model has a probability for it AND
  the market has a fresh two-sided quote (``baseline_observations`` funnel). See
  "Incomplete passes" below.
* **P(YES) only.** The cohort writes ``side='yes'`` with ``predicted_prob`` = P(YES)
  (measured 2026-09-24 00:12Z: 2,565 rows, every one ``side='yes'``). A row with
  any other side means the convention changed under us, and the round FAILS CLOSED
  (:class:`ProbabilityConventionError`) rather than scoring a side-relative number
  as P(YES) — the corruption ADR-021 #24 documents for crypto.
* **The venue's verdict is the label** — :func:`venue_verdicts` ``.decided`` only.
  Contradictory, unreadable and undecided legs are excluded and counted, never
  defaulted to NO. ``lookup_failed`` makes the whole round unscoreable.
* **R2b, exactly one YES per event.** A daily-high ladder is a mutually exclusive
  partition. An event is scored only if EVERY leg of the event — every captured leg
  and every leg the cohort priced — is decided by the venue, none is contradictory or
  unreadable, and exactly one is YES. Anything else is a broken partition or an
  incomplete one, and scoring it would mix a capture defect into the fitness. NONE is
  excluded too when a leg is missing: the venue can settle every cell NO (a fractional
  value, R4 branch B1A), and a leg nothing captured has no verdict to say otherwise.
* **A MISSING leg is in the rest cell (ADR-026 amendment 2026-10-07, the G2 rest
  cell).** A leg the venue listed but neither the cohort priced nor the capture saw (a
  one-sided touch is never recorded, so never captured) belonged to no cell. NY
  2026-09-30 scored 5 cells summing to 0.9223; the family renormalised them, and G2's
  max-stat crit for round 1 went to 699.28. Now the mass the pass left is always one
  rest cell: when a known leg is unpriced (as below), or when no known leg is but the
  pass leaves more than :data:`MISSING_LEG_MASS_TOL`. The cell is YES iff the event's
  one (known) YES is in it, so a cell of missing legs alone is NO. A complete pass
  (every leg known, mass 1) scores exactly as before, and a round with no missing leg
  keeps its notes byte for byte.
* **Incomplete passes: the unpriced legs are ONE cell at the mass the pass left.**
  A pass often lacks some legs of its ladder — 14 of 16 events in the 30 days to
  2026-09-24 19:11Z, usually the tails. The funnel at four scored pre-cutoff passes:
  09-21 13:16Z (scanned 30, stale 5, no_probability 0), 09-22 13:16Z (30, stale 6,
  0), 09-23 13:01Z (30, stale 2 + no_quote 1, 0) and the 09-20 16:29Z restart pass
  (60, no_quote 13, no_probability 10) — mostly the MARKET's gaps (no fresh two-sided
  touch), occasionally the model's. Excluding incomplete events (round 2 tried it)
  left 2 of 16. Scoring around the gap (round 2 shipped it) let an unpriced YES leg
  escape its penalty (round 2 panel: Gemini, OpenAI, DeepSeek). The ladder is a
  partition and the pricer's ladder is never over-committed — across 138 passes
  since the epoch none sums above 1.0000; complete passes have median 1.0000,
  incomplete ones 0.8245 (2026-09-24 20:15Z) — so the pass's own probability for the
  legs it did not record is ``1 - sum(priced)``. They are scored as one row at that
  mass, YES exactly when the event's YES is among them (:func:`_rest_of_ladder`).
  The invariant: with one unpriced leg — the common case — an omitted leg is scored
  EXACTLY as the forecast the pass implies for it, so omitting a leg is never scored
  better than pricing it at that probability outright. That is not "declining never
  raises a realized score": declining a leg and renormalising the rest scores as a
  forecast of 0 on that leg, which a realization can favour exactly as it would
  favour pricing 0 explicitly (round 3 panel: OpenAI, DeepSeek). Under a proper score
  that sharper forecast has no expected edge unless it is right. Declining the YES
  leg that way pays the full penalty. Residual, stated: with two or more unpriced
  legs the merged cell forgives errors BETWEEN them and weighs them as one row —
  which only a pricer that omits can use; no rule is both proper and omission-proof
  once the pricer can omit. Each round reports ``incomplete_pass_events`` (= cells),
  ``unpriced_legs`` (their difference is the legs merged away) and
  ``incoherent_passes``.
  A challenger cannot choose rows. Every challenger is scored on the same cohort
  rows ("Challengers", below): it transforms them, and a transform that returns an
  invalid probability fails its round rather than drop a leg into this cell.
* **No look-ahead — as far as a 10:00 cutoff goes.** The cohort records passes up
  to ~19Z on the target day, when the market has effectively seen the high (one
  sampled row: model 5.6% on a leg quoted 89-93c that settled YES). Rows predicted at
  or after :data:`FORECAST_CUTOFF_LOCAL` in the station's own timezone on the target
  date are excluded. 10:00 is not before every daily high — a frontal passage can
  put the day's high overnight — so this is a same-day 10:00 NOWCAST regime, not a
  day-ahead forecast: absolute skill is flattered on those days, identically for the
  incumbent, every challenger and the market quote of the same pass. The cohort is
  DAILY_HIGH only (measured) and a DAILY_LOW key is refused (``unparseable_event``):
  a low falls near dawn, so this cutoff would leak it outright.
* **One pass per event** — the latest pre-cutoff pass. Every leg of a pass shares
  its ``predicted_at``; scoring each pass would weight events by how often the
  daemon happened to poll them.
* **The current incumbent only** — rows predicted at or after
  :data:`WEATHER_FITNESS_EPOCH_UTC`, the moment gmk began serving #2289's pricer.
  Rows before it came from a different pricing function under the same model id.
  The epoch guards the past only: a later pricer change under the same model id
  re-enters the cohort, and needs a new epoch.
* **Each event counts once (RSI PR-3a, ``weather-venue-bar-v2``).** A daily-high
  ladder is a partition with one outcome per event, so its legs are not independent
  observations. A CELL is a priced leg or the event's rest-of-ladder cell, and
  ``ic = 1 - B`` where ``B`` is the mean over events of the mean over that event's
  cells of ``(p - y)^2``. ``n_observations`` is the number of events; ``n_tickers``
  and the notes' ``n_legs`` count cells. For one event with K cells the event term
  is its multiclass Brier (the sum of its cells' binary Brier) divided by K, so it
  stays on the per-leg [0, 1] scale the bar's ``ic_delta`` was registered on. Until
  PR-3a the round averaged over cells, which weighted an event by its cell count (a
  6-cell event 6/5 of a 5-cell one) and reported every cell as an observation: 63
  for 11 events on production (gmk, read-only, 2026-09-24 23:15:31Z; 5-6 cells per
  event, mean 5.73). The market's Brier uses the same rule over the events whose
  every cell has a quoted mid, and the base rate is scored the same way; see
  :func:`score_round_for_weather_venue`.

CHALLENGERS (RSI PR-4). The only predictions this module reads are the incumbent
cohort's. A challenger is a registered TRANSFORM of them
(:mod:`sibyl.research.weather_predictor`), scored by
:func:`score_round_for_weather_challenger` on the population
:func:`load_weather_fitness_rows` gives the baseline. It gets the baseline's cells,
minus two filters that depend only on the cohort's own records, never on θ:

- events whose pass was predicted before the challenger's registration (forward
  only);
- events with a PRICED cell that has no quote. The rest cell never counts here: no
  quote carries it, and the family does not read its mid.

A roster entry with no predictor (a state file written before PR-4) still returns
``ic=None`` and reads nothing. The incumbent's number under a challenger's name would
be a measurement of a model that never ran.

WHAT THIS IS NOT, yet:

* **Not finality-gated.** :func:`venue_verdicts` takes a usable verdict whatever the
  market's status; 18 weather tickers' only usable capture is ``determined``, never
  ``finalized`` (gmk, 2026-09-24 19:02Z), because nothing re-captures a market that
  already has a result. The status policy belongs in ``determination_store`` for
  every consumer at once (#2325), not in a fourth copy here.

The round notes carry the market's Brier (YES mid from the recorded quote) and an
in-sample base-rate Brier beside the model's, because beating the incumbent is not
evidence of edge: measured on the pre-#2289 cohort the incumbent scored Brier
0.2549 against the market's 0.1162. On the event rule the post-epoch cohort scored
0.2015 against the market's 0.1178 over 11 events (gmk, read-only, 2026-09-24
23:15:31Z).
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from sibyl.domains.weather.city_codes import normalize_city
from sibyl.domains.weather.station_tz import city_timezone
from sibyl.reality.determination_store import (
    SETTLE_REASON_FRACTIONAL,
    SETTLE_REASON_UNFINALIZED,
    settleable,
    venue_verdicts,
)

if TYPE_CHECKING:
    from sibyl.research.tournament import RoundResult

logger = logging.getLogger(__name__)

#: When gmk began serving #2289's pricer (``207ccb271``, an ancestor of the
#: ``e09bbe229`` deploy). Measured 2026-09-24 00:12Z:
#: ``journalctl --user -u sibyl-paper-weather`` -> "Sep 20 12:28:15 gmk systemd[1837]:
#: Started sibyl-paper-weather.service", the only start between #2289's merge
#: (2026-09-20T08:04:17-04:00) and 2026-09-21. The ensemble unit started 21s earlier;
#: the later of the two is the one that bounds both.
WEATHER_FITNESS_EPOCH_UTC = datetime(2026, 9, 20, 16, 28, 15, tzinfo=UTC)

#: Latest station-local time on the target date at which a daily-high prediction is
#: still a forecast rather than a partial observation.
FORECAST_CUTOFF_LOCAL = time(10, 0)

#: The unselected record-only cohort this fitness function scores.
COHORT_STRATEGY = "weather_baseline"

#: The mass a pass must leave, with no known leg unpriced, before the event gets a rest
#: cell for a MISSING leg (ADR-026 amendment, the G2 rest cell). Below it the pass is
#: complete up to float error, and the event scores exactly as before.
MISSING_LEG_MASS_TOL = 1e-9

# `settled_at IS NOT NULL` is REDUNDANT with the window bounds (NULL compares neither
# >= nor <), so deleting it survives the integration test by construction; it is kept
# so that widening the window to an open bound cannot quietly admit unsettled rows.
_COHORT_SQL = """
    SELECT contract_id, event_ticker, predicted_at, predicted_prob, side,
           quote_bid_cents, quote_ask_cents
      FROM alpha_event_ledger
     WHERE domain = 'weather'
       AND strategy = %s
       AND record_only
       AND NOT COALESCE(quarantined, FALSE)
       AND NOT is_backtest
       AND settled_at IS NOT NULL
       AND settled_at >= %s
       AND settled_at < %s
       AND predicted_at >= %s
"""

# Every captured leg of the events being scored, not just the legs in the cohort.
# R2b is a property of the venue's WHOLE ladder: a YES on a leg the cohort never
# recorded still makes the event's partition what it is.
#
# The LIKE is a FETCH bound, not the join: every returned ticker is regrouped by its
# exact venue event (`_kalshi_event`), so a lookalike `…-26SEP221-…` fetched under a
# `…-26SEP22` prefix still lands under its own key. The `-` in `_like_prefix` only
# keeps such rows out of the fetch (deleting it survives the integration test).
_EVENT_LEGS_SQL = """
    SELECT DISTINCT requested_ticker AS ticker
      FROM venue_determination
     WHERE domain = 'weather'
       AND requested_ticker LIKE ANY(%s)
"""
# The same legs AS OF an instant: only captures fetched at or before it. It pairs with
# ``venue_verdicts(as_of=)``: a leg first captured after the instant was unknown then, so
# admitting it (with its verdict excluded) would turn a decided event undecided.
_EVENT_LEGS_SQL_AS_OF = """
    SELECT DISTINCT requested_ticker AS ticker
      FROM venue_determination
     WHERE domain = 'weather'
       AND requested_ticker LIKE ANY(%s)
       AND fetched_at <= %s
"""


class ProbabilityConventionError(RuntimeError):
    """A cohort row is not P(YES); the round must not be scored at all."""


class _DbLike(Protocol):
    # Structurally identical to determination_store's handle protocol, which
    # `venue_verdicts` requires; this module itself only reads.
    def execute(self, query: str, params: tuple[Any, ...] | None = ...) -> None: ...

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class FitnessRow:
    """One scored cell — a priced leg, or an event's rest-of-ladder cell — with the
    model's P(YES), the market's YES mid and the venue's verdict."""

    contract_id: str
    event_key: str
    predicted_at: datetime
    p_yes: float
    mid_yes: float | None
    label: bool
    #: True only for the rest-of-ladder cell. Its ``contract_id`` cannot say so: a
    #: rest cell holding ONE unpriced leg carries that leg's plain ticker.
    is_rest: bool = False


@dataclass
class FitnessPopulation:
    rows: list[FitnessRow] = field(default_factory=list)
    excluded: Counter[str] = field(default_factory=Counter)
    lookup_failed: bool = False
    #: Scored events whose pass lacked some legs of the ladder, and how many legs.
    incomplete_pass_events: int = 0
    unpriced_legs: int = 0
    #: Passes whose priced legs sum above 1 — the rest cell is then clamped to 0.
    incoherent_passes: int = 0
    #: Scored events whose rest cell holds only a MISSING leg: no known leg went unpriced,
    #: yet the pass left mass (ADR-026 amendment, the G2 rest cell).
    missing_leg_events: int = 0
    #: Legs of scored events whose label came through the 24h FALLBACK — a verdict the
    #: venue had determined but not finalized (#2326). Reported in every round's notes.
    unfinalized_labels: int = 0

    @property
    def n_events(self) -> int:
        return len({r.event_key for r in self.rows})


def _parse_event_key(event_key: str) -> tuple[date, str] | None:
    """``WX:DAILY_HIGH:2026-09-22:NY`` -> (2026-09-22, "NY"); None if not that shape."""
    parts = event_key.split(":")
    if len(parts) != 4 or parts[0] != "WX" or parts[1] != "DAILY_HIGH":
        return None
    try:
        return date.fromisoformat(parts[2]), parts[3]
    except ValueError:
        return None


def forecast_cutoff_utc(target: date, city: str) -> datetime | None:
    """The UTC instant after which a prediction for ``city``'s ``target`` high leaks."""
    tz = city_timezone(normalize_city(city) or "")
    if tz is None:
        return None
    return datetime.combine(target, FORECAST_CUTOFF_LOCAL, tzinfo=tz).astimezone(UTC)


def _yes_mid(bid: Any, ask: Any) -> float | None:
    if bid is None or ask is None:
        return None
    b, a = int(bid), int(ask)
    if not 0 <= b <= a <= 100:
        return None
    return (b + a) / 200.0


def _kalshi_event(contract_id: str) -> str:
    """``KXHIGHNY-26SEP22-B69.5`` -> ``KXHIGHNY-26SEP22`` (the venue's event)."""
    return contract_id.rsplit("-", 1)[0]


def _like_prefix(event: str) -> str:
    escaped = event.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}-%"


def load_weather_fitness_rows(
    db: _DbLike,
    *,
    window_start: datetime,
    window_end: datetime,
    as_of: datetime | None = None,
) -> FitnessPopulation:
    """The scored population for ``[window_start, window_end)`` by ``settled_at``.

    ``as_of`` bounds the venue's side to captures fetched at or before it (the legs and
    their verdicts alike), so the population is what the venue had said by then: the
    weather live gate passes each look's instant. ``None`` (the tournament) reads every
    capture, as before.

    Raises :class:`ProbabilityConventionError` if any cohort row is not P(YES).
    """
    pop = FitnessPopulation()
    raw = db.fetch_all_dicts(
        _COHORT_SQL, (COHORT_STRATEGY, window_start, window_end, WEATHER_FITNESS_EPOCH_UTC)
    )

    # Pass 1 — per-row validity and the look-ahead cutoff.
    candidates: dict[str, list[dict[str, Any]]] = {}
    # Every leg the cohort priced for an event, VALID OR NOT. A leg dropped below for
    # a bad probability must still count as a leg of its event in pass 3: if the venue
    # has not captured it either, nothing else would mention it, and the event would
    # pass as fully settled — and fully priced — without it.
    priced_legs: dict[str, set[str]] = {}
    for r in raw:
        side = r.get("side")
        if side != "yes":
            raise ProbabilityConventionError(
                f"{r.get('contract_id')!r} carries side={side!r}; the "
                f"{COHORT_STRATEGY} cohort is scored as P(YES) and nothing else"
            )
        priced_legs.setdefault(str(r.get("event_ticker") or ""), set()).add(
            str(r.get("contract_id"))
        )
        p = r.get("predicted_prob")
        if isinstance(p, bool) or not isinstance(p, int | float) or not 0.0 <= float(p) <= 1.0:
            pop.excluded["bad_probability"] += 1
            continue
        parsed = _parse_event_key(str(r.get("event_ticker") or ""))
        if parsed is None:
            pop.excluded["unparseable_event"] += 1
            continue
        cutoff = forecast_cutoff_utc(*parsed)
        if cutoff is None:
            pop.excluded["no_station_timezone"] += 1
            continue
        if r["predicted_at"] >= cutoff:
            pop.excluded["after_forecast_cutoff"] += 1
            continue
        candidates.setdefault(str(r["event_ticker"]), []).append(r)

    # Pass 2 — one pass per event: the latest pre-cutoff pass, one row per leg.
    passes: dict[str, list[dict[str, Any]]] = {}
    for event_key, rows in candidates.items():
        latest = max(row["predicted_at"] for row in rows)
        by_leg: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row["predicted_at"] != latest:
                pop.excluded["superseded_pass"] += 1
            elif str(row["contract_id"]) in by_leg:
                pop.excluded["duplicate_leg"] += 1
            else:
                by_leg[str(row["contract_id"])] = row
        venue_events = {_kalshi_event(cid) for cid in by_leg}
        if len(venue_events) != 1:
            pop.excluded["event_spans_venue_events"] += len(by_leg)
            continue
        passes[event_key] = list(by_leg.values())

    if not passes:
        return pop

    # Pass 3 — the venue's verdict over every captured leg of each event.
    venue_event = {k: _kalshi_event(str(rows[0]["contract_id"])) for k, rows in passes.items()}
    patterns = [_like_prefix(e) for e in sorted(set(venue_event.values()))]
    if as_of is None:
        legs_rows = db.fetch_all_dicts(_EVENT_LEGS_SQL, (patterns,))
    else:
        legs_rows = db.fetch_all_dicts(_EVENT_LEGS_SQL_AS_OF, (patterns, as_of))
    legs_by_event: dict[str, set[str]] = {}
    for lr in legs_rows:
        t = str(lr.get("ticker") or "")
        if t:
            legs_by_event.setdefault(_kalshi_event(t), set()).add(t)
    # Only CAPTURED legs are looked up. A priced leg with no capture cannot be decided,
    # and it is still a leg of its event below (via `priced_legs`), so its event fails
    # closed as undecided. Looking priced legs up as well would change nothing while
    # the fetch is right, and would let an event score if the fetch ever missed a leg.
    all_legs = set().union(*legs_by_event.values()) if legs_by_event else set()
    verdicts = venue_verdicts(sorted(all_legs), domain="weather", db=db, as_of=as_of)
    if verdicts.lookup_failed:
        pop.lookup_failed = True
        return pop

    for event_key, rows in passes.items():
        legs = legs_by_event.get(venue_event[event_key], set()) | priced_legs[event_key]
        # Under the venue's OUTCOME REVIEW (#2394, Rule 7.1): no label until a later
        # finalized capture, whatever the pre-review captures say. Named, and first.
        if legs & verdicts.under_review:
            pop.excluded["event_under_review"] += len(rows)
            continue
        if legs & verdicts.contradictory:
            pop.excluded["event_contradictory"] += len(rows)
            continue
        # A "last fair price" settle (#2393): the venue paid a price on some leg, so the
        # event has no one-YES partition to score (tau's ruling, 2026-09-27). Excluded
        # under its OWN name, not as an unreadable or undecided event.
        if legs & verdicts.fractional.keys():
            pop.excluded[SETTLE_REASON_FRACTIONAL] += len(rows)
            continue
        if legs & verdicts.unreadable:
            pop.excluded["event_unreadable"] += len(rows)
            continue
        # A leg is a label only if a settler could act on its verdict as of the window
        # end — the ONE finality policy (#2325): final at once, a verdict the venue has
        # only DETERMINED after 24h. Scoring a verdict the settler is still waiting on
        # would label with something the ledger has not accepted.
        settled = {t: settleable(verdicts, t, now=window_end) for t in legs}
        labels = {t: v[0] for t, v in settled.items() if v is not None}
        if len(labels) != len(legs):
            pop.excluded["event_undecided"] += len(rows)
            continue
        n_yes = sum(1 for t in legs if labels[t])
        # No known YES stays EXCLUDED, a missing leg or not: the venue can settle EVERY
        # cell NO (a fractional value, R4 branch B1A), and a leg nothing captured has no
        # verdict, so "its YES is in the missing leg" would be a guess, never a label.
        if n_yes != 1:
            pop.excluded["event_not_exactly_one_yes"] += len(rows)
            continue
        unpriced = legs - {str(r["contract_id"]) for r in rows}
        # THE MISSING LEG (ADR-026 amendment, the G2 rest cell). A leg the venue listed
        # but nothing here recorded (the cohort skips a one-sided touch, so it is never
        # priced, and so never captured) is in no known leg, and the pass's mass for it is
        # what it left: 1 - S. Before this, the event scored without that cell, the family
        # renormalised its priced cells over S, and G2's max-stat crit blew up.
        missing_mass = not unpriced and has_rest_cell(
            [float(r["predicted_prob"]) for r in rows], unpriced=False
        )
        pop.unfinalized_labels += sum(
            1 for v in settled.values() if v is not None and v[1] == SETTLE_REASON_UNFINALIZED
        )
        mids: list[float | None] = []
        for r in rows:
            cid = str(r["contract_id"])
            mid = _yes_mid(r.get("quote_bid_cents"), r.get("quote_ask_cents"))
            mids.append(mid)
            pop.rows.append(
                FitnessRow(
                    contract_id=cid,
                    event_key=event_key,
                    predicted_at=r["predicted_at"],
                    p_yes=float(r["predicted_prob"]),
                    mid_yes=mid,
                    label=labels[cid],
                )
            )
        if unpriced:
            pop.incomplete_pass_events += 1
            pop.unpriced_legs += len(unpriced)
        elif missing_mass:
            pop.missing_leg_events += 1
        if unpriced or missing_mass:
            pop.rows.append(_rest_of_ladder(event_key, rows, mids, unpriced, labels, pop))
    return pop


def has_rest_cell(priced_probs: list[float], *, unpriced: bool) -> bool:
    """Whether an event whose pass priced ``priced_probs`` gets a rest-of-ladder cell: a
    KNOWN leg went unpriced, or the pass left more than :data:`MISSING_LEG_MASS_TOL` for a
    leg nothing recorded (the missing leg). SHARED with the weather book's serving path
    (``domains.weather.theta_serving``, RSI S3), so a θ served at decision time sees the
    cells this scorer will score."""
    return unpriced or 1.0 - sum(priced_probs) > MISSING_LEG_MASS_TOL


def rest_cell_mass(
    priced_probs: list[float], mids: list[float | None]
) -> tuple[float, float | None]:
    """``(p, market)`` of the rest-of-ladder cell: the incumbent's mass the pass left,
    ``max(0, 1 - sum(priced))``, and the market's (``None`` unless every priced cell has a
    mid and they leave a residual). See :func:`_rest_of_ladder`; SHARED with the serving
    path (:func:`has_rest_cell`)."""
    priced_mass = sum(priced_probs)
    # The market's price for the rest cell is the mass its priced mids leave — when they
    # leave any. Mids are touch midpoints and over-round across a ladder, so on an
    # incomplete event they often already sum to >= 1: measured 2026-09-25 01:56Z, 9 of 9
    # rest cells, priced mids 1.000-1.065 (sibyl-0c, RSI PR-4 design; gmk, read-only;
    # handoff measurements/pr4_partition_out_20260925T0156Z.txt). The old
    # clamp to 0 then scored the market's rest cell at exactly 0 — a number no quote
    # carried. No residual means no market price: the event is not fully quoted, and the
    # market line leaves it out rather than inventing one.
    #
    # The residual is taken on the half-cent grid, not in float: every mid is
    # (bid + ask) / 200 of integer-cent quotes (_yes_mid), so rounding the sum to that
    # grid recovers it exactly, while a float sum does not (0.01 + 0.29 + 0.70 ==
    # 0.9999999999999999) and would leave a 1e-16 "residual", the clamp artifact again
    # (panel PR-3a r1, OpenAI). Mids lie in [0, 1], so the residual never exceeds 1.
    market_rest: float | None = None
    if all(m is not None for m in mids):
        half_cents = round(200 * sum(m for m in mids if m is not None))
        market_rest = (200 - half_cents) / 200 if half_cents < 200 else None
    return max(0.0, 1.0 - priced_mass), market_rest


def _rest_of_ladder(
    event_key: str,
    rows: list[dict[str, Any]],
    mids: list[float | None],
    unpriced: set[str],
    labels: dict[str, bool],
    pop: FitnessPopulation,
) -> FitnessRow:
    """The legs a pass did not price, scored as ONE cell at the mass the pass left for them.

    ``unpriced`` are the KNOWN legs it did not price; a leg nothing recorded (the missing
    leg, ADR-026 amendment) is in this cell too, at the same mass. Its label is derived:
    YES iff the event's one YES (a known leg; R2b) is among ``unpriced``, so a cell
    holding only missing legs is NO. With no known unpriced leg it carries the event's
    ticker plus ``+uncaptured``.

    A daily-high ladder is a partition, so the pass's own probability for the legs it
    did not record is ``1 - sum(priced)`` — never negative on production (no pass since
    the epoch sums above 1.0000; measured 2026-09-24 20:15Z). The cell is YES exactly
    when the event's one YES leg is among them. With one unpriced leg this scores the
    omission exactly as the forecast the pass implies for it: never better than
    pricing that probability outright (a pass that renormalises its priced legs to 1
    implies 0, and is scored as 0 — the full penalty when that leg was the YES). With
    two or more the cell is proper for the COARSENED ladder but forgives errors
    between the merged legs — the residual an omitting PRICER could use, and why both
    ``incomplete_pass_events`` and ``unpriced_legs`` are reported (their difference is
    the legs merged away). No rule is both proper and omission-proof once a pricer can
    omit; see the module docstring.
    """
    priced = [float(r["predicted_prob"]) for r in rows]
    if sum(priced) > 1.0:
        pop.incoherent_passes += 1
    p_rest, market_rest = rest_cell_mass(priced, mids)
    cell_id = (
        "+".join(sorted(unpriced))
        if unpriced
        else f"{_kalshi_event(str(rows[0]['contract_id']))}+uncaptured"
    )
    return FitnessRow(
        contract_id=cell_id,
        event_key=event_key,
        predicted_at=rows[0]["predicted_at"],
        p_yes=p_rest,
        mid_yes=market_rest,
        label=any(labels[t] for t in unpriced),
        is_rest=True,
    )


def _brier(pairs: list[tuple[float, bool]]) -> float:
    return sum((p - (1.0 if y else 0.0)) ** 2 for p, y in pairs) / len(pairs)


def _event_brier(events: list[list[tuple[float, bool]]]) -> float:
    """The mean over events of each event's mean cell Brier: every event weighs the same
    whatever its number of cells."""
    return sum(_brier(cells) for cells in events) / len(events)


def _quoted_cells(cells: list[FitnessRow]) -> list[tuple[float, bool]] | None:
    """One event's (market mid, label) pairs, or None unless EVERY cell has a mid."""
    pairs: list[tuple[float, bool]] = []
    for r in cells:
        if r.mid_yes is None:
            return None
        pairs.append((r.mid_yes, r.label))
    return pairs


def _round_population(
    as_of: str, window_days: int, db: _DbLike | None
) -> tuple[FitnessPopulation, str, str] | str:
    """``(population, window, exclusions)`` for a round at ``as_of``, or the note of a
    round that cannot be scored. The baseline and every challenger load through here,
    so they see one definition of the population."""
    try:
        as_of_ts = datetime.fromisoformat(as_of)
    except ValueError:
        return f"invalid as_of: {as_of}"
    if as_of_ts.tzinfo is None:
        as_of_ts = as_of_ts.replace(tzinfo=UTC)
    window_start = as_of_ts - timedelta(days=window_days)

    if db is None:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
    try:
        pop = load_weather_fitness_rows(db, window_start=window_start, window_end=as_of_ts)
    except ProbabilityConventionError as exc:
        logger.error("weather venue fitness FAILED CLOSED: %s", exc)
        return f"FAIL-CLOSED probability convention: {exc}"

    excluded = " ".join(f"{k}={v}" for k, v in sorted(pop.excluded.items()))
    window = f"window=[{window_start.isoformat()},{as_of_ts.isoformat()})"
    if pop.lookup_failed:
        return f"{window} venue verdict lookup FAILED — unscoreable, not empty"
    return pop, window, excluded


def score_round_for_weather_venue(
    *,
    challenger_name: str,
    as_of: str,
    window_days: int = 30,
    cohort_label: str = "",
    db: _DbLike | None = None,
) -> RoundResult:
    """One tournament round for the weather incumbent, scored on the venue's verdict.

    ``ic = 1 - B`` over the population :func:`load_weather_fitness_rows` returns, where
    ``B`` is the mean over EVENTS of the mean over that event's cells of ``(p - y)^2``;
    ``1 - B`` keeps the direction of every other binary domain's ``1 - Brier``.
    ``n_observations`` is the number of events, and a round with fewer than two
    events is unscored. The notes report the market's Brier on the same rule over the
    events whose every cell has a quoted mid (``n_quoted_events``), and the Brier of
    the in-sample base rate on the same rule. Prediction dispersion (``pred_std``,
    ``pred_distinct_frac``) is over cells. Returns ``ic=None`` — never a guessed
    number — when the round cannot be scored.
    """
    from sibyl.research.tournament import RoundResult

    def _unscored(note: str) -> RoundResult:
        return RoundResult(
            challenger_name=challenger_name,
            round_at=as_of,
            ic=None,
            n_observations=0,
            n_tickers=0,
            cohort_label=cohort_label,
            notes=note,
        )

    loaded = _round_population(as_of, window_days, db)
    if isinstance(loaded, str):
        return _unscored(loaded)
    pop, window, excluded = loaded
    n_events = pop.n_events
    n_legs = len(pop.rows)
    if n_events < 2:
        return _unscored(
            f"{window} n_events={n_events} n_legs={n_legs} (insufficient) {excluded}".rstrip()
        )

    by_event: dict[str, list[FitnessRow]] = {}
    for r in pop.rows:
        by_event.setdefault(r.event_key, []).append(r)
    events = list(by_event.values())
    brier = _event_brier([[(r.p_yes, r.label) for r in ev] for ev in events])
    # The event-weighted YES rate: the constant c at which the derivative of this rule,
    # (2/E) * sum over events of (c - that event's YES fraction), is zero — so it is
    # the constant forecast this rule scores best, as the cell YES rate was under the
    # cell mean.
    base_rate = sum(sum(1 for r in ev if r.label) / len(ev) for ev in events) / len(events)
    base_rate_brier = _event_brier([[(base_rate, r.label) for r in ev] for ev in events])
    quoted = [q for q in (_quoted_cells(ev) for ev in events) if q is not None]
    market = (
        f"market_brier={_event_brier(quoted):.4f} n_quoted_events={len(quoted)}"
        if quoted
        else "n_quoted_events=0"
    )

    probs = [r.p_yes for r in pop.rows]
    mean_p = sum(probs) / n_legs
    pred_std = math.sqrt(sum((q - mean_p) ** 2 for q in probs) / n_legs)
    pred_distinct_frac = len({round(q, 3) for q in probs}) / n_legs
    contracts = sorted({r.contract_id for r in pop.rows})
    universe_hash = hashlib.sha256("\n".join(contracts).encode()).hexdigest()[:16]

    # Only a round that HAS a missing leg names it: every other round's notes stay
    # byte-identical to before the rest cell (ADR-026 amendment 2026-10-07).
    missing = f"missing_leg_events={pop.missing_leg_events} " if pop.missing_leg_events else ""
    notes = (
        f"label=venue_determination scored={COHORT_STRATEGY} {window} "
        f"n_events={n_events} n_legs={n_legs} brier={brier:.4f} "
        f"incomplete_pass_events={pop.incomplete_pass_events} "
        f"unpriced_legs={pop.unpriced_legs} incoherent_passes={pop.incoherent_passes} "
        f"{missing}unfinalized_labels={pop.unfinalized_labels} "
        f"{market} base_rate_brier={base_rate_brier:.4f} pred_std={pred_std:.4f} {excluded}"
    ).rstrip()
    logger.info("weather venue round: challenger=%s as_of=%s %s", challenger_name, as_of, notes)
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=1.0 - brier,
        n_observations=n_events,
        n_tickers=len(contracts),
        cohort_label=cohort_label,
        notes=notes,
        pred_std=pred_std,
        pred_distinct_frac=pred_distinct_frac,
        universe_hash=universe_hash,
    )


def _challenger_events(
    pop: FitnessPopulation, registered: datetime
) -> tuple[list[tuple[str, list[FitnessRow]]], int, int]:
    """The events a challenger registered at ``registered`` is scored on, and how many it
    is not: predicted before its registration (not forward of θ), or with a PRICED cell
    that has no quote (the family needs a mid there; the incumbent's price is never
    substituted). Both depend only on the cohort's records, so every θ registered at the
    same time sees the same events: the family matrix (:func:`score_family_round`) reads
    this same function."""
    by_event: dict[str, list[FitnessRow]] = {}
    for r in pop.rows:
        by_event.setdefault(r.event_key, []).append(r)
    pre_registration = unquoted = 0
    events: list[tuple[str, list[FitnessRow]]] = []
    # SORTED by key, never first appearance. The cohort query has no ORDER BY, and the
    # paired gate bootstraps these events POSITIONALLY: its seed hashes the sorted keys,
    # but the indices land on the gains in this order. So one ledger returned in two row
    # orders got one seed and two bounds, a FAIL and a PASS at the margin (measured on a
    # fixture: tests/unit/research/test_weather_fitness_row_order.py).
    for key in sorted(by_event):
        rows = by_event[key]
        # Every cell of an event is one pass and shares its predicted_at.
        if rows[0].predicted_at < registered:
            pre_registration += 1
        elif any(r.mid_yes is None for r in rows if not r.is_rest):
            unquoted += 1
        else:
            events.append((key, rows))
    return events, pre_registration, unquoted


#: The family's identity θ: weight 1 on the incumbent's logit, 0 on the market's. It is a
#: member of ``FAMILY_THETAS_V1`` (the grid point w = 0, s = 1); :func:`_incumbent_brier`
#: checks that at every call.
_IDENTITY_THETA = (1.0, 0.0)


class IdentityThetaError(RuntimeError):
    """The committed family has no identity θ (1, 0), so the incumbent cannot be scored as
    the family's identity (ADR-026 amendment 2026-10-08). Never a ValueError, so no
    per-θ handler swallows it: the round fails loudly instead."""


def _cells(rows: list[FitnessRow]) -> list[Any]:
    """One event's cells, as every scorer here hands them to ``predict_event``: the
    incumbent's P(YES), the market's mid, and whether the cell is the rest cell."""
    from sibyl.research import weather_predictor as wp

    return [wp.Cell(r.p_yes, r.mid_yes, r.is_rest) for r in rows]


def _incumbent_brier(rows: list[FitnessRow]) -> float:
    """The incumbent's event Brier in the round's paired inputs: the incumbent AS THE
    FAMILY'S IDENTITY θ PREDICTS IT (ADR-026 amendment 2026-10-08, #2498).

    ``predict_event`` clips every input to [EPS, 1 − EPS] and renormalizes the priced
    cells to the mass the rest cell leaves, so the identity departed from the raw
    incumbent wherever its p < EPS (and, on an over-committed pass, by 1/S). Its tiny
    gains had an se above ``ZERO_SE_TOL``, so it entered G2's studentized max-stat, where
    one or two net-negative ones put crit at inf. Scored through the identity itself, the
    incumbent IS the identity: its gains are exactly 0 and G2 excludes it as zero-se, as
    designed. Only the same function gives the exact 0 (sigmoid(logit(x)) is not x
    bitwise). The rest cell keeps the incumbent's mass, unclipped; every θ's predictions,
    and the baseline challenger's own round score, are untouched. Raises
    :class:`IdentityThetaError` if the committed family lost its identity θ, and
    ``predict_event``'s errors for an event it cannot transform (see
    :func:`score_family_round`)."""
    from sibyl.research import weather_predictor as wp

    if _IDENTITY_THETA not in wp.FAMILY_THETAS_V1:
        raise IdentityThetaError(
            f"the committed family has no identity θ {_IDENTITY_THETA}: the incumbent "
            "cannot be scored as the family's identity"
        )
    q = wp.predict_event(wp.canonical_predictor(*_IDENTITY_THETA), _cells(rows))
    return _brier([(x, r.label) for x, r in zip(q, rows, strict=True)])


def _paired_entry(
    predictor: Any, key: str, rows: list[FitnessRow]
) -> tuple[list[Any], list[float], list[Any]]:
    """One event's paired record ``[event, baseline Brier, challenger Brier, cells]``,
    with θ's cell probabilities and the cells. The baseline is the incumbent as the
    family's identity scores it (:func:`_incumbent_brier`). R2b leaves exactly one YES
    cell per event, so the cell count is all a climatology floor needs to score a
    constant forecast on these same events (RSI PR-3b). Raises ``PredictorOutputError``
    as ``predict_event`` does. The challenger's round, the family matrix and the live
    gate all build their rows here."""
    from sibyl.research import weather_predictor as wp

    cells = _cells(rows)
    p = wp.predict_event(predictor, cells)
    entry = [
        key,
        _incumbent_brier(rows),
        _brier([(q, r.label) for q, r in zip(p, rows, strict=True)]),
        len(rows),
    ]
    return entry, p, cells


def score_family_round(
    *,
    predictors: Mapping[str, Any],
    registered_at: str,
    as_of: str,
    window_days: int = 30,
    db: _DbLike | None = None,
) -> dict[str, Any] | str:
    """The round's family matrix (RSI PR-3b, FOLD 6), or why there is none.

    ONE population load, and every θ of ``predictors`` (digest -> predictor: every
    family registry row the committed list can reproduce, retired ones included, since
    the family is a deterministic transform of recorded inputs) predicted on the same
    events. Those are the events a challenger registered at ``registered_at`` is scored
    on (:func:`_challenger_events`): the round script passes the LATEST registration on
    the roster, so every event is forward of every roster θ. Each row is built by
    :func:`_paired_entry`, the function a challenger's own ``paired`` record is built
    by, so a θ's row equals its record whenever their event sets agree. When they do not
    (a θ registered earlier sees more events), the gate falls back to Bonferroni for it.

    A predictor whose digest does not reproduce, or that fails on an event, gets no row:
    the matrix then covers fewer than K θ, and the gate falls back too (fail-closed).
    Returns ``{"events": [[key, b_base, n_cells], ...], "b_ch": {digest: [b, ...]}}``,
    ``b_base`` from :func:`_incumbent_brier`, as each record's.

    The events' ``b_base`` is computed outside the per-θ handler, so an event the
    identity cannot transform (``predict_event`` raising, e.g. ``EventShapeError`` for an
    event with no priced cell) RAISES here, named. The round script catches it
    (``scripts/tournament_round.py``, the family-matrix step): no matrix is recorded, and
    G2 falls back to Bonferroni over K, the fail-closed direction. No real event reaches
    it: the loader's guards and :func:`_challenger_events` block every raise path
    (measured on 96 of 96 event variants across 45 windows, 2026-10-08).
    """
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import _parse_utc

    registered = _parse_utc(registered_at)
    if registered is None:
        return f"no registration time: registered_at={registered_at!r}"
    loaded = _round_population(as_of, window_days, db)
    if isinstance(loaded, str):
        return loaded
    pop, window, _ = loaded
    events, _, _ = _challenger_events(pop, registered)
    if len(events) < 2:
        return f"{window} n_events={len(events)} (insufficient)"
    b_ch: dict[str, list[float]] = {}
    for digest, predictor in sorted(predictors.items()):
        try:
            if wp.predictor_digest(predictor) != digest:
                logger.error("family matrix: %s does not reproduce its digest", digest[:16])
                continue
            b_ch[digest] = [_paired_entry(predictor, key, rows)[0][2] for key, rows in events]
        except (wp.PredictorOutputError, ValueError) as exc:
            logger.error("family matrix: %s has no row: %s", digest[:16], exc)
    return {
        "events": [[key, _incumbent_brier(rows), len(rows)] for key, rows in events],
        "b_ch": b_ch,
    }


def score_round_for_weather_challenger(
    *,
    challenger_name: str,
    predictor: Any,
    predictor_digest: str | None,
    registered_at: str | None,
    as_of: str,
    window_days: int = 30,
    cohort_label: str = "",
    db: _DbLike | None = None,
) -> RoundResult:
    """One round for a registered executable challenger (RSI PR-4).

    The same population the baseline is scored on, the same event rule, and the
    baseline's own Brier on exactly the events the challenger scored (``paired``).
    Refused, ``ic=None``, before any row is read, if the running code no longer
    reproduces the registered digest: a round must never score a model other than the
    registered one under its name. Two filters depend only on the cohort's records
    and apply to every challenger alike. Events predicted before ``registered_at`` are
    dropped, because they are not forward of θ. So are events with a PRICED cell that
    has no quote, because the family needs a mid there and the incumbent's price is
    never substituted for one. Each is counted in the notes.

    UNREGISTERED entries are not scored (RSI PR-4 r2). An entry with no family registry
    row for its digest (a hand-edited or pre-door state file) never went through
    :func:`~sibyl.research.weather_predictor.register_weather_challenger`, so it is
    outside the budget and the trial count. It is refused before any ledger row is
    read, as an unscored round: no judgement, never a FAIL. So is an entry whose row
    cannot be read.
    """
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import RoundResult, _parse_utc

    def _unscored(note: str) -> RoundResult:
        return RoundResult(
            challenger_name=challenger_name,
            round_at=as_of,
            ic=None,
            n_observations=0,
            n_tickers=0,
            cohort_label=cohort_label,
            notes=note,
        )

    try:
        digest = wp.predictor_digest(predictor)
    except wp.PredictorOutputError as exc:
        return _unscored(f"FAIL-CLOSED predictor output: {exc}")
    except ValueError as exc:
        return _unscored(f"FAIL-CLOSED predictor spec: {exc}")
    if digest != predictor_digest:
        return _unscored(
            f"FAIL-CLOSED predictor digest mismatch: registered {predictor_digest!r}, the "
            f"running code computes {digest!r} (θ or the family implementation changed)"
        )
    registered = _parse_utc(registered_at)
    if registered is None:
        return _unscored(f"FAIL-CLOSED no registration time: registered_at={registered_at!r}")
    # ONE read (RSI PR-4 r3). Any failure to build or read the registry, a driver
    # error such as psycopg2's OperationalError (not an OSError) included, is
    # "unreadable": no evidence, and never the round's crash. Only a readable
    # registry without the row is "unregistered". KeyboardInterrupt and SystemExit
    # are not Exceptions and propagate.
    try:
        family = wp._family_rows(wp.scoring_registry())
    except Exception as exc:  # noqa: BLE001 — an unreadable registry is no evidence either
        return _unscored(f"FAIL-CLOSED registry unreadable: {type(exc).__name__}: {exc}")
    problem = wp.family_row_problem(family, challenger_name, digest)
    if problem is not None:
        return _unscored(f"UNREGISTERED (not scored): {problem}")
    if family[challenger_name].status == "deprecated":
        # Retired (RSI PR-5). A deactivation retires the row BEFORE it deactivates
        # the entry, so an entry can be active with its row retired if the state save
        # failed in between. A retired θ is never evidence again.
        return _unscored(f"RETIRED (not scored): {challenger_name!r} was retired")

    loaded = _round_population(as_of, window_days, db)
    if isinstance(loaded, str):
        return _unscored(loaded)
    pop, window, excluded = loaded

    events, pre_registration, unquoted = _challenger_events(pop, registered)

    head = (
        f"label=venue_determination scored={challenger_name} predictor={digest[:16]} "
        f"family={wp.FAMILY_TAG} {window} registered_at={registered_at}"
    )
    counts = f"n_events_pre_registration={pre_registration} events_unquoted={unquoted}"
    if len(events) < 2:
        return _unscored(
            f"{head} n_events={len(events)} (insufficient) {counts} {excluded}".rstrip()
        )

    paired: list[list[Any]] = []
    probs: list[float] = []
    contracts: list[str] = []
    rest_cells = clipped = 0
    for key, rows in events:
        try:
            entry, p, cells = _paired_entry(predictor, key, rows)
        except wp.PredictorOutputError as exc:
            return _unscored(f"FAIL-CLOSED predictor output: {exc}")
        paired.append(entry)
        probs.extend(p)
        contracts.extend(r.contract_id for r in rows)
        rest_cells += sum(1 for c in cells if c.is_rest)
        clipped += wp.clipped_inputs(cells)

    n_events = len(events)
    brier = sum(e[2] for e in paired) / n_events
    baseline_brier = sum(e[1] for e in paired) / n_events
    n_legs = len(probs)
    mean_p = sum(probs) / n_legs
    pred_std = math.sqrt(sum((q - mean_p) ** 2 for q in probs) / n_legs)
    universe = sorted(set(contracts))
    notes = (
        f"{head} n_events={n_events} n_legs={n_legs} brier={brier:.4f} "
        f"paired_baseline_brier={baseline_brier:.4f} {counts} "
        f"rest_cells_at_incumbent={rest_cells} clipped_inputs={clipped} "
        f"unfinalized_labels={pop.unfinalized_labels} pred_std={pred_std:.4f} {excluded}"
    ).rstrip()
    logger.info("weather challenger round: %s as_of=%s %s", challenger_name, as_of, notes)
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=1.0 - brier,
        n_observations=n_events,
        n_tickers=len(universe),
        cohort_label=cohort_label,
        notes=notes,
        pred_std=pred_std,
        pred_distinct_frac=len({round(q, 3) for q in probs}) / n_legs,
        universe_hash=hashlib.sha256("\n".join(universe).encode()).hexdigest()[:16],
        predictor_digest=digest,
        paired={"baseline_brier": baseline_brier, "events": paired},
    )
