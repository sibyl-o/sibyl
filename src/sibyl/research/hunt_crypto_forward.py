"""The crypto FORWARD quote source, ``crypto_book_replay`` (crypto plan step 6, §1 FORWARD).

``scripts/hunt/crypto_book_extract.py`` replays the crypto recorder's parquet on gmk
(:mod:`sibyl.research.weather_v4.book_replay`, the v4 replay) into an extract. This module
turns that extract, plus the venue's verdicts, into the rows TRAIN's own view builder reads
(:func:`sibyl.research.hunt_crypto.build_view`: market rows and candle-shaped rows), so a
forward look is built by the SAME function as TRAIN, with the same population, anchor and
close-overlap exclusion. Pure: no I/O but :func:`read_extract`, no clock, no database.

* **Which events (the selection is the venue's full ladder).** An event is in only when the
  recorder verified its ladder: at least one ``partition_check`` for it, every one ``ok``,
  all listing ONE ticker set, and the recorder's discovery holds a venue market object for
  every ticker of that set. Its rows then declare ``selection_rule = all_rungs``
  (``hunt_crypto.RULE_ALL``, ``selection_version`` 2, no writer anchor), and ``build_view``
  computes the ±``k_bands`` population itself with ``hunt_crypto.population``, the
  function TRAIN's stamped path uses (one function, two data sources). Any other event is
  dropped here and counted (``forward_partition_unverified``,
  ``forward_ladder_incomplete``), never stamped.
* **Market rows** carry the venue market object's own fields (``strike_type``,
  ``floor_strike``, ``cap_strike``, ``open_time``, ``close_time``), never parsed from a
  ticker, the partition check's ``series``, and from the venue's verdict rows
  (``venue_determination``, ``domain='crypto'``, finalized) the ``result`` and
  ``expiration_value`` that ``hunt_crypto.prior_anchor`` reads off a PRIOR event's YES rung.
  ``settlement_ts`` is the venue's own string for that market, from the determination
  capture's completion log (the extract's ``D`` lines; verbatim, never made up), or None
  when unknown. The forward look builds with ``build_view(require_settlement_ts=True)``:
  a prior whose YES rung's instant is unknown drops its dependent event
  (``anchor_settlement_unknown``), and one that settled after close +
  ``ANCHOR_PUBLIC_LAG_S`` drops it as TRAIN does (``anchor_settled_late``, tau 2026-10-28).
* **Candle rows.** A grid quote at ``T`` (a multiple of ``cadence_s`` on the UTC epoch)
  becomes the row ``build_view`` reads as "the candle ending at ``T``": ``end_period_ts =
  T``, ``period_interval`` 1, ``has_bid`` / ``has_ask`` and the EXACT dollar strings (six
  decimals, the replay's micro-dollars: never rounded here, so ``build_view``'s own candle
  loop sees a sub-cent price (``is_subpenny``) and drops it, ``subpenny_quote``, as for TRAIN). An
  empty side is a placeholder (``has_*`` false), which the view turns into ``None``. A
  missing quote (the replay had no provably current book) is NO row, counted by the view as
  ``missing_grid_quote``, never filled. Only quotes inside the look are rows: ``T``
  strictly after the forward charge's registration (``after``) and on an ET day in
  ``[lo, hi]`` (:func:`hunt.hunt_day`).
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.research import hunt, hunt_crypto
from sibyl.research.hunt_crypto_split import ROUTE_FORWARD, CryptoSplit, load_crypto_split

NS = 1_000_000_000
MICRO_PER_DOLLAR = 1_000_000
_STAMP_NONE = ("rungs_band", "anchor_event", "anchor_value", "anchor_source", "anchor_public_ts")


class ExtractError(ValueError):
    """The extract cannot be read honestly (a malformed line, two venue objects for one
    ticker)."""


@dataclass(frozen=True)
class GridQuote:
    ticker: str
    at_ns: int
    yes_bid: int | None  # micro-dollars; None: that side of the book is empty
    yes_ask: int | None


@dataclass
class Extract:
    grid: list[GridQuote] = field(default_factory=list)
    markets: dict[str, dict[str, Any]] = field(default_factory=dict)
    checks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)
    #: event -> its ``D`` line: ``settlement_ts`` ({ticker: the venue's string, or None})
    #: and ``yes_ticker`` (the capture's one YES market, or None)
    settlement: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class ForwardRows:
    markets: list[dict[str, Any]]
    candles: list[dict[str, Any]]
    census: dict[str, int] = field(default_factory=dict)


def _micro(raw: str, line: int) -> int | None:
    if raw == "":
        return None
    try:
        v = int(raw)
    except ValueError:
        raise ExtractError(f"line {line}: {raw!r} is not an integer micro-dollar") from None
    if not 0 <= v <= MICRO_PER_DOLLAR:
        raise ExtractError(f"line {line}: {v} is not a price in [0, 1] dollars")
    return v


def parse_extract(lines: Iterable[str]) -> Extract:
    """An extract's lines (``G`` / ``M`` / ``C`` / ``S``; see crypto_book_extract.py)."""
    ex = Extract()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\n")
        if not line:
            continue
        tag, _, body = line.partition(",")
        if tag == "G":
            parts = body.split(",")
            if len(parts) != 5:
                raise ExtractError(f"line {n}: a G line has 5 fields, not {len(parts)}")
            try:
                at_ns = int(parts[1])
            except ValueError:
                raise ExtractError(f"line {n}: at_ns {parts[1]!r}") from None
            ex.grid.append(GridQuote(parts[0], at_ns, _micro(parts[2], n), _micro(parts[3], n)))
        elif tag in ("M", "C", "S", "D"):
            try:
                obj = json.loads(body, parse_float=str)  # the venue's strike text, exactly
            except ValueError:
                raise ExtractError(f"line {n}: a {tag} line is not JSON") from None
            if not isinstance(obj, dict):
                raise ExtractError(f"line {n}: a {tag} line is not an object")
            if tag == "M":
                ticker = str(obj.get("ticker") or "")
                if not ticker:
                    raise ExtractError(f"line {n}: a market object with no ticker")
                if ex.markets.setdefault(ticker, obj) != obj:
                    raise ExtractError(f"line {n}: two venue objects for {ticker}")
            elif tag == "C":
                ex.checks.setdefault(str(obj.get("event_ticker")), []).append(obj)
            elif tag == "D":
                event, smap = str(obj.get("event") or ""), obj.get("settlement_ts")
                if not event or not isinstance(smap, dict):
                    raise ExtractError(f"line {n}: a D line names no event and settlement_ts")
                rec = {"settlement_ts": smap, "yes_ticker": obj.get("yes_ticker")}
                if ex.settlement.setdefault(event, rec) != rec:
                    raise ExtractError(f"line {n}: two settlement records for {event}")
            else:
                if ex.stats:
                    raise ExtractError(f"line {n}: a second S line")
                ex.stats = obj
        else:
            raise ExtractError(f"line {n}: unknown line tag {tag!r}")
    return ex


