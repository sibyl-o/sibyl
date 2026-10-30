"""The crypto decision view for the hunt harness (crypto hunt plan step 3: §1, §8 A3/A4/A6/A8).

It turns the crypto backfill store's rows (``sibyl.research.crypto_backfill``: ``markets/``
rows in ``MARKET_SCHEMA``'s columns plus the packet builder's ``cluster_key``, ``candles/``
rows in ``CANDLE_SCHEMA``'s) into the harness's :class:`sibyl.research.hunt.Book` and
outcomes, the analogue of :func:`sibyl.research.hunt_weather.build_view`, and writes them as
the three JSONL files ``scripts/hunt/run_spec.py`` loads (:func:`write_view`). Pure: no I/O
in :func:`build_view`, no clock, no database, no venue.

* **The rule regime (FIRST, tau rulings 2026-10-29, pre-registered before any TRAIN look).**
  An event closing before :data:`CRYPTO_RULE_REGIME_START` (2025-05-09 00:00 ET, the
  first full day after Amendment 2's effective date, 2025-05-08, derived from Amendment 1's
  stated convention: a plain 60 s average from then on; before it, a 300 s window and/or a
  trimmed mean, the CFTC filings quoted on that constant) is dropped, counted
  ``dropped_event:rule_regime_pre_2025_05_09``. Then, with
  ``build_view(check_rules_text=True)`` (TRAIN and the holdout; FORWARD passes False: its
  rows carry no rules text, #2755), every market of the event is classified by ITS OWN
  rules text (:func:`rules_text_class`: PLAIN = a pinned
  ``hunt_crypto_terms.RULES_TEMPLATE_SHA256`` template, OLD = an
  :data:`OLD_REGIME_MARKERS` phrase, else UNRECOGNISED): all PLAIN keeps it, any
  UNRECOGNISED refuses (``RULE_TEXT_UNRECOGNISED``), else it is dropped, counted
  ``dropped_event:rule_text_old_regime``. Both run before the selection stamp, once per
  event. A prior's ANCHOR role is filtered by neither (only its YES rung's value is read).
* **Selection provenance (the store must be outcome-blind).** The store's writer
  (``crypto_backfill``) decides which rungs get candles; its old rule picked them from THIS
  event's own settlement (an un-pulled rung near the money then reads as a quiet minute and
  a decision's ticker list encodes the outcome). So every event's market rows must carry the
  outcome-blind writer's stamp, ONE value per event (:data:`STAMP_KEYS`):
  ``selection_version == 2`` and ``selection_rule`` in :data:`ACCEPTED_RULES`
  (``prior_anchor_band``: ±``rungs_band`` ladder positions around the rung containing the
  writer's anchor; ``all_rungs``: the full ladder). Anything else (no stamp column at all,
  null, 1, ``outcome_selected_v1``) drops the event, counted
  ``dropped_event:selection_not_outcome_blind``, before any other check but the rule
  regime's; rows of one event
  that disagree are ``selection_mixed``. For ``prior_anchor_band`` the writer's anchor must
  be the view's: ``anchor_source == "prior_expiration_value"`` (a YES-rung midpoint is not
  the settlement print), ``anchor_event`` the prior the view found, ``anchor_value`` the
  view's anchor (as a Decimal), ``anchor_public_ts`` the prior YES rung's ``settlement_ts``
  (as an instant) and ``rungs_band == k_bands``; each mismatch drops and counts.
  ``anchor_public_ts`` keeps the writer's name but is the prior YES rung's venue
  ``settlement_ts`` string, verbatim: an AUDIT field only, cross-checked here and never used
  as a public time. The hunt's anchor public time is the prior's ``close_time`` +
  :data:`ANCHOR_PUBLIC_LAG_S` (900 s; see Decisions). Every
  in-population rung must have ``candles_pulled`` True (``candles_not_pulled``), and for
  ``prior_anchor_band`` the pulled set must BE the population (``pulled_set_mismatch``).
  For ``all_rungs`` the writer's anchor fields are not read (no anchor steered its pull).
* **Population (v1: hourlies only, §8 A6).** An event is in the view only when its venue
  ``close_time - open_time`` is exactly one hour (the 17:00 daily and the weekly are
  excluded and counted). Its rungs are chosen from the PRIOR event's settlement only
  (§8 A4): the same-series event, an hourly OR the 17:00 ET daily (never a weekly), whose
  ``close_time`` is this event's ``open_time`` (so the 18:00 ET hourly is anchored on the
  17:00 daily; none, or several: the event is dropped and counted; never anchored 24 h
  back, whose close is not this open). The anchor is the prior's ``expiration_value`` read
  from its ONE YES rung (old archive rows carry it on the YES rung only, ``''`` elsewhere);
  zero or several YES rungs, or an unparsable value, drop the event (fail closed). The rungs
  kept are ``k_bands`` LADDER POSITIONS on each side of the rung containing the anchor
  (:func:`population`, the writer's ``select_band`` order: by lower bound, a ``less`` tail by
  its cap; a tail is in only when within ``k_bands`` positions); an anchor in no rung drops
  the event. Strikes and ``close_time`` are the venue market object's own fields, never
  parsed from the ticker. :func:`population` receives this event's strike GEOMETRY only
  (:class:`Rung` has no result or settlement field), so this event's outcome cannot move its
  population.
* **Decisions.** One per (event, grid instant): ``T`` a multiple of ``cadence_s`` on the
  UTC epoch with ``open < T < close``, at ``decision_ts = features_as_of = T``, listing the
  in-population rungs that have a candle ending at ``T``. The prior's anchor is public at
  the prior's ``close_time`` + :data:`ANCHOR_PUBLIC_LAG_S` (900 s; tau ruling 2026-10-28,
  B2: ONE fixed rule for TRAIN and FORWARD, which captures no settlement instant): instants
  strictly before it are dropped (``dropped_before_anchor_public``), an instant AT it is
  kept. Where the prior's rows carry its real ``settlement_ts`` (TRAIN) and it is LATER
  than that public time, the whole event is dropped (``dropped_event:anchor_settled_late``:
  a partial drop would make the TRAIN and FORWARD populations differ); where they carry
  none (FORWARD) the fixed rule alone applies.
  ``features = {"ttc_h": {ticker: hours to close}, "series", "et_date" (the venue close's
  Kalshi ET day), "close_ts"}``. The cluster is the event's ``cluster_key`` as the packet
  builder stamps it on its market rows (a row without one refuses), as weather's.
* **Candles.** A candle with ``end_period_ts = T`` covers ``(T - 60, T]``; the grid row at
  ``T`` is the candle ending at ``T``, its ``yes_bid_close_dollars`` / ``yes_ask_close_dollars``
  in exact cents (``crypto_backfill.dollars_to_cents_exact``). A quote whose read
  ``*_dollars`` value is not a whole cent (:func:`is_subpenny`) is dropped (that quote is
  no row) and counted ``subpenny_quote`` (tau ruling 2026-10-28, B3), inside
  :func:`build_view`'s candle loop after the population filter and after the duplicate /
  conflict check: the count is exactly the in-population, distinct candles dropped as
  sub-cent (an identical duplicate counts ``duplicate_candle``; an out-of-population one
  ``candles_out_of_population``); a malformed value still refuses. The candle ending at or after
  ``close_time`` is EXCLUDED (it overlaps the venue's 60 s settlement average) and counted.
  A missing minute is no row (counted ``missing_grid_quote``), never forward-filled; the
  book holds only the snapshots its decisions list. A placeholder side (``has_bid`` /
  ``has_ask`` false, ``crypto_backfill`` PLACEHOLDERS) is ``None``, never 0 or 100: the
  sandbox's ``two_sided`` and the census then see it as absent (§8 A8; the harness already
  refuses an ask outside (0, 100) at the fill).
* **The fill is the harness's** trigger-quote fill (``hunt.DECISION_TIME_SHAPES["crypto"]``
  is weather's shape: size 1, ``size_unverified``).
* **One exposure unit per event** (CLAUDE.md's crypto partition rule; §8 A3). The brackets of
  one event are a mutually exclusive partition, so a spec declares ``trade_rule.pick_one``
  (``hunt.PICK_ONE_MODES``) and :func:`exposure_rule` wraps the bound rule: per decision it
  keeps ONE of the rule's trades (the fillable ones only: an ask in (0, 100) at the trigger
  quote, the harness's own no-ask test), by the mode, ties to the lowest ticker; and it lets
  at most one trade per event over the whole event (the first decision that yields a
  fillable trade wins). ``hunt.rule_fills`` (the ONE scoring path every hunt site uses:
  freeze's TRAIN checks, controls (a)/(b), VALIDATE, FORWARD, the readiness census; tau
  ruling 2026-10-28, B1) applies it for every domain in ``hunt.EXPOSURE_SCORING_DOMAINS``,
  reading each decision's event off its id (:func:`book_event_of`), and refuses
  ``PARTITION_EXPOSURE`` if two fills ever land on one event (:func:`one_fill_per_event`);
  :func:`run_rule` is that path on a view. The catalog rules, the statistic and
  ``hunt.run_rule`` are untouched: the adapter lives here.
* **Outcomes.** ``venue_result`` ``yes`` / ``no`` -> ``YES`` / ``NO`` (``venue_determination``
  rows, ``domain='crypto'``); anything else is unsettled and counted.
  ``build_view(..., verdicts=None)`` is outcome-blind: it reads the PRIOR event's settled
  YES rung (public before every decision it keeps) and nothing of this event's outcome.
* **The holdout firewall (crypto plan step 1b, §9.2/§9.4).** :func:`load_holdout` is the
  ONLY code that opens the split's holdout store (``hunt_crypto_split.HOLDOUT_READERS``,
  pinned by a static test): it refuses before any holdout byte unless the ledger's committed
  validate charge names this window and the split's holdout range and the window record's
  manifest sha is the manifest's, re-hashes every listed file (a missing, changed or
  unlisted file refuses), and builds the book IN MEMORY through :func:`build_view`. Every
  other crypto reader calls :func:`assert_train_only` (TRAIN, or FORWARD for the forward
  family) on the paths and rows it reads.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from sibyl.civil import Basis, civil_day
from sibyl.research import hunt, hunt_clusters, hunt_weather
from sibyl.research import hunt_crypto_terms as hct
from sibyl.research.crypto_backfill import EVENTS_LOG_NAME, dollars_to_cents_exact, event_et_date
from sibyl.research.hunt_crypto_split import (
    ROUTE_FORWARD,
    ROUTE_HOLDOUT,
    ROUTE_TRAIN,
    CryptoSplit,
    CryptoSplitError,
    holdout_path_problem,
    load_crypto_split,
    parse_manifest,
)

Row = dict[str, Any]

DOMAIN = "crypto"
#: v1 population: an event whose venue close - open is exactly this (§8 A6).
HOURLY_S = 3600
#: A prior may also be the 17:00 ET daily (25 h; 24-26 h across a DST change), never longer.
DAILY_MAX_S = 26 * 3600
DAILY_CLOSE_ET_HOUR = 17
_ET = ZoneInfo("America/New_York")
#: The outcome-blind writer's selection stamp (``crypto_backfill`` STORED SELECTION
#: METADATA, one value per event on every ``markets/`` row): the contract with that writer.
#: ``anchor_public_ts`` is the prior YES rung's venue ``settlement_ts`` string, verbatim (an
#: audit field only); the hunt's anchor public time is close + :data:`ANCHOR_PUBLIC_LAG_S`.
STAMP_KEYS = ("selection_rule", "selection_version", "rungs_band", "anchor_event",
              "anchor_value", "anchor_source", "anchor_public_ts")  # fmt: skip
SELECTION_VERSION = 2
RULE_PRIOR_BAND = "prior_anchor_band"
RULE_ALL = "all_rungs"
ACCEPTED_RULES = frozenset({RULE_PRIOR_BAND, RULE_ALL})
ANCHOR_SOURCE_SETTLEMENT = "prior_expiration_value"
_TYPE_RANK = {"less": 0, "between": 1, "greater": 2}
#: The proposed grid (v4's 5-minute grid, plan §1).
CADENCE_S_DEFAULT = 300
#: One-minute candles: ``end_period_ts = T`` covers (T - 60, T].
CANDLE_PERIOD_S = 60
#: The refusal code of a second trade on one event (one exposure unit per event).
PARTITION_EXPOSURE = "PARTITION_EXPOSURE"
#: The prior anchor is public at the prior event's ``close_time`` + this (tau ruling
#: 2026-10-28, B2): ONE fixed rule for TRAIN and FORWARD (FORWARD captures no venue
#: settlement instant). A TRAIN event whose prior really settled later is dropped whole
#: (``anchor_settled_late``), so the two populations are the same rule.
ANCHOR_PUBLIC_LAG_S = 900
#: The census key of a quote dropped for a sub-cent ``*_dollars`` value (tau ruling
#: 2026-10-28, B3): that quote is no row; the view is still built.
SUBPENNY_QUOTE = "subpenny_quote"
#: The crypto rule regime's start (tau ruling 2026-10-29, pre-registered before any TRAIN
#: look): an event whose venue ``close_time`` is before this instant was listed under an
#: older settlement rule and is dropped (``dropped_event:rule_regime_pre_2025_05_09``). The
#: venue's CFTC filings (local copies read 2026-10-29; quotes verbatim, whitespace
#: collapsed):
#:
#: * certification, 2024-03-14 (BTC and ETH), Appendix A "Underlying", page 7 of 8: "...
#:   according to a simple average of the CF Bitcoin Real-Time Index ("BRTI") for the five
#:   minutes (300 seconds) prior to <time>, excluding the highest and lowest 20% of values."
#:   https://assets.kalshi.com/regulatory/product-certifications/BTC.pdf and
#:   https://assets.kalshi.com/regulatory/product-certifications/ETH.pdf
#:   (local copies sha256 f49ea9f1... / f71c22bd...).
#: * Amendment 1, letter 2024-11-12 (BTC), page 1 of 8: "The Underlying has been modified to
#:   include only the 60 seconds of prices prior to <time>, rather than 300 seconds." and
#:   "These changes will take effect 10 business days after certification, November 27th.";
#:   Appendix A page 7 of 8: "... for the minute (60 seconds) prior to <time>, excluding the
#:   highest and lowest 20% of values."
#:   https://kalshi-public-docs.s3.amazonaws.com/regulatory/notices/BTC%20Amendment%20for%20posting.pdf
#:   https://kalshi-public-docs.s3.amazonaws.com/regulatory/notices/ETH%20Amendment%20for%20posting.pdf
#: * Amendment 2, letter 2025-04-23, posted 2025-04-28 (BTC; ETH identical), page 1 of 8:
#:   "Clarifying the Underlying has been modified to include only the 60 seconds of prices
#:   prior to <time>, rather than the 60 seconds excluding the top and bottom 20% of
#:   values."; Appendix A page 7 of 8: "... for the minute (60 seconds) prior to <time>."
#:   https://kalshi-public-docs.s3.amazonaws.com/regulatory/notices/BTC%20Amendment%202%20for%20posting.pdf
#:   https://kalshi-public-docs.s3.amazonaws.com/regulatory/notices/ETH%20Amendment%202%20for%20posting.pdf
#: * The current contract terms, page 1 of 2 (https://assets.kalshi.com/contract_terms/BTC.pdf,
#:   https://assets.kalshi.com/contract_terms/ETH.pdf):
#:   "... for the minute (60 seconds) prior to <time>." and "If no data is available on the
#:   Expiration Date at the Expiration Time, then the market resolves to No."
#:
#: The boundary (tau ruling 2026-10-29, fold 2): Amendment 2's letter (2025-04-23) states no
#: effective date. Amendment 1, the same CFTC 40.6 filing type, states its convention
#: (notice_BTC_Amend1_2024-11-12.txt lines 17-18): "These changes will take effect 10
#: business days after certification, November 27th." Counting weekdays after the
#: 2024-11-12 letter (no federal holiday in range): 11-13, 11-14, 11-15, 11-18, 11-19, 11-20,
#: 11-21, 11-22, 11-25, 11-26 is the 10th and 11-27 the 11th, so the venue's convention lands
#: on the 11th weekday. Applied to Amendment 2's 2025-04-23 letter: 04-24, 04-25, 04-28,
#: 04-29, 04-30, 05-01, 05-02, 05-05, 05-06, 05-07 (10th), 05-08 (11th), so effective
#: 2025-05-08 at an unknown time of day; the boundary is the first full day after it,
#: 2025-05-09 00:00 ET (04:00Z, EDT). Amendment 2's posting day (2025-04-28, the fold-1
#: boundary) is history, not the bound. The date is the pre-registered SCOPE; the per-event
#: rules-text check (:func:`event_rules_class`) is the reality contact.
CRYPTO_RULE_REGIME_START = datetime(2025, 5, 9, 0, 0, tzinfo=_ET)
RULE_REGIME_PRE = "rule_regime_pre_2025_05_09"
RULE_TEXT_OLD = "rule_text_old_regime"
#: The rules-text classes of one market (:func:`rules_text_class`).
RULES_PLAIN = "plain"
RULES_OLD = "old"
RULES_UNRECOGNISED = "unrecognised"
#: The OLD-regime SEMANTIC markers, frozen (tau ruling 2026-10-29): phrases, never whole
#: sentence templates, matched against a market's whitespace-normalized, case-folded
#: ``rules_primary`` + ``rules_secondary``. Each is quoted verbatim from a filing (the URLs
#: are on :data:`CRYPTO_RULE_REGIME_START`):
#:
#: * "excluding the highest and lowest 20%": the certification (2024-03-14), Appendix A
#:   page 7 of 8, and Amendment 1 (2024-11-12), Appendix A page 7 of 8 ("... excluding the
#:   highest and lowest 20% of values.");
#: * "excluding the top and bottom 20%": Amendment 2's letter (2025-04-23), page 1 of 8
#:   ("... rather than the 60 seconds excluding the top and bottom 20% of values.");
#: * "five minutes (300 seconds)": the certification, Appendix A page 7 of 8 ("... for the
#:   five minutes (300 seconds) prior to <time> ...");
#: * "300 seconds": Amendment 1's letter, page 1 of 8 ("... rather than 300 seconds.").
#:
#: None matches the current plain text (``test_hunt_crypto_rule_regime`` checks every
#: pinned plain shape). Each is matched WORD-ANCHORED (tau ruling 2026-10-29, fold 2): no
#: word character directly before or after it, so "1300 seconds" is not "300 seconds".
OLD_REGIME_MARKERS: tuple[str, ...] = (
    "excluding the highest and lowest 20%",
    "excluding the top and bottom 20%",
    "five minutes (300 seconds)",
    "300 seconds",
)
_SIDES = {"yes": "YES", "no": "NO"}
#: The repo root: the split's relative roots live under it by default (gmk's checkout).
REPO_ROOT = Path(__file__).resolve().parents[3]
_STRIKES = {"between": ("floor_strike", "cap_strike"), "less": ("cap_strike",),
            "greater": ("floor_strike",)}  # fmt: skip


@dataclass
class CryptoView:
    book: hunt.Book
    outcomes: dict[str, str]
    census: dict[str, int] = field(default_factory=dict)
    #: ticker -> event_ticker for every listed market (the exposure unit).
    event_of: dict[str, str] = field(default_factory=dict)
    #: ticker -> its ladder offset from its event's anchor rung (:func:`population_offsets`),
    #: for every in-population ticker of every KEPT event: the crypto structure the TRAIN
    #: packet's facts roll up by (tau 2026-10-29).
    offset_of: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Rung:
    """One rung's strike geometry from its venue fields: no result, no settlement."""

    ticker: str
    strike_type: str
    floor: Decimal | None
    cap: Decimal | None


