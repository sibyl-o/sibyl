"""The crypto decision view for the hunt harness (crypto hunt plan step 3: §1, §8 A3/A4/A6/A8).

It turns the crypto backfill store's rows (``sibyl.research.crypto_backfill``: ``markets/``
rows in ``MARKET_SCHEMA``'s columns plus the packet builder's ``cluster_key``, ``candles/``
rows in ``CANDLE_SCHEMA``'s) into the harness's :class:`sibyl.research.hunt.Book` and
outcomes, the analogue of :func:`sibyl.research.hunt_weather.build_view`, and writes them as
the three JSONL files ``scripts/hunt/run_spec.py`` loads (:func:`write_view`). Pure: no I/O
in :func:`build_view`, no clock, no database, no venue.

* **Population (v1: hourlies only, §8 A6).** An event is in the view only when its venue
  ``close_time - open_time`` is exactly one hour (the 17:00 daily and the weekly are
  excluded and counted). Its rungs are chosen from the PRIOR event's settlement only
  (§8 A4): the immediately preceding HOURLY event of the same series whose ``close_time`` is
  this event's ``open_time`` (none, or several: the event is dropped and counted; never
  anchored on a daily 24 h back). The anchor is the prior's ``expiration_value`` read from
  its ONE YES rung (old archive rows carry it on the YES rung only, ``''`` elsewhere); zero
  or several YES rungs, or an unparsable value, drop the event (fail closed). The rungs kept
  are the ``between`` bands within ``k_bands`` bands of the anchor (:func:`population`) plus
  both tails, always. Strikes and ``close_time`` are the venue market object's own fields,
  never parsed from the ticker. :func:`population` receives this event's strike GEOMETRY
  only (:class:`Rung` has no result or settlement field), so this event's outcome cannot
  move its population.
* **Decisions.** One per (event, grid instant): ``T`` a multiple of ``cadence_s`` on the
  UTC epoch with ``open < T < close``, at ``decision_ts = features_as_of = T``, listing the
  in-population rungs that have a candle ending at ``T``. Instants before the prior event's
  ``settlement_ts`` are dropped and counted (its value is not public before then).
  ``features = {"ttc_h": {ticker: hours to close}, "series", "et_date" (the venue close's
  Kalshi ET day), "close_ts"}``. The cluster is the event's ``cluster_key`` as the packet
  builder stamps it on its market rows (a row without one refuses), as weather's.
* **Candles.** A candle with ``end_period_ts = T`` covers ``(T - 60, T]``; the grid row at
  ``T`` is the candle ending at ``T``, its ``yes_bid_close_dollars`` / ``yes_ask_close_dollars``
  in exact cents (``crypto_backfill.dollars_to_cents_exact``). The candle ending at or after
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
  fillable trade wins). :func:`run_rule` runs it through ``hunt.run_rule`` and refuses
  ``PARTITION_EXPOSURE`` if two fills ever land on one event. The catalog rules, the
  statistic and ``hunt.run_rule`` are untouched: the adapter lives here, keyed by the view.
* **Outcomes.** ``venue_result`` ``yes`` / ``no`` -> ``YES`` / ``NO`` (``venue_determination``
  rows, ``domain='crypto'``); anything else is unsettled and counted.
  ``build_view(..., verdicts=None)`` is outcome-blind: it reads the PRIOR event's settled
  YES rung (public before every decision it keeps) and nothing of this event's outcome.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sibyl.research import hunt, hunt_weather
from sibyl.research.crypto_backfill import dollars_to_cents_exact

Row = dict[str, Any]

DOMAIN = "crypto"
#: v1 population: an event whose venue close - open is exactly this (§8 A6).
HOURLY_S = 3600
#: The proposed grid (v4's 5-minute grid, plan §1).
CADENCE_S_DEFAULT = 300
#: One-minute candles: ``end_period_ts = T`` covers (T - 60, T].
CANDLE_PERIOD_S = 60
#: The refusal code of a second trade on one event (one exposure unit per event).
PARTITION_EXPOSURE = "PARTITION_EXPOSURE"
_SIDES = {"yes": "YES", "no": "NO"}
_STRIKES = {"between": ("floor_strike", "cap_strike"), "less": ("cap_strike",),
            "greater": ("floor_strike",)}  # fmt: skip


@dataclass
class CryptoView:
    book: hunt.Book
    outcomes: dict[str, str]
    census: dict[str, int] = field(default_factory=dict)
    #: ticker -> event_ticker for every listed market (the exposure unit).
    event_of: dict[str, str] = field(default_factory=dict)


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
    settled_at: datetime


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
    """The prior event's anchor from its ONE YES rung (``expiration_value`` and
    ``settlement_ts``), or the reason it has none: ``anchor_yes_not_one`` (zero or several
    YES rungs) or ``anchor_unparsable``. Never read from any other rung."""
    yes = [m for m in prior_markets if str(m.get("result") or "").strip().lower() == "yes"]
    if len(yes) != 1:
        return "anchor_yes_not_one"
    value = _dec(yes[0].get("expiration_value"))
    if value is None:
        return "anchor_unparsable"
    try:
        settled = _ts(yes[0].get("settlement_ts"), "settlement_ts")
    except hunt.SpecRefused:
        return "anchor_unparsable"
    return Anchor(value, settled)


def population(rungs: Sequence[Rung], anchor: Decimal, k_bands: int) -> frozenset[str]:
    """The tickers in population: both tails, always, and each ``between`` band at most
    ``k_bands`` bands from the anchor (the band containing it is 0; the nearest band wholly
    below or wholly above it is 1). A function of the strike geometry and the PRIOR
    event's anchor only."""
    bands = sorted((r for r in rungs if r.strike_type == "between"),
                   key=lambda r: (r.floor, r.ticker))  # fmt: skip
    below = [r for r in bands if r.cap is not None and r.cap < anchor]
    above = [r for r in bands if r.floor is not None and r.floor > anchor]
    keep = {r.ticker for r in rungs if r.strike_type != "between"}
    for i, r in enumerate(reversed(below), start=1):
        if i <= k_bands:
            keep.add(r.ticker)
    for i, r in enumerate(above, start=1):
        if i <= k_bands:
            keep.add(r.ticker)
    keep |= {r.ticker for r in bands if r not in below and r not in above}
    return frozenset(keep)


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