def extract_stats(path: Path) -> dict[str, Any]:
    """The extract's ``S`` line (its counters and range) without parsing the rest; ``{}``
    when it has none. ExtractError on a malformed or second ``S`` line."""
    found: list[dict[str, Any]] = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("S,"):
                found.append(parse_extract([line]).stats)
    if len(found) > 1:
        raise ExtractError(f"{len(found)} S lines")
    return found[0] if found else {}


def read_extract(path: Path) -> Extract:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return parse_extract(fh)


def _count(census: dict[str, int], key: str, n: int = 1) -> None:
    census[key] = census.get(key, 0) + n


def _ladder(checks: list[dict[str, Any]]) -> tuple[str, frozenset[str]] | None:
    """The event's verified ``(series, tickers)``: every check ok, one series, one set."""
    if not checks or not all(c.get("ok") is True for c in checks):
        return None
    sets = {frozenset(map(str, c.get("tickers") or ())) for c in checks}
    series = {str(c.get("series")) for c in checks}
    if len(sets) != 1 or len(series) != 1:
        return None
    tickers = sets.pop()
    return (series.pop(), tickers) if tickers else None


def _dollars(micro: int) -> str:
    """The exact dollar string of a micro-dollar price (six decimals, never rounded)."""
    return f"{micro // MICRO_PER_DOLLAR}.{micro % MICRO_PER_DOLLAR:06d}"


def _verdicts(rows: Iterable[Mapping[str, Any]]) -> dict[str, tuple[str, str]]:
    """ticker -> (result, expiration_value) from finalized verdict rows; two different
    finalized answers for one ticker refuse."""
    out: dict[str, tuple[str, str]] = {}
    for v in rows:
        if str(v.get("venue_status") or "").strip().lower() != "finalized":
            continue
        ticker = str(v["ticker"])
        got = (str(v.get("venue_result") or ""), str(v.get("venue_expiration_value") or ""))
        if out.setdefault(ticker, got) != got:
            raise hunt.SpecRefused(f"ticker {ticker} has two finalized venue answers")
    return out