@dataclass(frozen=True)
class Anchor:
    """The prior event's settlement: its scalar and when it was published."""

    value: Decimal
    #: The prior YES rung's ``settlement_ts``; None where the rows carry none (a FORWARD
    #: source): the fixed rule (:data:`ANCHOR_PUBLIC_LAG_S`) alone then applies.
    settled_at: datetime | None


@dataclass(frozen=True)
class _Event:
    event: str
    series: str
    open_ts: datetime
    close_ts: datetime
    cluster: str
    rungs: tuple[Rung, ...]
    markets: tuple[Mapping[str, Any], ...]


def check_spec(spec: Mapping[str, Any]) -> None:
    """SpecRefused unless the spec is crypto's canonical decision_time, fill and pick_one."""
    if spec.get("domain") != DOMAIN:
        raise hunt.SpecRefused(f"domain {spec.get('domain')!r} is not crypto")
    problems = hunt.decision_time_problems(spec)
    if problems:
        raise hunt.SpecRefused("; ".join(problems))


def _ts(raw: Any, what: str) -> datetime:
    if isinstance(raw, datetime):
        t = raw
    else:
        try:
            t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            raise hunt.SpecRefused(f"{what} {raw!r} is not an ISO timestamp") from None
    if t.tzinfo is None:
        raise hunt.SpecRefused(f"{what} {raw!r} has no zone")
    return t