def _int(raw: Any, what: str, lo: int) -> int:
    if type(raw) is not int or raw < lo:
        raise hunt.SpecRefused(f"{what} {raw!r} is not an int >= {lo}")
    return raw


def build_view(
    spec: Mapping[str, Any],
    markets: Iterable[Mapping[str, Any]],
    candles: Iterable[Mapping[str, Any]],
    verdicts: Iterable[Mapping[str, Any]] | None,
    *,
    k_bands: int,
    cadence_s: int = CADENCE_S_DEFAULT,
) -> CryptoView:
    """The book (and, given ``verdicts``, the outcomes) from backfill-store-shaped rows.
    ``k_bands`` and ``cadence_s`` are recorded in the census. Pure and deterministic."""
    check_spec(spec)
    k = _int(k_bands, "k_bands", 0)
    cadence = _int(cadence_s, "cadence_s", CANDLE_PERIOD_S)
    if cadence % CANDLE_PERIOD_S or cadence > HOURLY_S:
        raise hunt.SpecRefused(f"cadence_s {cadence} is not a whole number of minutes <= 1 h")
    census: dict[str, int] = {"k_bands": k, "cadence_s": cadence}
    events = _events(markets)
    event_of = {r.ticker: e.event for e in events.values() for r in e.rungs}

    hourly = {n: e for n, e in events.items()
              if (e.close_ts - e.open_ts).total_seconds() == HOURLY_S}  # fmt: skip
    _count(census, "excluded_event:not_hourly", len(events) - len(hourly))
    closing: dict[tuple[str, datetime], list[_Event]] = {}
    for e in hourly.values():
        closing.setdefault((e.series, e.close_ts), []).append(e)

    kept: dict[str, tuple[_Event, frozenset[str], datetime]] = {}
    for name in sorted(hourly):
        e = hourly[name]
        priors = closing.get((e.series, e.open_ts), [])
        if len(priors) != 1:
            _count(
                census, f"dropped_event:{'no_prior_hourly' if not priors else 'prior_ambiguous'}"
            )
            continue
        anchor = prior_anchor(priors[0].markets)
        if isinstance(anchor, str):
            _count(census, f"dropped_event:{anchor}")
            continue
        kept[name] = (e, population(e.rungs, anchor.value, k), anchor.settled_at)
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
        grid[(ticker, at)] = _snapshot(c, ticker, at)

    decisions: list[hunt.Decision] = []
    used: list[hunt.Snapshot] = []
    for name in sorted(kept):
        e, pop, settled_at = kept[name]
        t_epoch = (int(e.open_ts.timestamp()) // cadence + 1) * cadence
        while t_epoch < e.close_ts.timestamp():
            t = datetime.fromtimestamp(t_epoch, tz=UTC)
            t_epoch += cadence
            tickers = tuple(sorted(tk for tk in pop if (tk, t) in grid))
            if not tickers:
                _count(census, "grid_instant_no_quote")
                continue
            if t < settled_at:
                _count(census, "dropped_before_prior_settlement")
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
    return CryptoView(hunt.Book.build(decisions, used), outcomes, census, event_of)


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


def run_rule(
    spec: Mapping[str, Any], rule: hunt.Rule, view: CryptoView, *, census: dict[str, int]
) -> list[hunt.Fill]:
    """Every fill of ``rule`` on the view, one exposure unit per event (:func:`exposure_rule`
    under the spec's ``pick_one``), through ``hunt.run_rule`` at the spec's freshness cap,
    buffer, size and trigger fill. Refuses ``PARTITION_EXPOSURE`` if any event fills twice."""
    check_spec(spec)
    pick = str(spec["trade_rule"]["pick_one"])
    fills = hunt.run_rule(
        exposure_rule(rule, view.event_of, pick, census), view.book,
        quote_max_age_s=hunt.quote_max_age(spec), census=census, buffer=hunt.spec_buffer(spec),
        declared_size=hunt.declared_size(spec), size_unverified=hunt.size_unverified(spec),
        fill_at_trigger=hunt.fills_at_trigger(spec),
    )  # fmt: skip
    per_event: dict[str, int] = {}
    for f in fills:
        event = view.event_of.get(f.ticker, f.ticker)
        per_event[event] = per_event.get(event, 0) + 1
    twice = sorted(e for e, n in per_event.items() if n > 1)
    if twice:
        raise hunt.SpecRefused(f"{PARTITION_EXPOSURE}: events {twice} fill more than once")
    return fills


def write_view(view: CryptoView, out_dir: Path, *, with_outcomes: bool = False) -> dict[str, Path]:
    """The weather view's files (:func:`hunt_weather.write_view`, ``run_spec.load_book``'s
    schema) for this view."""
    return hunt_weather.write_view(
        hunt_weather.WeatherView(view.book, view.outcomes, view.census), out_dir,
        with_outcomes=with_outcomes,
    )  # fmt: skip