def _settlement(
    ex: Extract, answers: Mapping[str, tuple[str, str]], census: dict[str, int]
) -> dict[str, dict[str, Any]]:
    """event -> {ticker: the venue's settlement_ts string} for each event whose record (a)
    lists exactly the recorder's verified ladder (else ``forward_settlement_set_mismatch``;
    a record of an event the extract holds no verified ladder for is skipped, uncounted)
    and (b) names as its one YES market the SAME ticker the venue_determination verdicts
    settle YES (tau 2026-10-28: the anchor's value comes from the verdicts and its time from
    the capture's log; never one rung's value with another's time; else
    ``forward_settlement_yes_mismatch``). A record that fails is unused: build_view
    (``require_settlement_ts=True``) then drops the dependent event as unknown. An event
    neither source has settled yet is unused without a count. Otherwise build_view reads the
    prior YES rung's REAL instant and drops a late one (``anchor_settled_late``) as TRAIN."""
    out: dict[str, dict[str, Any]] = {}
    for event, rec in ex.settlement.items():
        smap, yes = rec["settlement_ts"], rec.get("yes_ticker")
        ladder = _ladder(ex.checks.get(event, []))
        if ladder is None:
            # an event the recorder never verified in this extract (the log holds every
            # finished event, most outside the extract's range): not a mismatch, unused
            continue
        if set(smap) != set(ladder[1]):
            _count(census, "forward_settlement_set_mismatch")
            continue
        det = sorted(t for t in ladder[1] if answers.get(t, ("", ""))[0].strip().lower() == "yes")
        if not det and yes is None:
            continue
        if det != [yes]:
            _count(census, "forward_settlement_yes_mismatch")
            continue
        out[event] = {str(k): (v if isinstance(v, str) and v else None) for k, v in smap.items()}
    return out


def forward_rows(
    ex: Extract, verdicts: Iterable[Mapping[str, Any]], *, cadence_s: int, lo: str, hi: str,
    after: datetime | None, split: CryptoSplit | None = None,
) -> ForwardRows:  # fmt: skip
    """``build_view``'s market and candle rows from the extract, inside the look. Every
    market row must be FORWARD-dated (``hunt_crypto.assert_train_only(family="forward")``
    under ``split``, default the committed one): a row the split routes TRAIN or HOLDOUT
    refuses the rows (``TrainOnlyRefused``, a ``SpecRefused``)."""
    census: dict[str, int] = {}
    answers = _verdicts(verdicts)
    settled = _settlement(ex, answers, census)
    markets: list[dict[str, Any]] = []
    event_of: dict[str, str] = {}
    for event in sorted(ex.checks):
        ladder = _ladder(ex.checks[event])
        if ladder is None:
            _count(census, "forward_partition_unverified")
            continue
        series, tickers = ladder
        objs = [ex.markets.get(t) for t in sorted(tickers)]
        if any(o is None or o.get("event_ticker") != event for o in objs):
            _count(census, "forward_ladder_incomplete")
            continue
        for o in objs:
            assert o is not None
            ticker = str(o["ticker"])
            result, value = answers.get(ticker, ("", ""))
            row = {**{k: o.get(k) for k in ("ticker", "event_ticker", "strike_type",
                                            "floor_strike", "cap_strike", "open_time",
                                            "close_time")},
                   "series": series, "result": result, "expiration_value": value,
                   "settlement_ts": settled.get(event, {}).get(ticker), "candles_pulled": True,
                   "selection_rule": hunt_crypto.RULE_ALL,
                   "selection_version": hunt_crypto.SELECTION_VERSION,
                   **dict.fromkeys(_STAMP_NONE)}  # fmt: skip
            markets.append(row)
            event_of[ticker] = event
    census["forward_events"] = len({m["event_ticker"] for m in markets})
    hunt_crypto.assert_train_only((), markets, split if split is not None else load_crypto_split(),
                                  family=ROUTE_FORWARD)  # fmt: skip

    candles: list[dict[str, Any]] = []
    for q in ex.grid:
        owner = event_of.get(q.ticker)
        if owner is None:
            _count(census, "forward_quote_out_of_population")
            continue
        if q.at_ns % NS or (q.at_ns // NS) % cadence_s:
            _count(census, "forward_quote_off_grid")
            continue
        t = q.at_ns // NS
        at = datetime.fromtimestamp(t, tz=UTC)
        if (after is not None and not at > after) or not lo <= hunt.hunt_day(at) <= hi:
            _count(census, "forward_quote_outside_look")
            continue
        candles.append({
            "ticker": q.ticker, "event_ticker": owner, "end_period_ts": t, "period_interval": 1,
            "has_bid": q.yes_bid is not None, "has_ask": q.yes_ask is not None,
            "yes_bid_close_dollars": None if q.yes_bid is None else _dollars(q.yes_bid),
            "yes_ask_close_dollars": None if q.yes_ask is None else _dollars(q.yes_ask),
        })  # fmt: skip
    census["forward_quotes"] = len(candles)
    return ForwardRows(markets, candles, census)