def _dec(raw: Any) -> Decimal | None:
    """A finite decimal from a venue string, else None (``''``, None, junk)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _count(census: dict[str, int], key: str, n: int = 1) -> None:
    census[key] = census.get(key, 0) + n


def _rung(m: Mapping[str, Any]) -> Rung:
    ticker, st = str(m["ticker"]), m.get("strike_type")
    if st not in _STRIKES:
        raise hunt.SpecRefused(f"{ticker}: unknown strike_type {st!r}")
    bounds = {k: _dec(m.get(k)) for k in ("floor_strike", "cap_strike")}
    for k in _STRIKES[st]:
        if bounds[k] is None:
            raise hunt.SpecRefused(f"{ticker}: {st} rung has no numeric {k}: {m.get(k)!r}")
    return Rung(ticker, st, bounds["floor_strike"] if st != "less" else None,
                bounds["cap_strike"] if st != "greater" else None)  # fmt: skip


def _events(markets: Iterable[Mapping[str, Any]]) -> dict[str, _Event]:
    """Group the market rows by event; each event's series, open, close and cluster_key
    must be one value, and each ticker in one event, else the rows refuse."""
    rows: dict[str, list[Mapping[str, Any]]] = {}
    event_of: dict[str, str] = {}
    for m in markets:
        ticker, event = str(m["ticker"]), str(m["event_ticker"])
        if event_of.setdefault(ticker, event) != event:
            raise hunt.SpecRefused(
                f"ticker {ticker} is in two events ({event_of[ticker]}, {event})"
            )
        rows.setdefault(event, []).append(m)
    out: dict[str, _Event] = {}
    for event, ms in rows.items():
        ms = sorted(ms, key=lambda m: str(m["ticker"]))
        if len({str(m["ticker"]) for m in ms}) != len(ms):
            raise hunt.SpecRefused(f"event {event} lists a ticker twice")
        one: dict[str, Any] = {}
        for key in ("series", "open_time", "close_time", "cluster_key"):
            vals = {m.get(key) for m in ms}
            if len(vals) != 1:
                raise hunt.SpecRefused(
                    f"event {event} has several {key} values: {sorted(map(str, vals))}"
                )
            one[key] = vals.pop()
        cluster = one["cluster_key"]
        if not isinstance(cluster, str) or not cluster:
            raise hunt.SpecRefused(f"event {event} has no cluster_key: {cluster!r}")
        open_ts = _ts(one["open_time"], f"{event} open_time")
        close_ts = _ts(one["close_time"], f"{event} close_time")
        if not open_ts < close_ts:
            raise hunt.SpecRefused(f"event {event} does not open before its close")
        out[event] = _Event(event, str(one["series"]), open_ts, close_ts, cluster,
                            tuple(_rung(m) for m in ms), tuple(ms))  # fmt: skip
    return out


def prior_anchor(prior_markets: Sequence[Mapping[str, Any]]) -> Anchor | str:
    """The prior event's anchor from its ONE YES rung (``expiration_value`` and, when the
    rows carry one, ``settlement_ts``), or the reason it has none: ``anchor_yes_not_one``
    (zero or several YES rungs) or ``anchor_unparsable`` (no parsable value, or a
    ``settlement_ts`` present but not an instant). An absent ``settlement_ts`` (None or
    ``''``) is ``settled_at`` None. Never read from any other rung."""
    yes = [m for m in prior_markets if str(m.get("result") or "").strip().lower() == "yes"]
    if len(yes) != 1:
        return "anchor_yes_not_one"
    value = _dec(yes[0].get("expiration_value"))
    if value is None:
        return "anchor_unparsable"
    raw = yes[0].get("settlement_ts")
    if raw is None or raw == "":
        return Anchor(value, None)
    try:
        settled = _ts(raw, "settlement_ts")
    except hunt.SpecRefused:
        return "anchor_unparsable"
    return Anchor(value, settled)


def anchor_public_at(prior_close: datetime) -> datetime:
    """When the prior's anchor is public, for TRAIN and FORWARD alike: its close +
    :data:`ANCHOR_PUBLIC_LAG_S`."""
    return prior_close + timedelta(seconds=ANCHOR_PUBLIC_LAG_S)


def anchor_settled_late(anchor: Anchor, prior_close: datetime) -> bool:
    """The prior REALLY settled after :func:`anchor_public_at` (its ``settlement_ts`` is
    strictly later): the fixed rule would read a value not yet public, so the whole event is
    dropped. False where no ``settlement_ts`` is known (the fixed rule alone applies)."""
    return anchor.settled_at is not None and anchor.settled_at > anchor_public_at(prior_close)


def before_anchor_public(t: datetime, prior_close: datetime) -> bool:
    """A decision at ``t`` precedes the anchor's public time (dropped): ``t`` strictly
    before :func:`anchor_public_at`; a decision AT it is kept."""
    return t < anchor_public_at(prior_close)


def _contains(r: Rung, v: Decimal) -> bool:
    """``between`` ``floor <= v <= cap``; ``less`` ``v < cap``; ``greater`` ``v > floor``."""
    if r.strike_type == "between":
        return r.floor is not None and r.cap is not None and r.floor <= v <= r.cap
    if r.strike_type == "less":
        return r.cap is not None and v < r.cap
    return r.floor is not None and v > r.floor


def _ladder(rungs: Sequence[Rung]) -> list[Rung]:
    """The rungs by strike position: lower bound (a ``less`` tail by its cap, first among
    equals), then ticker: ``crypto_backfill.strike_order``'s order."""

    def key(r: Rung) -> tuple[Decimal, int, str]:
        bound = r.cap if r.strike_type == "less" else r.floor
        assert bound is not None  # _rung refuses a rung without its bound
        return (bound, _TYPE_RANK[r.strike_type], r.ticker)

    return sorted(rungs, key=key)


def population_offsets(
    rungs: Sequence[Rung], anchor: Decimal, k_bands: int
) -> dict[str, int] | str:
    """:func:`population`'s slice, each ticker with its ladder offset from the anchor rung
    (``-k_bands .. +k_bands``; 0 the rung containing the anchor, the first in strike order
    when several do), or ``anchor_in_no_rung``. The ONE place the slice is taken, so the
    population and the offsets cannot disagree."""
    order = _ladder(rungs)
    inside = [i for i, r in enumerate(order) if _contains(r, anchor)]
    if not inside:
        return "anchor_in_no_rung"
    at = inside[0]
    lo = max(0, at - k_bands)
    return {r.ticker: i - at for i, r in enumerate(order[lo : at + k_bands + 1], start=lo)}


def population(rungs: Sequence[Rung], anchor: Decimal, k_bands: int) -> frozenset[str] | str:
    """The tickers in population: the rung containing the anchor (the first in strike order
    when several do) and the ``k_bands`` rungs on each side of it in ladder order (a tail
    only when within ``k_bands`` positions), or ``anchor_in_no_rung``. A function of the
    strike geometry and the PRIOR event's anchor only (:func:`population_offsets`' keys)."""
    got = population_offsets(rungs, anchor, k_bands)
    return got if isinstance(got, str) else frozenset(got)


def selection_stamp(markets: Sequence[Mapping[str, Any]]) -> dict[str, Any] | str:
    """The event's outcome-blind selection stamp (:data:`STAMP_KEYS`, one value per event),
    or why it has none: ``selection_mixed`` (its rows disagree) or
    ``selection_not_outcome_blind`` (no stamp, a legacy or unknown version or rule)."""
    out: dict[str, Any] = {}
    for key in STAMP_KEYS:
        vals = {(type(m.get(key)), m.get(key)) for m in markets}
        if len(vals) != 1:
            return "selection_mixed"
        out[key] = vals.pop()[1]
    version = out["selection_version"]
    if not (type(version) is int and version == SELECTION_VERSION):
        return "selection_not_outcome_blind"
    if out["selection_rule"] not in ACCEPTED_RULES:
        return "selection_not_outcome_blind"
    return out


def _writer_anchor_problem(stamp: Mapping[str, Any], prior: str, anchor: Anchor,
                           k_bands: int) -> str | None:  # fmt: skip
    """Why a ``prior_anchor_band`` stamp's anchor or band is not the view's, else None."""
    if stamp["anchor_source"] != ANCHOR_SOURCE_SETTLEMENT:
        return "anchor_source_not_settlement"
    if stamp["anchor_event"] != prior:
        return "anchor_event_mismatch"
    value = _dec(stamp["anchor_value"])
    if value is None or value != anchor.value:
        return "anchor_value_mismatch"
    try:
        public = _ts(stamp["anchor_public_ts"], "anchor_public_ts")
    except hunt.SpecRefused:
        return "anchor_public_ts_mismatch"
    if anchor.settled_at is None or public != anchor.settled_at:
        return "anchor_public_ts_mismatch"
    band = stamp["rungs_band"]
    if not (type(band) is int and band == k_bands):
        return "rungs_band_mismatch"
    return None


def _may_anchor(e: _Event) -> bool:
    """An hourly, or the 17:00 ET daily (at most :data:`DAILY_MAX_S`): never a weekly."""
    span = (e.close_ts - e.open_ts).total_seconds()
    if span == HOURLY_S:
        return True
    et = e.close_ts.astimezone(_ET)
    return span <= DAILY_MAX_S and (et.hour, et.minute, et.second) == (DAILY_CLOSE_ET_HOUR, 0, 0)


def _snapshot(c: Mapping[str, Any], ticker: str, at: datetime) -> hunt.Snapshot:
    sides: dict[str, int | None] = {}
    for side, flag in (("yes_bid", "has_bid"), ("yes_ask", "has_ask")):
        real = c.get(flag)
        if type(real) is not bool:
            raise hunt.SpecRefused(
                f"candle {ticker}@{at.isoformat()} {flag} {real!r} is not a bool"
            )
        try:
            sides[side] = dollars_to_cents_exact(c[f"{side}_close_dollars"]) if real else None
        except ValueError as exc:
            raise hunt.SpecRefused(f"candle {ticker}@{at.isoformat()} {side}: {exc}") from None
    return hunt.Snapshot(ticker, at, sides["yes_bid"], sides["yes_ask"])


#: The candle values the view converts to cents, each read only when its flag is True.
#: ``crypto_backfill.dollars_to_cents_exact``'s accepted form (a non-negative decimal).
_DOLLARS_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_QUOTE_VALUES = (("yes_bid_close_dollars", "has_bid"), ("yes_ask_close_dollars", "has_ask"))


def is_subpenny(c: Mapping[str, Any]) -> bool:
    """The quote carries a real side (its ``has_*`` flag exactly True) whose ``*_dollars``
    value is a well-formed dollar decimal that is not a whole cent (``'0.4550'``). BOTH
    sides are validated first: a malformed flag or real-side value anywhere in the candle
    means NOT subpenny, so the view refuses it rather than dropping it as sub-cent (review
    of #2743); a placeholder side's value is never read."""
    if any(type(c.get(flag)) is not bool for _, flag in _QUOTE_VALUES):
        return False  # a malformed flag: not a sub-cent drop (``_snapshot`` refuses it)
    raws = [c.get(key) for key, flag in _QUOTE_VALUES if c.get(flag) is True]
    good = [r for r in raws if isinstance(r, str) and _DOLLARS_RE.fullmatch(r) is not None]
    if len(good) != len(raws):
        return False  # a malformed real side: not a sub-cent drop (``_snapshot`` refuses it)
    for raw in good:
        cents = Decimal(raw) * 100
        if cents != cents.to_integral_value():
            return True
    return False


def _int(raw: Any, what: str, lo: int) -> int:
    if type(raw) is not int or raw < lo:
        raise hunt.SpecRefused(f"{what} {raw!r} is not an int >= {lo}")
    return raw


def _fold(text: Any) -> str:
    """Whitespace collapsed to one space, case-folded (``None`` is empty)."""
    return " ".join(str(text or "").split()).casefold()


#: One compiled, word-anchored pattern per :data:`OLD_REGIME_MARKERS` entry (folded).
_OLD_REGIME_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (m, re.compile(r"(?<!\w)" + re.escape(_fold(m)) + r"(?!\w)")) for m in OLD_REGIME_MARKERS
)


def old_regime_markers(market: Mapping[str, Any]) -> tuple[str, ...]:
    """The :data:`OLD_REGIME_MARKERS` found in the market object's ``rules_primary`` +
    ``rules_secondary`` (each folded, :func:`_fold`), word-anchored (no word character
    directly before or after the marker), in the constant's order."""
    text = _fold(f"{market.get('rules_primary') or ''} {market.get('rules_secondary') or ''}")
    return tuple(m for m, pat in _OLD_REGIME_PATTERNS if pat.search(text))


def rules_text_class(market: Mapping[str, Any], series: str, strike_type: str) -> str:
    """One venue market object's rules-text class: :data:`RULES_PLAIN` when its
    ``hunt_crypto_terms.template_sha256`` is pinned for ``(series, strike_type)``
    (``hunt_crypto_terms.RULES_TEMPLATE_SHA256``: the keep set), else :data:`RULES_OLD` when
    its text carries an :data:`OLD_REGIME_MARKERS` phrase, else :data:`RULES_UNRECOGNISED`."""
    if hct.template_sha256(market) in hct.RULES_TEMPLATE_SHA256.get((series, strike_type),
                                                                     frozenset()):  # fmt: skip
        return RULES_PLAIN
    return RULES_OLD if old_regime_markers(market) else RULES_UNRECOGNISED


def _rules_market(m: Mapping[str, Any]) -> Mapping[str, Any]:
    """The market row's venue object (``hunt_crypto_terms._market``: its ``raw_json``
    decoded, else the row itself), refused when ``raw_json`` is not a JSON object."""
    try:
        obj = hct._market(m)
    except ValueError:
        raise hunt.SpecRefused(f"RULE_TEXT_UNRECOGNISED: {m.get('ticker')}: raw_json is not"
                               " JSON") from None  # fmt: skip
    if not isinstance(obj, Mapping):
        raise hunt.SpecRefused(f"RULE_TEXT_UNRECOGNISED: {m.get('ticker')}: raw_json is not a"
                               " market object")  # fmt: skip
    return obj


def event_rules_class(series: str,
                      markets: Iterable[tuple[str, str, Mapping[str, Any]]]
                      ) -> tuple[str, str | None]:  # fmt: skip
    """An event's rules-text class from its ``(ticker, strike_type, market object)``
    triples, each market bound by ITS OWN text (:func:`rules_text_class`):
    :data:`RULES_UNRECOGNISED` when any market is (with ``"<ticker> template <sha12>"`` of
    the first by ticker), else :data:`RULES_OLD` when any market is OLD, else
    :data:`RULES_PLAIN`."""
    classes: list[str] = []
    for ticker, st, market in sorted(markets, key=lambda t: t[0]):
        c = rules_text_class(market, series, st)
        if c == RULES_UNRECOGNISED:
            return c, f"{ticker} template {hct.template_sha256(market)[:12]}"
        classes.append(c)
    return (RULES_OLD if RULES_OLD in classes else RULES_PLAIN), None


def _event_text_is_old(e: _Event) -> bool:
    """True: drop the event (``rule_text_old_regime``); False: keep it; refuses
    ``RULE_TEXT_UNRECOGNISED`` (a true data finding: fail closed)."""
    got, which = event_rules_class(
        e.series, [(str(m["ticker"]), str(m.get("strike_type")), _rules_market(m))
                   for m in e.markets])  # fmt: skip
    if got == RULES_UNRECOGNISED:
        raise hunt.SpecRefused(
            f"RULE_TEXT_UNRECOGNISED: {which}: its rules text is neither a pinned plain"
            f" template of {e.series} nor a recognised old-regime text (event {e.event})"
        )
    return got == RULES_OLD


def build_view(
    spec: Mapping[str, Any],
    markets: Iterable[Mapping[str, Any]],
    candles: Iterable[Mapping[str, Any]],
    verdicts: Iterable[Mapping[str, Any]] | None,
    *,
    k_bands: int,
    cadence_s: int = CADENCE_S_DEFAULT,
    require_settlement_ts: bool,
    check_rules_text: bool,
) -> CryptoView:
    """The book (and, given ``verdicts``, the outcomes) from backfill-store-shaped rows.
    ``k_bands`` and ``cadence_s`` are recorded in the census. ``require_settlement_ts``
    (required, no default: TRAIN passes False, FORWARD True; tau 2026-10-28): a prior whose
    YES rung carries no settlement
    instant drops the event (``dropped_event:anchor_settlement_unknown``), so a late
    settlement can never pass unseen.

    The crypto rule regime (tau rulings 2026-10-29), the FIRST per-event checks, before
    the selection stamp, each counted once per event: an event whose ``close_time`` is
    before :data:`CRYPTO_RULE_REGIME_START` drops (``dropped_event:rule_regime_pre_2025_05_09``);
    then, when ``check_rules_text`` (required, no default: TRAIN and the holdout pass True,
    FORWARD False: its rows carry no rules text, #2755), every market is classified by its
    own rules text (:func:`event_rules_class`): all PLAIN keeps the event, any UNRECOGNISED
    refuses (``RULE_TEXT_UNRECOGNISED``, naming the ticker and template sha prefix), else
    (>= 1 OLD) it drops (``dropped_event:rule_text_old_regime``). A prior's role as an
    anchor is NOT regime- or text-filtered: only its settled YES rung's value is read, so an
    event dropped by either check still anchors the next one. Pure and deterministic."""
    check_spec(spec)
    k = _int(k_bands, "k_bands", 0)
    cadence = _int(cadence_s, "cadence_s", CANDLE_PERIOD_S)
    if cadence % CANDLE_PERIOD_S or cadence > HOURLY_S:
        raise hunt.SpecRefused(f"cadence_s {cadence} is not a whole number of minutes <= 1 h")
    census: dict[str, int] = {"k_bands": k, "cadence_s": cadence}
    events = _events(markets)
    event_of = {r.ticker: e.event for e in events.values() for r in e.rungs}

    stamps: dict[str, dict[str, Any]] = {}
    for name in sorted(events):
        if events[name].close_ts < CRYPTO_RULE_REGIME_START:
            _count(census, f"dropped_event:{RULE_REGIME_PRE}")
            continue
        if check_rules_text and _event_text_is_old(events[name]):
            _count(census, f"dropped_event:{RULE_TEXT_OLD}")
            continue
        stamp = selection_stamp(events[name].markets)
        if isinstance(stamp, str):
            _count(census, f"dropped_event:{stamp}")
            continue
        stamps[name] = stamp
    hourly = {n: events[n] for n in stamps
              if (events[n].close_ts - events[n].open_ts).total_seconds() == HOURLY_S}  # fmt: skip
    _count(census, "excluded_event:not_hourly", len(stamps) - len(hourly))
    # a prior's own stamp does not matter: only its settled YES rung is read
    closing: dict[tuple[str, datetime], list[_Event]] = {}
    for e in events.values():
        if _may_anchor(e):
            closing.setdefault((e.series, e.close_ts), []).append(e)

    kept: dict[str, tuple[_Event, frozenset[str], datetime]] = {}
    offset_of: dict[str, int] = {}
    for name in sorted(hourly):
        e, stamp = hourly[name], stamps[name]
        priors = closing.get((e.series, e.open_ts), [])
        if len(priors) != 1:
            _count(census, f"dropped_event:{'no_prior' if not priors else 'prior_ambiguous'}")
            continue
        anchor = prior_anchor(priors[0].markets)
        if isinstance(anchor, str):
            _count(census, f"dropped_event:{anchor}")
            continue
        banded = stamp["selection_rule"] == RULE_PRIOR_BAND
        problem = _writer_anchor_problem(stamp, priors[0].event, anchor, k) if banded else None
        if problem is not None:
            _count(census, f"dropped_event:{problem}")
            continue
        if require_settlement_ts and anchor.settled_at is None:
            _count(census, "dropped_event:anchor_settlement_unknown")
            continue
        if anchor_settled_late(anchor, priors[0].close_ts):
            _count(census, "dropped_event:anchor_settled_late")
            continue
        offsets = population_offsets(e.rungs, anchor.value, k)
        if isinstance(offsets, str):
            _count(census, f"dropped_event:{offsets}")
            continue
        pop = frozenset(offsets)
        pulled = {str(m["ticker"]) for m in e.markets if m.get("candles_pulled") is True}
        if not pop <= pulled:
            _count(census, "dropped_event:candles_not_pulled")
            continue
        if banded and pulled != pop:
            _count(census, "dropped_event:pulled_set_mismatch")
            continue
        kept[name] = (e, pop, priors[0].close_ts)
        offset_of.update(offsets)
    census["events"] = len(kept)

    grid: dict[tuple[str, datetime], hunt.Snapshot] = {}
    seen: dict[tuple[str, int], Mapping[str, Any]] = {}
    for c in sorted(candles, key=lambda r: (str(r["ticker"]), int(r["end_period_ts"]))):
        ticker, end = str(c["ticker"]), int(c["end_period_ts"])
        owner = event_of.get(ticker)
        if owner is None or owner not in kept or ticker not in kept[owner][1]:
            _count(census, "candles_out_of_population")
            continue
        if str(c.get("event_ticker")) != owner:
            raise hunt.SpecRefused(f"candle of {ticker} keyed under {c.get('event_ticker')!r}")
        if c.get("period_interval") != 1:
            raise hunt.SpecRefused(
                f"candle {ticker}@{end} period_interval {c.get('period_interval')!r} is not 1"
            )
        prior = seen.get((ticker, end))
        if prior is not None:
            if dict(prior) != dict(c):
                raise hunt.SpecRefused(f"two different candles of {ticker} ending at {end}")
            _count(census, "duplicate_candle")
            continue
        seen[(ticker, end)] = c
        e = kept[owner][0]
        at = datetime.fromtimestamp(end, tz=UTC)
        if not at < e.close_ts:
            _count(census, "close_candle_excluded")
            continue
        if not e.open_ts < at:
            _count(census, "candles_before_open")
            continue
        if end % cadence:
            _count(census, "candles_off_grid")
            continue
        # The sub-cent drop runs LAST: after the population filter, the duplicate / conflict
        # check (a sub-cent candle is still seen, so it cannot hide two different candles,
        # and an identical copy counts duplicate_candle) and the close / open / grid filters.
        # subpenny_quote is thus exactly the grid rows lost to a sub-cent quote: each is a
        # missing minute, never rounded.
        if is_subpenny(c):
            _count(census, SUBPENNY_QUOTE)
            continue
        grid[(ticker, at)] = _snapshot(c, ticker, at)

    decisions: list[hunt.Decision] = []
    used: list[hunt.Snapshot] = []
    for name in sorted(kept):
        e, pop, prior_close = kept[name]
        t_epoch = (int(e.open_ts.timestamp()) // cadence + 1) * cadence
        while t_epoch < e.close_ts.timestamp():
            t = datetime.fromtimestamp(t_epoch, tz=UTC)
            t_epoch += cadence
            tickers = tuple(sorted(tk for tk in pop if (tk, t) in grid))
            if not tickers:
                _count(census, "grid_instant_no_quote")
                continue
            if before_anchor_public(t, prior_close):
                _count(census, "dropped_before_anchor_public")
                continue
            _count(census, "missing_grid_quote", len(pop) - len(tickers))
            for tk in tickers:
                s = grid[(tk, t)]
                if s.yes_bid is None:
                    _count(census, "placeholder_bid")
                if s.yes_ask is None:
                    _count(census, "placeholder_ask")
                used.append(s)
            ttc = {tk: (e.close_ts - t).total_seconds() / 3600.0 for tk in tickers}
            features = {"ttc_h": ttc, "series": e.series, "et_date": hunt.hunt_day(e.close_ts),
                        "close_ts": e.close_ts.isoformat()}  # fmt: skip
            decisions.append(
                hunt.Decision(f"{name}@{t.isoformat()}", t, e.cluster, tickers, features, t)
            )
    census["decisions"] = len(decisions)
    census["snapshots"] = len(used)

    outcomes: dict[str, str] = {}
    for v in verdicts if verdicts is not None else ():
        ticker = str(v["ticker"])
        side = _SIDES.get(str(v.get("venue_result") or "").strip().lower())
        if side is None:
            _count(census, "unsettled_verdicts")
            continue
        if outcomes.setdefault(ticker, side) != side:
            raise hunt.SpecRefused(f"ticker {ticker} has two venue results")
    return CryptoView(hunt.Book.build(decisions, used), outcomes, census, event_of, offset_of)


# ── one exposure unit per event ─────────────────────────────────────────────────


def _fillable(quote: hunt.Snapshot, side: str) -> bool:
    """``hunt.run_rule``'s no-ask test at the trigger quote: an ask in (0, 100)."""
    ask, _ = quote.ask(side)
    return ask is not None and 0 < ask < 100


def _pick_score(mode: str, quote: hunt.Snapshot, side: str) -> float:
    if mode == "nearest_mid":
        mid = quote.mid
        return math.inf if mid is None else abs(mid - 50.0)
    ask, _ = quote.ask(side)
    if ask is None:
        return math.inf
    return float(ask) if mode == "cheapest_ask" else -float(ask)


def exposure_rule(
    rule: hunt.Rule, event_of: Mapping[str, str], pick_one: str, census: dict[str, int]
) -> hunt.Rule:
    """``rule`` as one exposure unit per event: per decision ONE of its fillable trades, by
    ``pick_one`` (``nearest_mid``: the visible YES mid nearest 50c; ``cheapest_ask`` /
    ``highest_ask``: the ask of the side bought), ties to the lowest ticker (then side); and
    no trade on an event already traded in this run. A run restarts (its state cleared) at a
    decision seen before or earlier than the last one, so the adapter is safe to hand to
    ``hunt.run_rule`` more than once. A rule bug refuses exactly as ``hunt.run_rule`` would.
    Never fingerprint this adapter: the spec's rule identity is the bound catalog rule."""
    if pick_one not in hunt.PICK_ONE_MODES:
        raise hunt.SpecRefused(f"pick_one {pick_one!r} is not one of {list(hunt.PICK_ONE_MODES)}")
    taken: set[str] = set()
    seen: set[str] = set()
    last: list[datetime] = []

    def one_exposure_per_event(rows: Sequence[hunt.DecisionRow]) -> list[tuple[str, str, int]]:
        trades = rule(rows)
        if trades is None:
            raise hunt.SpecRefused("rule returned None (a rule bug is never a no-trade)")
        trades = list(trades)
        if not rows:
            return trades  # nothing shown: hunt.run_rule refuses any trade as not shown
        d_id, d_ts = rows[0].decision_id, rows[0].decision_ts
        if d_id in seen or (last and d_ts < last[0]):
            taken.clear()
            seen.clear()
        seen.add(d_id)
        last[:] = [d_ts]
        shown = {r.ticker: r.quote for r in rows}
        events = {event_of.get(r.ticker) for r in rows}
        if len(events) != 1 or None in events:
            raise hunt.SpecRefused(
                f"{PARTITION_EXPOSURE}: decision {d_id} shows the rungs of"
                f" {sorted(map(str, events))}, not of one event"
            )
        event = str(next(iter(events)))
        fillable: list[tuple[str, str, int]] = []
        for ticker, side, size in trades:
            if ticker not in shown:
                raise hunt.SpecRefused(f"rule traded {ticker!r}, which it was not shown")
            if side not in hunt.SIDES:
                raise hunt.SpecRefused(f"rule side {side!r} is not YES or NO")
            if type(size) is not int or size < 1:
                raise hunt.SpecRefused(f"rule size {size!r} is not a positive int")
            if _fillable(shown[ticker], side):
                fillable.append((ticker, side, size))
            else:
                _count(census, "pick_one_unfillable")
        if not fillable:
            return []
        if event in taken:
            _count(census, "event_already_traded")
            return []
        best = min(fillable, key=lambda t: (_pick_score(pick_one, shown[t[0]], t[1]), t[0], t[1]))
        _count(census, "pick_one_dropped", len(fillable) - 1)
        taken.add(event)
        return [best]

    return one_exposure_per_event


def book_event_of(book: hunt.Book) -> dict[str, str]:
    """ticker -> event for every ticker a decision lists, read off the decision itself: the
    view's ``decision_id`` is ``<event_ticker>@<instant>`` (:func:`build_view`), and it
    survives ``write_view`` / ``run_spec.load_book``, so a loaded book carries its own
    exposure units. Refuses ``PARTITION_EXPOSURE`` on an id without ``@``, a ticker listed
    under two events, or a ticker that is not a rung of its decision's event (``<event>-<rung>``:
    an id named after a TICKER would make every rung its own event, scored per rung; the
    ticker's text is checked against the id, never used to guess the event)."""
    out: dict[str, str] = {}
    for d in book.decisions:
        event, at, _ = d.decision_id.rpartition("@")
        if not at or not event:
            raise hunt.SpecRefused(
                f"{PARTITION_EXPOSURE}: decision {d.decision_id!r} does not name its event"
            )
        for ticker in d.tickers:
            if ticker.rsplit("-", 1)[0] != event:
                raise hunt.SpecRefused(
                    f"{PARTITION_EXPOSURE}: {ticker} is not a rung of decision"
                    f" {d.decision_id!r}'s event {event}"
                )
            if out.setdefault(ticker, event) != event:
                raise hunt.SpecRefused(
                    f"{PARTITION_EXPOSURE}: {ticker} is listed under {out[ticker]} and {event}"
                )
    return out


def one_fill_per_event(fills: Sequence[hunt.Fill], event_of: Mapping[str, str]) -> None:
    """The partition belt: refuses ``PARTITION_EXPOSURE`` if any event fills twice."""
    per_event: dict[str, int] = {}
    for f in fills:
        event = event_of.get(f.ticker, f.ticker)
        per_event[event] = per_event.get(event, 0) + 1
    twice = sorted(e for e, n in per_event.items() if n > 1)
    if twice:
        raise hunt.SpecRefused(f"{PARTITION_EXPOSURE}: events {twice} fill more than once")


def run_rule(
    spec: Mapping[str, Any], rule: hunt.Rule, view: CryptoView, *, census: dict[str, int]
) -> list[hunt.Fill]:
    """Every fill of ``rule`` on the view, one exposure unit per event: ``hunt.rule_fills``
    at the spec's own terms (the ONE scoring path every hunt site uses: :func:`exposure_rule`
    under the spec's ``pick_one``, refusing ``PARTITION_EXPOSURE`` if any event fills
    twice), after the view's own ticker -> event map is checked against the book's."""
    check_spec(spec)
    for ticker, event in book_event_of(view.book).items():
        if view.event_of.get(ticker) != event:
            raise hunt.SpecRefused(f"{PARTITION_EXPOSURE}: {ticker} is not in {event} here")
    return hunt.rule_fills(rule, view.book, census=census, **hunt.spec_scoring(spec))


def write_view(view: CryptoView, out_dir: Path, *, with_outcomes: bool = False) -> dict[str, Path]:
    """The weather view's files (:func:`hunt_weather.write_view`, ``run_spec.load_book``'s
    schema) for this view."""
    return hunt_weather.write_view(
        hunt_weather.WeatherView(view.book, view.outcomes, view.census), out_dir,
        with_outcomes=with_outcomes,
    )  # fmt: skip


# ── the holdout firewall (crypto plan step 1b) ──────────────────────────────────


class TrainOnlyRefused(hunt.SpecRefused):
    """A crypto reader was handed a path or a row of a family it may not read: ``code``
    names why (``HOLDOUT_PATH``, ``ROW_UNDATED``, ``ROW_NOT_TRAIN``, ``ROW_NOT_FORWARD``,
    ``SPLIT_SHA_MISMATCH``). Raised before any value is computed, never filtered."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def assert_train_only(
    paths: Iterable[Path | str],
    rows: Iterable[Mapping[str, Any]],
    split: CryptoSplit,
    *,
    family: str = ROUTE_TRAIN,
    pinned_split_sha: str | None = None,
    data_base: Path = REPO_ROOT,
) -> None:
    """Refuse (:class:`TrainOnlyRefused`) unless every path and row belongs to ``family``
    (``"train"``, or ``"forward"`` for a forward reader) of ``split``:

    * a path that RESOLVES (``realpath``: symlinks too) into the holdout root
      (``hunt_crypto_split.holdout_path_problem``: the root ``data_base / holdout_root``
      by identity, its name as the fallback; ``data_base`` defaults to the checkout);
    * a row with no close date (``hunt_crypto_terms.close_et_date``: the ET day of its venue
      ``close_time``, else of the day its ticker names), and, for TRAIN, a row dated before
      ``train_start``, inside the holdout or after ``train_end``; for FORWARD, a row the
      split does not route ``"forward"``;
    * a split sha that is not this split's: ``pinned_split_sha`` (a manifest's or report's
      pin) or any row's own ``split_sha256`` (the backfill stamps one).

    Names, dates and shas only: nothing is opened."""
    if family not in (ROUTE_TRAIN, ROUTE_FORWARD):
        raise ValueError(f"family {family!r} is not {ROUTE_TRAIN!r} or {ROUTE_FORWARD!r}")
    if pinned_split_sha is not None and pinned_split_sha != split.sha256:
        raise TrainOnlyRefused("SPLIT_SHA_MISMATCH", f"pinned {pinned_split_sha!r}, the split"
                               f" is {split.sha256}")  # fmt: skip
    for p in paths:
        problem = holdout_path_problem(p, split, data_base=data_base)
        if problem is not None:
            raise TrainOnlyRefused("HOLDOUT_PATH", problem)
    for i, row in enumerate(rows):
        pinned = row.get("split_sha256")
        if pinned is not None and pinned != split.sha256:
            raise TrainOnlyRefused("SPLIT_SHA_MISMATCH", f"row {i} pins {pinned!r}, the split"
                                   f" is {split.sha256}")  # fmt: skip
        d = hct.close_et_date(row)
        if d is None:
            raise TrainOnlyRefused("ROW_UNDATED", f"row {i} ({row.get('ticker')!r}) has no"
                                   " close date")  # fmt: skip
        if family == ROUTE_TRAIN:
            if d < split.train_start or split.in_holdout(d) or d > split.train_end:
                raise TrainOnlyRefused(
                    "ROW_NOT_TRAIN",
                    f"row {i} ({row.get('ticker')!r}) closes {d}: TRAIN is"
                    f" {split.train_start}..{split.train_end}",
                )
        elif d < split.train_start or split.route(d) != ROUTE_FORWARD:
            raise TrainOnlyRefused(
                "ROW_NOT_FORWARD",
                f"row {i} ({row.get('ticker')!r}) closes {d}: FORWARD starts {split.forward_start}",
            )


def assert_train_book(book: hunt.Book, outcomes: Mapping[str, str], split: CryptoSplit) -> None:
    """Refuse (:class:`TrainOnlyRefused`, ``ROW_NOT_TRAIN`` / ``ROW_UNDATED``) a TRAIN book
    any of whose rows is dated after ``train_end`` (the holdout, or forward): every
    decision's ``decision_ts`` and every snapshot's ``observed_at`` by its ET day, and
    every outcome by the ET day its ticker names (``run_spec``'s ``--train-*`` inputs,
    checked before any scoring). Dates only: nothing is opened."""
    dated: list[tuple[str, date | None]] = []
    dated += [(f"decision {d.decision_id}", civil_day(d.decision_ts, Basis.KALSHI_ET))
              for d in book.decisions]  # fmt: skip
    dated += [(f"snapshot {s.ticker}@{s.observed_at.isoformat()}",
               civil_day(s.observed_at, Basis.KALSHI_ET))
              for ss in book.snapshots.values() for s in ss]  # fmt: skip
    dated += [(f"outcome {t}", hct.ticker_et_date(str(t))) for t in outcomes]
    for what, d in dated:
        if d is None:
            raise TrainOnlyRefused("ROW_UNDATED", f"{what} names no ET close day")
        if d > split.train_end:
            raise TrainOnlyRefused("ROW_NOT_TRAIN", f"{what} is dated {d}: TRAIN ends"
                                   f" {split.train_end}")  # fmt: skip


#: The read-only count the operator runs on gmk before ``--open-window`` for crypto
#: (``docker exec sibyl-db-1 psql -U sibyl -d sibyl -At -c '<this>'``, with the split's
#: holdout range substituted): crypto ``venue_determination`` rows whose ticker names an ET
#: close day inside the holdout. The day is read off the ticker as
#: ``crypto_export_verdicts.sql`` reads it. A count only: no result, no value.
HOLDOUT_VD_COUNT_SQL = (
    "SELECT count(*) FROM venue_determination WHERE domain = 'crypto'"
    " AND split_part(requested_ticker, '-', 2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{4}$'"
    " AND to_date(left(split_part(requested_ticker, '-', 2), 7), 'YYMONDD')"
    " BETWEEN DATE '{start}' AND DATE '{end}'"
)


def holdout_vd_count_sql(split: CryptoSplit) -> str:
    """:data:`HOLDOUT_VD_COUNT_SQL` at ``split``'s holdout range."""
    return HOLDOUT_VD_COUNT_SQL.replace("{start}", split.holdout_start.isoformat()).replace(
        "{end}", split.holdout_end.isoformat()
    )


def holdout_vd_problem(count: Any) -> str | None:
    """Why a crypto window may not open given :func:`holdout_vd_count_sql`'s result (None:
    it may): anything but the integer 0 (a crypto ``venue_determination`` row dated in the
    holdout means its outcome was captured where a reader can see it)."""
    if type(count) is not int or count < 0:
        return f"HOLDOUT_VD_COUNT: {count!r} is not a row count"
    if count != 0:
        return (
            f"HOLDOUT_VD_ROWS: {count} crypto venue_determination rows are dated in the"
            " holdout: the holdout is not unread"
        )
    return None


def holdout_vd_count_arg_problem(text: Any) -> str | None:
    """Why ``run_spec --open-window --domain crypto --holdout-vd-count <text>`` may not open
    the window (None: it may): ``text`` must be the literal string ``"0"``, exactly. Nothing
    else ``int()`` would also read as 0 is accepted (``"00"``, ``"-0"``, ``"+0"``, ``" 0"``,
    ``"0_0"``, a non-ASCII digit), nor any non-string; a plain ASCII positive count names
    its rows (:func:`holdout_vd_problem`)."""
    if type(text) is str and text == "0":
        return None
    if type(text) is str and re.fullmatch(r"[1-9][0-9]*", text):
        return holdout_vd_problem(int(text))
    return (
        f"HOLDOUT_VD_COUNT: {text!r} is not the literal 0 (holdout_vd_count_sql's count on"
        " gmk, as psql -At prints it)"
    )


#: Who attests the crypto window's holdout venue_determination count: the operator runs
#: :func:`holdout_vd_count_sql` read-only on gmk (the hunt's ledger session cannot query
#: ``venue_determination``) and passes its count.
HOLDOUT_VD_ATTESTED_BY = "operator"


def holdout_vd_record(split: CryptoSplit) -> dict[str, Any]:
    """The crypto ``window_open`` record's attestation of that count (``reason_detail``):
    who attested it, the count (0: a window opens at no other), and the sha256 of
    :func:`holdout_vd_count_sql`'s exact text at ``split``, so the archive names the query
    the zero is the answer to."""
    sql = holdout_vd_count_sql(split)
    return {
        "holdout_vd_count_attested_by": HOLDOUT_VD_ATTESTED_BY,
        "holdout_vd_count": 0,
        "holdout_vd_count_sql_sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest(),
    }


#: A crypto validate's holdout is not a :func:`holdout_reader` this module minted (raw
#: rows, a Book, a dict, a lambda, a HoldoutLoad, a copied / replaced / subclassed reader),
#: or the caller added its own outcomes or read record, or the reader is for another
#: charge / ledger session / spec: ``hunt.validate`` refuses it BEFORE the look.
HOLDOUT_LOAD_REQUIRED = "HOLDOUT_LOAD_REQUIRED"
#: The validate charge records no cycle provenance (``hunt_crypto_provenance``): a spec
#: freeze did not bind to a recorded generator reply reads nothing (fold 2, tau M2).
HOLDOUT_NO_PROVENANCE = "HOLDOUT_NO_PROVENANCE"
#: A :class:`HoldoutLoad` or :class:`HoldoutReader` constructed outside this module's
#: minting (:func:`load_holdout`, :func:`holdout_reader`).
HOLDOUT_LOAD_FORGED = "HOLDOUT_LOAD_FORGED"

#: The construction token: only :func:`load_holdout` and :func:`holdout_reader` pass it
#: (named nowhere else in ``src/`` or ``scripts/``: a static scan,
#: ``test_hunt_crypto_holdout_load.py``).
_MINT = object()
#: Every HoldoutLoad / HoldoutReader those two minted, by identity: a ``dataclasses.replace``
#: (which carries the token over), a ``copy`` or a subclass instance is not in it.
_MINTED: weakref.WeakSet[Any] = weakref.WeakSet()
#: The stamp of the last HoldoutLoad :func:`load_holdout` minted (strictly increasing): a
#: reader accepts only a product stamped AFTER its own call began (fold 2, tau m4).
_LOAD_STAMP = [0]


def _check_mint(what: str, token: object) -> None:
    if token is not _MINT:
        maker = "load_holdout" if what == "HoldoutLoad" else "holdout_reader"
        raise _refuse(HOLDOUT_LOAD_FORGED, f"a {what} is made only by hunt_crypto ({maker})")


def is_minted(obj: Any) -> bool:
    """True iff ``obj`` is a :class:`HoldoutLoad` minted by :func:`load_holdout` or a
    :class:`HoldoutReader` minted by :func:`holdout_reader` (that very object: its exact
    type, and in :data:`_MINTED`)."""
    return type(obj) in (HoldoutLoad, HoldoutReader) and obj in _MINTED


@dataclass(frozen=True, eq=False)
class HoldoutLoad:
    """What :func:`load_holdout` returns: the holdout view (book and outcomes, built in
    memory) and the read record the validate row stores (``reason_detail.holdout_read``:
    counts and shas only, no outcome information). Only :func:`load_holdout` constructs
    one (anything else refuses HOLDOUT_LOAD_FORGED), and only that very object
    (:func:`is_minted`) is a crypto validate's holdout."""

    view: CryptoView
    read: dict[str, Any]
    _mint: object = field(default=None, repr=False)
    _stamp: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        _check_mint("HoldoutLoad", self._mint)


@dataclass(frozen=True, eq=False)
class HoldoutReader:
    """A crypto validate's ``holdout`` (``hunt.validate``, ADR-032 A7): the arguments of the
    ONE :func:`load_holdout` call the look makes. :func:`load_holdout` runs only inside the
    look of its charge (its step 0), so no :class:`HoldoutLoad` exists before the look;
    ``hunt.validate`` checks this reader BEFORE the look (:func:`validate_source`) and its
    product (:meth:`load`, a minted HoldoutLoad) inside it. Only :func:`holdout_reader`
    constructs one. It holds NO cache (fold 2, tau m4): the look's one load is cached by
    :func:`validate_source`'s own closure, made for that look, so nothing planted on the
    reader before the look is ever consulted."""

    window_id: str
    charge_verdict_id: Any
    db: Any
    spec: Mapping[str, Any]
    k_bands: int
    cadence_s: int
    data_base: Path
    _mint: object = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _check_mint("HoldoutReader", self._mint)

    def load(self) -> HoldoutLoad:
        """ONE :func:`load_holdout` call of this reader's arguments (uncached), refused
        (HOLDOUT_LOAD_FORGED) unless its product is a HoldoutLoad load_holdout minted
        DURING this call (its stamp is above the one read when the call began) whose read
        record names this reader's window and charge."""
        began = _LOAD_STAMP[0]
        got = load_holdout(
            self.window_id, self.charge_verdict_id, self.db, k_bands=self.k_bands,
            cadence_s=self.cadence_s, spec=self.spec, data_base=self.data_base,
        )  # fmt: skip
        if not (type(got) is HoldoutLoad and is_minted(got)):
            raise _refuse(HOLDOUT_LOAD_FORGED, f"the reader's product {type(got).__name__} is"
                          " not a HoldoutLoad load_holdout minted")  # fmt: skip
        if got._stamp <= began:
            raise _refuse(HOLDOUT_LOAD_FORGED, "the reader's product was minted before its"
                          " call: another look's read")  # fmt: skip
        read = got.read
        if read.get("window_id") != self.window_id or str(read.get("charge_verdict_id")) != str(
            self.charge_verdict_id
        ):
            raise _refuse(HOLDOUT_LOAD_FORGED, "the reader's product is the read of another"
                          " window or charge")  # fmt: skip
        return got


def holdout_reader(
    window_id: str, charge_verdict_id: Any, db: Any, *, k_bands: int, cadence_s: int,
    spec: Mapping[str, Any], data_base: Path = REPO_ROOT,
) -> HoldoutReader:  # fmt: skip
    """The crypto validate's holdout (``run_spec --holdout-source crypto:<window>``): a
    minted :class:`HoldoutReader` of :func:`load_holdout`'s arguments. Reads nothing."""
    reader = HoldoutReader(window_id, charge_verdict_id, db, spec, k_bands, cadence_s,
                           Path(data_base), _MINT)  # fmt: skip
    _MINTED.add(reader)
    return reader


def validate_source(
    holdout: Any, read_holdout_outcomes: Any, read_source: Any, *, receipt: Any, db: Any,
    spec: Mapping[str, Any],
) -> tuple[Callable[[], hunt.Book], Callable[[], Mapping[str, str]],
           Callable[[], Mapping[str, Any]]]:  # fmt: skip
    """``hunt.validate``'s crypto holdout, checked BEFORE the look (HOLDOUT_LOAD_REQUIRED):
    ``holdout`` must be a :class:`HoldoutReader` :func:`holdout_reader` minted (that very
    object), for this validate's committed charge, ledger session and spec, and the caller
    passes NO outcomes and NO read record of its own (both come from the reader's
    HoldoutLoad). Returns the look's book, outcomes and read-record loaders, all from the
    reader's one :meth:`HoldoutReader.load`."""
    if not (type(holdout) is HoldoutReader and is_minted(holdout)):
        raise _refuse(HOLDOUT_LOAD_REQUIRED, f"a crypto validate's holdout is a"
                      f" hunt_crypto.holdout_reader (its product is load_holdout's"
                      f" HoldoutLoad), not {type(holdout).__name__}")  # fmt: skip
    if read_holdout_outcomes is not None or read_source is not None:
        raise _refuse(HOLDOUT_LOAD_REQUIRED, "a crypto validate's outcomes and read record"
                      " come from its HoldoutLoad only, not the caller")  # fmt: skip
    if holdout.db is not db:
        raise _refuse(HOLDOUT_LOAD_REQUIRED, "the reader is for another ledger session")
    if str(holdout.charge_verdict_id) != str(receipt.charge_verdict_id):
        raise _refuse(HOLDOUT_LOAD_REQUIRED, f"the reader is for charge"
                      f" {holdout.charge_verdict_id!r}, the receipt's is"
                      f" {receipt.charge_verdict_id!r}")  # fmt: skip
    if dict(holdout.spec) != dict(spec):
        raise _refuse(HOLDOUT_LOAD_REQUIRED, "the reader is for another spec")
    # This look's own cache, filled only by this look's one load (tau m4).
    mine: list[HoldoutLoad] = []

    def product() -> HoldoutLoad:
        if not mine:
            mine.append(holdout.load())
        return mine[0]

    return (lambda: product().view.book, lambda: product().view.outcomes,
            lambda: product().read)  # fmt: skip


def _look_rows(db: Any, charge_verdict_id: Any) -> list[dict[str, Any]]:
    """The crypto ledger rows, RE-READ on the running validate look's own ledger handle
    (``hunt.current_look``: its cursor, in its transaction under the domain lock), refused
    unless that look IS the validate look of the charge ``charge_verdict_id`` on ``db`` and
    this thread (ADR-032 A7: validate is the only reader of holdout outcomes). The look's
    ``rows`` are never trusted alone: a look installed by hand with rows that hide a verdict
    is answered by the ledger, and one with no handle reads nothing. Outside a look nothing
    is read, not even the ledger."""
    look = hunt.current_look(db)
    if (
        look is None
        or look.rows is None
        or look.cursor is None
        or look.stage != hunt.STAGE_VALIDATE
        or look.charge_verdict_id is None
        or str(look.charge_verdict_id) != str(charge_verdict_id)
    ):
        got = None if look is None else (look.stage, look.charge_verdict_id)
        raise _refuse("HOLDOUT_NOT_IN_LOOK", f"the holdout is read only inside the validate look"
                      f" of its charge {charge_verdict_id!r} (hunt.validate); the running look"
                      f" on this ledger session is {got}")  # fmt: skip
    return hunt._read_ledger(look.cursor, DOMAIN)


def _first_pass_problem(rows: Sequence[Mapping[str, Any]], window_id: str,
                        charge_verdict_id: Any) -> str | None:  # fmt: skip
    """ADR-032 §3 (Amendment 2026-10-29): after a window's first PASS no NEW charge reads;
    a charge committed BEFORE it keeps its one look. Ordered by the ledger's ``verdict_id``
    (``research_verdicts``' BIGSERIAL; every charge and every verdict is inserted under the
    domain lock, so id order is commit order): the charge's id must be below the FIRST
    PASS's. A PASS row or a charge whose id is not an int fails closed. None: no PASS in the
    window, or the charge precedes it."""
    passes = [r for r in rows if r.get("stage") == hunt.STAGE_VALIDATE
              and r.get("outcome") == "PASS"
              and hunt._json_field(r.get("reason_detail")).get("window") == window_id]  # fmt: skip
    if not passes:
        return None
    raw_ids = [r.get("verdict_id") for r in passes]
    ids = [v for v in raw_ids if type(v) is int]
    if len(ids) != len(raw_ids) or type(charge_verdict_id) is not int:
        return (f"window {window_id!r} has a PASS, and the ledger cannot order it against"
                f" charge {charge_verdict_id!r} (verdict ids {raw_ids!r})")  # fmt: skip
    first = min(ids)
    if charge_verdict_id < first:
        return None
    return (f"charge {charge_verdict_id} was committed after window {window_id!r}'s first"
            f" PASS (row {first}): no new charge reads a window closed by its PASS")  # fmt: skip


def _refuse(code: str, detail: str) -> hunt.SpecRefused:
    return hunt.SpecRefused(f"{code}: {detail}")


def load_holdout(
    window_id: str,
    charge_verdict_id: Any,
    db: Any,
    *,
    split: CryptoSplit | None = None,
    k_bands: int,
    cadence_s: int,
    spec: Mapping[str, Any],
    data_base: Path = REPO_ROOT,
) -> HoldoutLoad:
    """The crypto holdout's ONE reader (ADR-032 A7; plan §9.2/§9.4). In order, failing
    closed (:class:`hunt.SpecRefused`), and opening NO holdout byte before (0) and (1) pass:

    0. the call must run INSIDE ``hunt.validate``'s look of this charge on ``db``
       (``hunt.current_look``: its stage is ``validate`` and its charge id is
       ``charge_verdict_id``); a direct call, a forward look, another charge's look or
       another ledger session refuses, reading nothing;
    1. the committed charge row ``charge_verdict_id``, re-read from the ledger on the
       look's OWN cursor (never the look's cached rows), must be a ``validate_charge`` row
       of window ``window_id`` with NO validate result bound to it yet
       (``reason_detail.charge_verdict_id``: one look per charge), in a window with no
       ``window_retired`` row (HOLDOUT_EXPOSED or any other code); after the window's
       first PASS only a charge whose ``verdict_id`` precedes that PASS reads (ADR-032
       Amendment 2026-10-29), whose ``bar.window`` is the window record's range,
       which is the split's holdout range; the window record must carry a
       ``holdout_manifest_sha``; a
       charge recording a crypto source must have been charged at these ``k_bands`` /
       ``cadence_s``; it must record its cluster partition and a cycle provenance
       (``reason_detail.provenance.source == "cycle"``, written by freeze from
       ``hunt_crypto_provenance``; else HOLDOUT_NO_PROVENANCE). Then the manifest's bytes are
       read and must hash to the record's sha;
    2. the manifest parses (``hunt_crypto_split.parse_manifest``);
    3. every listed file is re-hashed (a missing file, a changed byte, a path resolving
       outside the store refuse) and no unlisted file is present under the store (beside
       the manifest and the writer's events log);
    4. the files' rows are built IN MEMORY by :func:`build_view` (TRAIN's builder, its
       ``require_settlement_ts=False``, ``check_rules_text=True``: every holdout market is
       bound by its own rules text; outcomes from each rung's venue ``result``; market
       rows keyed under the charge's partition): nothing is written. Every file's event and
       every market row must route ``"holdout"``, never an excluded day;
    5. returns the view and the read record ``{manifest_sha256, n_files, window_id,
       charge_verdict_id}``.

    Called inside ``hunt.validate``'s look (``run_spec --holdout-source crypto:<window>``),
    after the charge committed: any refusal there is the look's one non-PASS bit."""
    check_spec(spec)
    split = split if split is not None else load_crypto_split()
    # (1) the committed charge, before any holdout byte
    if charge_verdict_id is None:
        raise _refuse("HOLDOUT_NO_CHARGE", "no committed charge id")
    rows = _look_rows(db, charge_verdict_id)
    mine = [r for r in rows if r.get("verdict_id") is not None
            and str(r.get("verdict_id")) == str(charge_verdict_id)]  # fmt: skip
    if len(mine) != 1:
        raise _refuse("HOLDOUT_NO_CHARGE", f"{len(mine)} crypto ledger rows have id"
                      f" {charge_verdict_id!r}")  # fmt: skip
    charge = mine[0]
    if charge.get("stage") != hunt.STAGE_CHARGE:
        raise _refuse("HOLDOUT_NOT_A_CHARGE", f"row {charge_verdict_id} is a"
                      f" {charge.get('stage')!r} row, not {hunt.STAGE_CHARGE!r}")  # fmt: skip
    detail = hunt._json_field(charge.get("reason_detail"))
    bar = hunt._json_field(charge.get("bar"))
    if detail.get("window") != window_id:
        raise _refuse("HOLDOUT_WINDOW_MISMATCH", f"the charge is window"
                      f" {detail.get('window')!r}, not {window_id!r}")  # fmt: skip
    # the charge's spec came from a recorded cycle (freeze verified it: fold 2 M2)
    prov = detail.get("provenance")
    if not (isinstance(prov, Mapping) and prov.get("source") == "cycle"):
        raise _refuse(HOLDOUT_NO_PROVENANCE, f"charge {charge_verdict_id} records no cycle"
                      " provenance (hunt_crypto_provenance, run_spec --from-cycle)")  # fmt: skip
    # one look per charge: a result row bound to it (ADR-032 §8) means its look happened
    bound = [r for r in rows if r.get("stage") == hunt.STAGE_VALIDATE
             and str(hunt._json_field(r.get("reason_detail")).get("charge_verdict_id"))
             == str(charge_verdict_id)]  # fmt: skip
    if bound:
        raise _refuse("HOLDOUT_ALREADY_READ", f"charge {charge_verdict_id} already has its"
                      f" validate result (row {bound[0].get('verdict_id')}): one look")  # fmt: skip
    # a window retired by a HOLDOUT_EXPOSED (or any) retire row is never read again
    state = hunt.window_state(rows, window_id)
    retired = [r for r in rows if r.get("stage") == hunt.STAGE_RETIRE
               and hunt._json_field(r.get("reason_detail")).get("window") == window_id]  # fmt: skip
    if state.exposed or retired:
        raise _refuse("HOLDOUT_WINDOW_RETIRED", f"window {window_id!r} is retired (a retire"
                      " row)")  # fmt: skip
    # its first PASS closes it to charges committed after that PASS only (tau 2026-10-29)
    after_pass = _first_pass_problem(rows, window_id, charge.get("verdict_id"))
    if after_pass:
        raise _refuse("HOLDOUT_CHARGED_AFTER_PASS", after_pass)
    holdout = {"start": split.holdout_start.isoformat(), "end": split.holdout_end.isoformat()}
    if bar.get("window") != holdout:
        raise _refuse("HOLDOUT_RANGE_MISMATCH", f"the charge's bar.window {bar.get('window')!r}"
                      f" is not the split's holdout {holdout}")  # fmt: skip
    record = hunt.windows_of(rows).get(window_id)
    if record is None or {"start": record.start, "end": record.end} != holdout:
        got = None if record is None else (record.start, record.end)
        raise _refuse("HOLDOUT_RANGE_MISMATCH", f"window {window_id!r}'s record {got} is not"
                      f" the split's holdout {holdout}")  # fmt: skip
    want_sha = record.holdout_manifest_sha
    if not (isinstance(want_sha, str) and hunt._SHA256.match(want_sha)):
        raise _refuse("HOLDOUT_NO_MANIFEST_SHA", f"window {window_id!r} records no"
                      " holdout_manifest_sha")  # fmt: skip
    source = detail.get("crypto_quotes_source")
    if isinstance(source, Mapping) and (source.get("k_bands"), source.get("cadence_s")) != (
        k_bands, cadence_s
    ):  # fmt: skip
        raise _refuse("HOLDOUT_VIEW_MISMATCH", f"the charge built at k_bands"
                      f" {source.get('k_bands')!r} cadence_s {source.get('cadence_s')!r}, not"
                      f" {k_bands!r} / {cadence_s!r}")  # fmt: skip
    try:
        partition = hunt_clusters.from_record(detail.get("cluster_partition"))
    except hunt_clusters.ClusterKeyError as exc:
        raise _refuse("HOLDOUT_NO_PARTITION", str(exc)) from None
    root = Path(data_base) / split.holdout_root
    try:
        manifest_bytes = (root / split.holdout_manifest).read_bytes()  # the first holdout byte
    except OSError as exc:
        raise _refuse("HOLDOUT_MANIFEST_MISSING", f"{exc}") from None
    got_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if got_sha != want_sha:
        raise _refuse("HOLDOUT_MANIFEST_SHA_MISMATCH", f"the manifest is {got_sha}, the window"
                      f" record {want_sha}")  # fmt: skip
    # (2) the manifest parses
    try:
        entries = parse_manifest(manifest_bytes.decode("utf-8"))
    except (CryptoSplitError, UnicodeDecodeError) as exc:
        raise _refuse("HOLDOUT_MANIFEST_BAD", str(exc)) from None
    # (3) every listed file re-hashed; nothing unlisted
    real_root = Path(os.path.realpath(root))
    data: dict[str, bytes] = {}
    for e in entries:
        p = root / e.path
        if not Path(os.path.realpath(p)).is_relative_to(real_root):
            raise _refuse("HOLDOUT_FILE_ESCAPES", f"{e.path} resolves outside the store")
        try:
            blob = p.read_bytes()
        except OSError:
            raise _refuse("HOLDOUT_FILE_MISSING", f"{e.path} is listed and missing") from None
        if hashlib.sha256(blob).hexdigest() != e.sha256:
            raise _refuse("HOLDOUT_FILE_SHA_MISMATCH", f"{e.path} does not hash to its line")
        data[e.path] = blob
    allowed_top = {split.holdout_manifest, EVENTS_LOG_NAME}
    present: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in filenames:
            rel = (Path(dirpath) / name).relative_to(root).as_posix()
            if rel not in allowed_top:
                present.add(rel)
    unlisted = sorted(present - set(data))
    if unlisted:
        raise _refuse("HOLDOUT_UNLISTED_FILE", f"{len(unlisted)} files under the store are not"
                      f" in the manifest (e.g. {unlisted[0]})")  # fmt: skip
    # (4) the view, in memory; every row routes to the holdout
    markets: list[Row] = []
    candles: list[Row] = []
    for e in entries:
        kind, _, rest = e.path.partition("/")
        if kind not in ("markets", "candles") or Path(rest).stem != e.event_ticker:
            raise _refuse("HOLDOUT_FILE_UNEXPECTED", f"{e.path} is not a markets/candles file"
                          f" of {e.event_ticker}")  # fmt: skip
        d = _holdout_day(e.event_ticker, split)
        got = pq.read_table(pa.BufferReader(data[e.path])).to_pylist()
        for r in got:
            if r.get("event_ticker") != e.event_ticker:
                raise _refuse("HOLDOUT_FILE_UNEXPECTED", f"{e.path} holds a row of"
                              f" {r.get('event_ticker')!r}")  # fmt: skip
            if kind == "markets":
                rd = hct.close_et_date(r)
                if rd != d:
                    raise _refuse("HOLDOUT_ROW_NOT_HOLDOUT", f"{e.path}: a row closes {rd},"
                                  f" its event {d}")  # fmt: skip
        (markets if kind == "markets" else candles).extend(got)
    try:
        keyed = hunt_clusters.stamp([{**m, "close_ts": m.get("close_time")} for m in markets],
                                    partition)  # fmt: skip
    except hunt_clusters.ClusterKeyError as exc:
        raise _refuse("HOLDOUT_CLUSTER_KEY", str(exc)) from None
    verdicts = [{"ticker": m.get("ticker"), "venue_result": m.get("result")} for m in markets]
    view = build_view(spec, keyed, candles, verdicts, k_bands=k_bands, cadence_s=cadence_s,
                      require_settlement_ts=False, check_rules_text=True)  # fmt: skip
    # (5)
    read = {"manifest_sha256": got_sha, "n_files": len(entries), "window_id": window_id,
            "charge_verdict_id": charge_verdict_id}  # fmt: skip
    _LOAD_STAMP[0] += 1
    out = HoldoutLoad(view, read, _MINT, _LOAD_STAMP[0])
    _MINTED.add(out)
    return out


def _holdout_day(event: str, split: CryptoSplit) -> date:
    """``event``'s ET close day, refused unless the split routes it ``"holdout"`` and it is
    not an excluded day (the writer never stores one)."""
    try:
        d = event_et_date(event)
        route = split.route(d)
    except (ValueError, CryptoSplitError) as exc:
        raise _refuse("HOLDOUT_ROW_NOT_HOLDOUT", f"{event}: {exc}") from None
    if route != ROUTE_HOLDOUT or d in split.excluded_holdout_days:
        why = " (an excluded day)" if d in split.excluded_holdout_days else ""
        raise _refuse("HOLDOUT_ROW_NOT_HOLDOUT", f"{event} closes {d}, routed {route}{why}")
    return d
