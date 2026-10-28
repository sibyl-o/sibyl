"""Historical backfill of settled Kalshi crypto hourly events (KXBTC, KXETH): the full ladder
and per-minute candles, as parquet files (research only; the ADR-032 hunt's TRAIN data).

WHY. The forward recorder and the determination capture only see events from the day they
were switched on. The hunt needs months of settled ladders with the book's path through each
hour, and the venue keeps both: live endpoints for recent events, ``/historical/…`` for
events settled before its cutoff (``GET /historical/cutoff`` said 2026-08-28T00:00:00Z on
2026-10-27). This module reads both, GET only, public and unauthenticated, and writes files.
No table, no migration, no timer.

THE ENDPOINTS (probed 2026-10-27; exactly four paths, :func:`guard_url`):
- ``GET /markets?event_ticker=<E>&limit=200[&cursor=]``: the live listing. An ARCHIVED event
  answers 200 with ``{"cursor": "", "markets": []}``, not a 404.
- ``GET /historical/markets?event_ticker=<E>&limit=200[&cursor=]``: the archive listing, asked
  only when the live listing came back empty.
- ``GET /series/<S>/markets/<T>/candlesticks?start_ts=&end_ts=&period_interval=``: live
  candles. An archived market answers 404 ``not_found``; the backfill then asks the archive.
- ``GET /historical/markets/<T>/candlesticks?start_ts=&end_ts=&period_interval=``: archive
  candles, asked directly for a market the archive listing returned.
One request per market (a batch ``/markets/candlesticks?market_tickers=a,b`` works live but
its ``/historical`` twin 404s; batching the live path is a future optimization, not done).

THE TWO CANDLE SCHEMAS. Live candles carry ``open_interest_fp``, ``volume_fp`` and
``*_dollars`` sub-keys (``price`` may be ``{}``); archive candles carry ``open_interest``,
``volume`` and bare ``open/high/low/close`` sub-keys (``price.*`` may be null).
:func:`normalize_candles` maps both onto ONE row shape (:data:`CANDLE_SCHEMA`), values kept as
the venue's verbatim decimal strings (never float). A missing required key, an unknown key or a
value of the wrong type is :class:`SchemaDrift` and fails THAT event loudly; it is never
silently dropped or defaulted.

UNITS. Every price column is a DOLLAR string and says so: ``yes_bid_{open,high,low,close}_dollars``,
``yes_ask_{open,high,low,close}_dollars``, ``price_{open,high,low,close,mean,previous}_dollars``
(``'0.4500'`` is 45 cents; the venue may quote sub-cent, so the string is kept lossless).
:func:`dollars_to_cents_exact` is the ONE conversion to integer cents: it raises on a sub-cent
remainder instead of rounding. ``volume`` and ``open_interest`` are CONTRACT counts (decimal
strings, the live ``*_fp`` fixed-point fields), never dollars.

PLACEHOLDERS (``has_bid``, ``has_ask``). With no resting bid the venue reports the YES bid as
``0`` and with no resting ask the YES ask as ``1`` (one dollar); those are placeholders, not
quotes. Each row carries ``has_bid = yes_bid_close_dollars != 0`` and ``has_ask =
yes_ask_close_dollars != 1`` (Decimal comparison, so ``'0.0000'`` and ``'1.0000'`` count), judged
on the CLOSE because a row is the minute's end state; open/high/low may still touch a
placeholder inside a minute whose close has a real quote. The verbatim values are kept. A
missing or null ``yes_bid``/``yes_ask`` object (or sub-key) is never read as "no quote": it is
:class:`SchemaDrift`.

THE STORE (``root``; the script's ``--root`` default is gmk's ``data/crypto_backfill``)::

    markets/<SERIES>/<EVENT>.parquet   one row per listed market: the FULL ladder, always
    candles/<SERIES>/<EVENT>.parquet   one row per (ticker, end_period_ts) pulled
    events.jsonl                       non-complete outcomes and partition anomalies
    backfill.lock                      the single-flight lock (the script's)

Each file is written atomically (a temp file in the same directory, fsync, ``os.replace``).
The candles file is written FIRST and the markets file LAST, so the markets file's presence
and its per-market ``candles_pulled`` flags are the completion record. When a run is about to
replace rows a stored market claims (another period, or an unverified claim), it first rewrites
the markets file with those claims withdrawn, so no crash point leaves the markets file
claiming rows the candles file no longer holds.

THE INVARIANT (checked, not trusted). A market row with ``candles_pulled`` true claims
``candle_count`` rows at ``candle_period`` in the candles file; :meth:`BackfillStore.state`
counts the candles file's rows per ``(ticker, period_interval)`` and a claim holds only when
the count EQUALS ``candle_count`` (an archived far rung can legitimately hold 0 rows; its
claim is ``candle_count`` 0 and still checkable). A claim that fails is UNVERIFIED: the event
is not complete; the next run redoes only the affected rungs (no listing) when the filter
selects them, and withdraws the claim (``candle_skip_reason`` ``candles_unverified``, its rows
dropped) when it does not.

COMPLETE. An event is complete FOR A FILTER (rung count, candle period) when both files exist,
every ``candles_pulled`` claim verifies, and every market the filter selects (recomputed from
the stored ladder) has a verified claim at that period. A re-run skips complete events with
ZERO requests. A
run with a WIDER rung filter asks no listing (a finalized ladder does not change): it pulls
only the newly selected markets' candles, adds their rows to the candles file, and rewrites
the markets file's flags. An event interrupted before its markets file was written has no
completion record and is redone whole.

ONE PERIOD PER EVENT. A candles file never mixes periods. A run at another ``period`` than an
event's stored candles does NOT touch it: the event is ``period_mismatch`` (zero requests,
nothing written, exit 6), so a quick hourly run cannot silently discard the per-minute TRAIN
data. ``replace_period=True`` (``--replace-period``) drops every stored row of the other
period, resets those markets' flags (``candle_skip_reason`` ``period_replaced``) and pulls the
selected markets at the new period. Consumers may still filter on ``period_interval``.

THE RUNG FILTER (default on). Candles are pulled only for the ``rungs`` markets nearest the
money, plus every market that settled YES. "Nearest" is the Decimal distance from the event's
settlement scalar (``expiration_value``, the venue's index average, e.g. ``"64936.59"``; the
``settlement_value_dollars`` field is the contract's 0/1 payout, not the scalar) to each
rung's strike interval: ``between`` ``[floor, cap]`` (0 inside), ``less`` ``(-inf, cap)``,
``greater`` ``(floor, +inf)``; ties broken by ticker. ``rungs=None`` is the full ladder. The
FULL ladder is always stored in ``markets/`` (strike fields included) so the partition stays
checkable; each row says ``candles_pulled`` and, when false, ``candle_skip_reason``.

OUTCOMES (``events.jsonl``, one JSON line each, append-only, a torn last line ignored):
- ``pending``: a listed market is not ``finalized`` yet. Nothing written; asked again.
- ``unlisted``: neither listing has the event. TERMINAL: later runs skip it unless asked to
  retry (an hour the venue never listed does not appear later).
- ``error``: an HTTP status (not 200, not the live-candle 404), a network error, a body that is
  not JSON, a truncated listing, a market not keyed under the event. Nothing written; asked
  again. Network errors and 5xx count toward the breaker.
- ``drift``: :class:`SchemaDrift` in the listing or a candle response. Nothing written; asked
  again (loudly, every run, until the code learns the new shape).
- ``anomalous_partition``: every market finalized but not exactly one YES
  (:func:`~sibyl.research.crypto_determinations.partition_verdict`). The data IS stored and
  the event is complete (re-asking cannot change what the venue finalized); the line is the
  audit record, written once, when the event is stored.
- ``over_budget``: with the full ladder, the listing returned more markets than the reserve
  allowed; no candle asked, nothing written, the run stops at the cap.
- ``period_mismatch``: the event's candles are stored at another period (ONE PERIOD PER
  EVENT). Zero requests, nothing written; asked again (and refused again) every run until the
  period matches or ``--replace-period`` is passed.

TRAFFIC. GET only through :class:`BackfillClient`: one request in flight, at least the run's
gap between the starts of two requests (``throttle_s``, default :data:`DEFAULT_THROTTLE_S`
= 3 s, never below :data:`MIN_THROTTLE_S`), a hard per-run request budget it refuses to
exceed, and an allowlist checked before any I/O. The venue's unauthenticated limit is
undocumented and far below the authenticated Basic figure: on gmk the public historical path
answered 429 after 30 requests at 5 req/s (2026-10-27, run 1), and the public live-candles
endpoint after about 75 requests at 1 req/s, while 8-10 s gaps drew only rare 429s
(2026-10-28, run 2). So the client paces conservatively and ADAPTS.

429 (the venue: token buckets, "no penalty or cooldown", "apply exponential backoff", no
Retry-After sent today). The client retries THE SAME request after a wait: the response's
``Retry-After`` (delta-seconds or an HTTP-date) when present and parseable, else
:func:`backoff_s` (30, 60, 120, 240 s ..., capped at :data:`MAX_BACKOFF_S`). After every 429
the run's gap doubles (capped at :data:`MAX_GAP_S`, never lowered) for the rest of the run.
``max_429_retries`` counts RETRIES: the (N+1)-th CONSECUTIVE 429 raises :class:`RateLimited`
(the run stops; the
script writes the BACKFILL's own trip file, never the capture's); any non-429 response resets
the count; a ``Retry-After`` longer than :data:`MAX_BACKOFF_S` also stops (never waited out,
never cut short). Every GET, a 429'd one included, counts against the budget: a retry the
budget cannot pay for raises :class:`BudgetExhausted` without waiting (the event is left
unwritten and redone next run, as at the cap). A run never
STARTS an event whose worst-case request count (:func:`event_reserve`: every listing page,
and two candle GETs per live-listed market since a live 404 is followed by the archive)
exceeds the remaining budget, and asks no candle once the listing shows the event's candles
cannot fit. No auth, no signer, no order client: no exchange-client package is imported.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import pyarrow as pa
import pyarrow.parquet as pq

from sibyl.civil import Basis
from sibyl.research.crypto_determinations import (
    DEFAULT_MARGIN,
    MIN_THROTTLE_S,
    PARTITION_ANOMALOUS,
    PARTITION_PENDING,
    partition_verdict,
    planned_events,
)

SERIES: tuple[str, ...] = ("KXBTC", "KXETH")
#: 3 s, measured (gmk, run 2, 2026-10-28): the public live-candles endpoint answered 429 after
#: about 75 requests at 1 req/s, while 8-10 s gaps drew only rare 429s.
DEFAULT_THROTTLE_S = 3.0
#: How many times a 429 is waited out and retried in a row; the next 429 stops the run.
DEFAULT_MAX_429_RETRIES = 4
#: The first no-Retry-After backoff; it doubles per consecutive 429, up to MAX_BACKOFF_S.
BACKOFF_BASE_S = 30.0
MAX_BACKOFF_S = 600.0
#: The adaptive inter-request gap never rises above this (nor below the run's throttle).
MAX_GAP_S = 10.0
DEFAULT_MAX_REQUESTS = 2000
#: The ceiling ``--max-requests`` cannot exceed.
MAX_REQUESTS_CEILING = 10_000
DEFAULT_RUNGS = 10
DEFAULT_PERIOD = 1
PERIODS: tuple[int, ...] = (1, 60)
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3
PAGE_LIMIT = 200
#: Listing pages per path: 3 x 200 = 600 markets. A cursor still open after that is an error.
MAX_PAGES = 3
#: Worst-case listing GETs per event: every page of the live path and of the archive path.
LISTING_RESERVE = 2 * MAX_PAGES
#: Markets per event, for the full-ladder reserve and the plan's ESTIMATE only (never a
#: bound on what is stored). KXBTC: 80 on KXBTC-26OCT2417 (the 2026-10-27 probe); the
#: determination capture quotes 188 (KXBTC) and 300 (KXETH) from the scope's ledger.
MARKETS_PER_EVENT: dict[str, int] = {"KXBTC": 188, "KXETH": 300}

_HOST = "api.elections.kalshi.com"
BASE_URL = f"https://{_HOST}/trade-api/v2"
_PREFIX = "/trade-api/v2"
_SERIES_ALT = "|".join(SERIES)
# Always used with ``fullmatch`` (``$`` would accept a trailing newline).
_EVENT_RE = re.compile(rf"(?:{_SERIES_ALT})-[0-9]{{2}}[A-Z]{{3}}[0-9]{{4}}")
_TICKER_RE = re.compile(rf"((?:{_SERIES_ALT})-[0-9]{{2}}[A-Z]{{3}}[0-9]{{4}})-[A-Z0-9.]+")
_EPOCH_RE = re.compile(r"[0-9]+")
_LISTING_PATHS = (f"{_PREFIX}/markets", f"{_PREFIX}/historical/markets")
_LIVE_CANDLES = re.compile(rf"{_PREFIX}/series/([A-Z0-9]+)/markets/([^/]+)/candlesticks")
_HIST_CANDLES = re.compile(rf"{_PREFIX}/historical/markets/([^/]+)/candlesticks")
_LISTING_PARAMS = frozenset({"event_ticker", "limit", "cursor"})
_CANDLE_PARAMS = frozenset({"start_ts", "end_ts", "period_interval"})
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

LIVE = "live"
HISTORICAL = "historical"

OUT_PENDING = "pending"
OUT_UNLISTED = "unlisted"
OUT_ERROR = "error"
OUT_DRIFT = "drift"
OUT_ANOMALOUS = "anomalous_partition"
OUT_OVER_BUDGET = "over_budget"
OUT_PERIOD_MISMATCH = "period_mismatch"

SKIP_NOT_NEAR = "not_near_money"
SKIP_PERIOD_REPLACED = "period_replaced"
SKIP_UNVERIFIED = "candles_unverified"


# ── errors ─────────────────────────────────────────────────────────────────────────────────


class ForbiddenRequest(Exception):
    """A URL outside the allowlist. Raised before the inner client sees it."""


class RateLimited(Exception):
    """The venue kept answering 429 (once more after ``max_429_retries`` retries, or a
    Retry-After longer
    than :data:`MAX_BACKOFF_S`). The run stops."""


class BudgetExhausted(Exception):
    """The per-run request budget is spent; the client refuses the next GET."""


class EventError(Exception):
    """An event-level failure: nothing of the event is written."""

    outcome = OUT_ERROR

    def __init__(self, reason: str, *, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


class SchemaDrift(EventError):
    """A venue object without a required key, with an unknown key, or a wrong-typed value."""

    outcome = OUT_DRIFT


class CorruptLog(Exception):
    """A line of the events log other than its last is not a record."""


# ── the calendar ───────────────────────────────────────────────────────────────────────────


def events_in_range(
    series: Iterable[str],
    *,
    start: date,
    end: date,
    now: datetime,
    margin: timedelta = DEFAULT_MARGIN,
    order: str = "newest",
) -> list[str]:
    """Every event of ``series`` whose close falls on an ET civil date in ``[start, end]`` and is
    at least ``margin`` in the past, newest first (``order="newest"``) or oldest first. The
    tickers come from :func:`~sibyl.research.crypto_determinations.planned_events`."""
    if order not in ("newest", "oldest"):
        raise ValueError(f"order must be newest or oldest, not {order!r}")
    if end < start:
        raise ValueError("end is before start")
    series = list(series)
    for s in series:
        if s not in SERIES:
            raise ValueError(f"series {s!r} is not one of {SERIES}")
    zone = Basis.KALSHI_ET.zone
    since = datetime.combine(start, dtime(0), tzinfo=zone).astimezone(UTC)
    end_excl = datetime.combine(end + timedelta(days=1), dtime(0), tzinfo=zone).astimezone(UTC)
    # planned_events keeps t with t + margin <= its now: bounding its now at
    # end_excl - 1h + margin keeps every close <= the last hour of ``end``.
    upper = min(now.astimezone(UTC), end_excl - timedelta(hours=1) + margin)
    out = planned_events(series, since=since, now=upper, margin=margin)
    out.sort(key=event_sort_key, reverse=(order == "newest"))
    return out


def event_sort_key(event: str) -> tuple[int, int, int, int, str]:
    """``(yy, month, day, hour, series)`` from ``<S>-<YY><MON><DD><HH>``: chronological."""
    if not _EVENT_RE.fullmatch(event):
        raise ValueError(f"not an hourly event ticker: {event!r}")
    series, code = event.split("-")
    return (int(code[:2]), _MONTHS.index(code[2:5]) + 1, int(code[5:7]), int(code[7:9]), series)


def series_of(event: str) -> str:
    return event.split("-", 1)[0]


# ── the allowlist ──────────────────────────────────────────────────────────────────────────


def _event_of_ticker(ticker: str) -> str | None:
    m = _TICKER_RE.fullmatch(ticker)
    return m.group(1) if m else None


def guard_url(url: str) -> str:
    """``url`` iff it is one of the four allowed GETs with exactly its allowed parameters (a
    listing's ``limit`` is exactly :data:`PAGE_LIMIT`; timestamps are ASCII digits), for
    an event (or a market under an event) of an allowed series. Raises :class:`ForbiddenRequest`
    otherwise. Never does I/O."""
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    keys = [k for k, _ in pairs]
    params = dict(pairs)
    if (
        parts.scheme != "https"
        or parts.netloc != _HOST
        or parts.fragment
        or len(keys) != len(set(keys))
    ):
        raise ForbiddenRequest(url)
    path = parts.path
    if path in _LISTING_PATHS:
        if (
            not set(keys) <= _LISTING_PARAMS
            or not _EVENT_RE.fullmatch(params.get("event_ticker", ""))
            or params.get("limit") != str(PAGE_LIMIT)
        ):
            raise ForbiddenRequest(url)
        return url
    live = _LIVE_CANDLES.fullmatch(path)
    hist = _HIST_CANDLES.fullmatch(path)
    if live is None and hist is None:
        raise ForbiddenRequest(url)
    ticker = live.group(2) if live else hist.group(1)  # type: ignore[union-attr]
    event = _event_of_ticker(ticker)
    if event is None or (live is not None and live.group(1) != series_of(event)):
        raise ForbiddenRequest(url)
    if set(keys) != _CANDLE_PARAMS or params["period_interval"] not in {str(p) for p in PERIODS}:
        raise ForbiddenRequest(url)
    if not (_EPOCH_RE.fullmatch(params["start_ts"]) and _EPOCH_RE.fullmatch(params["end_ts"])):
        raise ForbiddenRequest(url)
    return url


def listing_url(source: str, event: str, cursor: str | None = None) -> str:
    path = "/markets" if source == LIVE else "/historical/markets"
    params = {"event_ticker": event, "limit": str(PAGE_LIMIT)}
    if cursor:
        params["cursor"] = cursor
    return f"{BASE_URL}{path}?{urlencode(params)}"


def candles_url(source: str, ticker: str, *, start_ts: int, end_ts: int, period: int) -> str:
    event = _event_of_ticker(ticker)
    if event is None:
        raise ForbiddenRequest(ticker)
    t = quote(ticker, safe=".-")
    if source == LIVE:
        path = f"/series/{series_of(event)}/markets/{t}/candlesticks"
    else:
        path = f"/historical/markets/{t}/candlesticks"
    q = urlencode({"start_ts": start_ts, "end_ts": end_ts, "period_interval": period})
    return f"{BASE_URL}{path}?{q}"


def backoff_s(n: int) -> float:
    """The wait after the ``n``-th consecutive 429 (``n >= 1``) that carried no usable
    Retry-After: 30, 60, 120, 240 s ..., capped at :data:`MAX_BACKOFF_S`."""
    if n < 1:
        raise ValueError("n counts 429s from 1")
    return min(BACKOFF_BASE_S * float(2 ** (n - 1)), MAX_BACKOFF_S)


_DELTA_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def parse_retry_after(value: Any, *, now: datetime) -> float | None:
    """Seconds to wait from a ``Retry-After`` value: delta-seconds (``"7"``) or an HTTP-date
    (``"Wed, 28 Oct 2026 01:00:07 GMT"``, measured from ``now``; a past date is 0). None when
    absent or unparseable (the caller then backs off exponentially)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _DELTA_RE.fullmatch(text):
        return float(text)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:  # pragma: no cover - older Pythons returned None
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)  # an HTTP-date is GMT
    return max(0.0, (when - now).total_seconds())


def _header(resp: Any, name: str) -> Any:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        got = headers.get(name)
        return got if got is not None else headers.get(name.lower())
    except Exception:  # noqa: BLE001 — an odd headers object is "no header"
        return None


def path_class(path: str) -> str:
    """The endpoint class of an allowlisted path, for the 429 log and the per-class counts:
    ``{live|historical}-{listing|candles}``."""
    where = "historical" if "/historical/" in path else "live"
    what = "candles" if path.endswith("/candlesticks") else "listing"
    return f"{where}-{what}"


def _counts(by_class: dict[str, int]) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted(by_class.items())) or "-"


class BackfillClient:
    """The ONLY way out: :meth:`get` on an allowlisted URL, one at a time, throttled, inside a
    hard request budget, retrying a 429 after a wait (module docstring, TRAFFIC and 429). No
    attribute delegation: no write verb of the inner client is reachable through it."""

    __slots__ = ("__inner", "__gap", "__clock", "__sleep", "__wall", "__log", "__last",
                 "__max_429", "__streak", "max_requests", "requests", "http_429",
                 "requests_by_class", "http_429_by_class")  # fmt: skip

    def __init__(
        self,
        inner: Any,
        *,
        throttle_s: float = DEFAULT_THROTTLE_S,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        max_429_retries: int = DEFAULT_MAX_429_RETRIES,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        log: Callable[[str], None] = lambda _msg: None,
    ) -> None:
        if throttle_s < MIN_THROTTLE_S:
            raise ValueError(f"throttle_s {throttle_s} is below the {MIN_THROTTLE_S} s floor")
        if not 0 <= max_requests <= MAX_REQUESTS_CEILING:
            raise ValueError(f"max_requests must be in 0..{MAX_REQUESTS_CEILING}")
        if max_429_retries < 1:
            raise ValueError("max_429_retries must be >= 1")
        self.__inner = inner
        self.__gap = throttle_s
        self.__clock = clock
        self.__sleep = sleep
        self.__wall = wall
        self.__log = log
        self.__last: float | None = None
        self.__max_429 = max_429_retries
        self.__streak = 0
        self.max_requests = max_requests
        self.requests = 0
        self.http_429 = 0
        #: Per endpoint class (:func:`path_class`): GETs sent, and 429s drawn. The public
        #: limit per endpoint is undocumented; these counts are how a run measures it.
        self.requests_by_class: dict[str, int] = {}
        self.http_429_by_class: dict[str, int] = {}

    @property
    def remaining(self) -> int:
        return self.max_requests - self.requests

    @property
    def gap_s(self) -> float:
        """The current inter-request gap: the throttle, raised after each 429."""
        return self.__gap

    def get(self, url: str) -> tuple[int, Any]:
        """``(status, body)``; ``body`` is the decoded JSON for a 200, else None. A 429 is
        waited out and the same URL asked again (module docstring, 429). Raises
        :class:`ForbiddenRequest` (before any I/O), :class:`BudgetExhausted` (also when a retry
        cannot be paid for), :class:`RateLimited`, or :class:`EventError` (transient) on a
        network error or a 200 whose body is not JSON."""
        guard_url(url)
        path = urlsplit(url).path
        cls = path_class(path)
        while True:
            if self.requests >= self.max_requests:
                raise BudgetExhausted(f"{self.requests} of {self.max_requests} requests spent")
            if self.__last is not None:
                wait = self.__last + self.__gap - self.__clock()
                if wait > 0:
                    self.__sleep(wait)
            self.__last = self.__clock()
            self.requests += 1
            self.requests_by_class[cls] = self.requests_by_class.get(cls, 0) + 1
            try:
                resp = self.__inner.get(url)
            except Exception as exc:  # noqa: BLE001 — a network error is an event outcome
                raise EventError(f"network error: {type(exc).__name__}", transient=True) from exc
            status = getattr(resp, "status_code", None)
            if status != 429:
                break
            self.http_429 += 1
            self.http_429_by_class[cls] = self.http_429_by_class.get(cls, 0) + 1
            self.__streak += 1
            n = self.__streak
            self.__log(f"HTTP 429 on {cls} ({path}): request {self.requests} since start, "
                       f"{self.requests_by_class[cls]} on {cls}; by class "
                       f"{_counts(self.requests_by_class)}; gap {self.__gap:g}s")  # fmt: skip
            # max_429_retries counts RETRIES: N retries = N+1 consecutive 429s to stop.
            if n > self.__max_429:
                self.__log(f"429 #{n} in a row on {path}: stopping "
                           f"(max_429_retries={self.__max_429})")  # fmt: skip
                raise RateLimited(f"{n} consecutive 429s; last on {url}")
            hinted = parse_retry_after(_header(resp, "Retry-After"), now=self.__wall())
            if hinted is not None and hinted > MAX_BACKOFF_S:
                self.__log(f"429 #{n} on {path}: Retry-After {hinted:g}s exceeds "
                           f"{MAX_BACKOFF_S:g}s; stopping")  # fmt: skip
                raise RateLimited(f"Retry-After {hinted:g}s on {url}")
            wait = hinted if hinted is not None else backoff_s(n)
            self.__gap = max(self.__gap, min(self.__gap * 2, MAX_GAP_S))
            if self.requests >= self.max_requests:
                self.__log(f"429 #{n} on {path}: the budget cannot pay for a retry; "
                           f"gap now {self.__gap:g}s")  # fmt: skip
                raise BudgetExhausted(f"{self.requests} of {self.max_requests} requests "
                                      f"spent (the last one a 429)")  # fmt: skip
            why = "Retry-After" if hinted is not None else "backoff"
            self.__log(f"429 #{n} on {path}: waiting {wait:g}s ({why}), gap now "
                       f"{self.__gap:g}s, then the same request again")  # fmt: skip
            self.__sleep(wait)
        self.__streak = 0  # any non-429 answer ends the streak
        if not isinstance(status, int):
            raise EventError("response carried no status code", transient=True)
        if status != 200:
            return status, None
        try:
            return status, resp.json()
        except Exception as exc:  # noqa: BLE001 — a malformed body is a real answer
            raise EventError(f"undecodable body: {type(exc).__name__}") from exc


# ── decoding ───────────────────────────────────────────────────────────────────────────────


def to_decimal(value: Any) -> Decimal:
    """A venue number as Decimal: a string verbatim, an int exactly, a JSON float through its
    shortest repr (``85999.99`` → ``Decimal("85999.99")``). Anything else raises ValueError."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"not a number: {value!r}")
    try:
        if isinstance(value, float):
            d = Decimal(repr(value))
        elif isinstance(value, (int, str)):
            d = Decimal(value)
        else:
            raise ValueError(f"not a number: {value!r}")
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"not finite: {value!r}")
    return d


_DOLLARS_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def dollars_to_cents_exact(s: str) -> int:
    """Integer cents from a non-negative DOLLAR decimal string (a ``*_dollars`` candle column):
    ``'0.4500'`` → 45, ``'1.0000'`` → 100. Exact via Decimal; raises ValueError on a sub-cent
    remainder (``'0.4550'``: never rounded), a sign, an exponent, whitespace, a non-finite or
    otherwise malformed value, or a non-string."""
    if not isinstance(s, str) or not _DOLLARS_RE.fullmatch(s):
        raise ValueError(f"not a non-negative dollar decimal string: {s!r}")
    cents = Decimal(s) * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"sub-cent dollar value: {s!r}")
    return int(cents)


def _num_str(value: Any) -> str:
    return str(to_decimal(value))


def _iso(value: Any, what: str) -> datetime:
    if not isinstance(value, str):
        raise SchemaDrift(f"{what} is not a string: {value!r}")
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaDrift(f"{what} is not ISO-8601: {value!r}") from exc
    if t.tzinfo is None:
        raise SchemaDrift(f"{what} has no offset: {value!r}")
    return t


_STRIKE_FIELDS = {"between": ("floor_strike", "cap_strike"), "less": ("cap_strike",),
                  "greater": ("floor_strike",)}  # fmt: skip


def validate_market(m: Any, event: str) -> None:
    """Raise :class:`EventError` (unkeyable) or :class:`SchemaDrift` unless ``m`` is a market
    of ``event`` carrying every field the store needs."""
    if not isinstance(m, dict):
        raise SchemaDrift(f"a listed market is not an object: {type(m).__name__}")
    ticker = m.get("ticker")
    if not isinstance(ticker, str) or _event_of_ticker(ticker) != event:
        raise EventError(f"listed market not keyed under the event: ticker {ticker!r}")
    if m.get("event_ticker") != event:
        raise SchemaDrift(f"{ticker}: event_ticker {m.get('event_ticker')!r} != {event}")
    st = m.get("strike_type")
    if st not in _STRIKE_FIELDS:
        raise SchemaDrift(f"{ticker}: unknown strike_type {st!r}")
    for k in _STRIKE_FIELDS[st]:
        try:
            to_decimal(m.get(k))
        except ValueError as exc:
            raise SchemaDrift(f"{ticker}: {st} market has no numeric {k}: {exc}") from exc
    for k in ("status", "result"):
        if not isinstance(m.get(k), str):
            raise SchemaDrift(f"{ticker}: {k} is not a string: {m.get(k)!r}")
    _iso(m.get("open_time"), f"{ticker}.open_time")
    _iso(m.get("close_time"), f"{ticker}.close_time")


def validate_final_market(m: dict[str, Any]) -> None:
    """The settlement fields every FINALIZED market must carry."""
    ticker = m["ticker"]
    try:
        to_decimal(m.get("expiration_value"))
        to_decimal(m.get("settlement_value_dollars"))
    except ValueError as exc:
        raise SchemaDrift(f"{ticker}: finalized without a settlement value: {exc}") from exc
    _iso(m.get("settlement_ts"), f"{ticker}.settlement_ts")


# The two candle schemas: top-level keys, ``yes_bid``/``yes_ask`` sub-keys, ``price`` sub-keys.
_OHLC = ("open", "high", "low", "close")
_PRICE = ("open", "high", "low", "close", "mean", "previous")
_LIVE_TOP = {"end_period_ts": "end_period_ts", "volume_fp": "volume",
             "open_interest_fp": "open_interest"}  # fmt: skip
_HIST_TOP = {"end_period_ts": "end_period_ts", "volume": "volume",
             "open_interest": "open_interest"}  # fmt: skip
_NESTED = ("price", "yes_bid", "yes_ask")


def _sub(source: str, k: str) -> str:
    return f"{k}_dollars" if source == LIVE else k


def _decimal_string(value: Any, what: str, *, nullable: bool = False) -> str | None:
    """The venue's string, verbatim, after checking it is a finite decimal."""
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise SchemaDrift(f"{what} is not a decimal string: {value!r}")
    try:
        to_decimal(value)
    except ValueError as exc:
        raise SchemaDrift(f"{what}: {exc}") from exc
    return value


def normalize_candles(
    body: Any, *, ticker: str, source: str, period: int, event: str
) -> list[dict[str, Any]]:
    """One :data:`CANDLE_SCHEMA` row per candle of a live or archive candle response. Raises
    :class:`SchemaDrift` on any key not in that path's schema, a missing required key, a value
    of the wrong type, a response for another ticker, or two candles with one end time."""
    if not isinstance(body, dict) or not isinstance(body.get("candlesticks"), list):
        raise SchemaDrift(f"{ticker}: candle response has no `candlesticks` list")
    extra = set(body) - {"candlesticks", "ticker"}
    if extra:
        raise SchemaDrift(f"{ticker}: unknown candle-response keys {sorted(extra)}")
    if "ticker" in body and body["ticker"] != ticker:
        raise SchemaDrift(f"candle response for {body['ticker']!r}, asked {ticker!r}")
    top = _LIVE_TOP if source == LIVE else _HIST_TOP
    allowed = set(top) | set(_NESTED)
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for c in body["candlesticks"]:
        if not isinstance(c, dict):
            raise SchemaDrift(f"{ticker}: a candle is not an object")
        keys = set(c)
        if keys != allowed:
            raise SchemaDrift(
                f"{ticker} ({source}): candle keys missing {sorted(allowed - keys)} "
                f"unknown {sorted(keys - allowed)}"
            )
        ts = c["end_period_ts"]
        if not isinstance(ts, int) or isinstance(ts, bool):
            raise SchemaDrift(f"{ticker}: end_period_ts is not an integer: {ts!r}")
        if ts in seen:
            raise SchemaDrift(f"{ticker}: two candles end at {ts}")
        seen.add(ts)
        row: dict[str, Any] = {
            "event_ticker": event, "ticker": ticker, "end_period_ts": ts,
            "period_interval": period, "source": source,
        }  # fmt: skip
        for venue_key, ours in top.items():
            if ours != "end_period_ts":
                row[ours] = _decimal_string(c[venue_key], f"{ticker}.{venue_key}")
        for side in ("yes_bid", "yes_ask"):
            sub = c[side]
            want = {_sub(source, k) for k in _OHLC}
            if not isinstance(sub, dict) or set(sub) != want:
                got = sorted(sub) if isinstance(sub, dict) else sub
                raise SchemaDrift(
                    f"{ticker} ({source}): {side} keys {got}, expected {sorted(want)}"
                )
            for k in _OHLC:
                row[f"{side}_{k}_dollars"] = _decimal_string(
                    sub[_sub(source, k)], f"{ticker}.{side}.{k}"
                )
        price = c["price"]
        want_p = {_sub(source, k) for k in _PRICE}
        if not isinstance(price, dict) or not set(price) <= want_p:
            got = sorted(price) if isinstance(price, dict) else price
            raise SchemaDrift(f"{ticker} ({source}): price keys {got} not within {sorted(want_p)}")
        for k in _PRICE:
            row[f"price_{k}_dollars"] = _decimal_string(
                price.get(_sub(source, k)), f"{ticker}.price.{k}", nullable=True
            )
        # The placeholders, judged on the close (module docstring, PLACEHOLDERS).
        row["has_bid"] = Decimal(row["yes_bid_close_dollars"]) != 0
        row["has_ask"] = Decimal(row["yes_ask_close_dollars"]) != 1
        rows.append(row)
    return rows


# ── the rung filter ────────────────────────────────────────────────────────────────────────


def rung_distance(m: dict[str, Any], value: Decimal) -> Decimal:
    """Distance from the settlement scalar to the rung's strike interval (0 inside it)."""
    st = m["strike_type"]
    if st == "between":
        lo, hi = to_decimal(m["floor_strike"]), to_decimal(m["cap_strike"])
        return lo - value if value < lo else (value - hi if value > hi else Decimal(0))
    if st == "less":
        cap = to_decimal(m["cap_strike"])
        return value - cap if value >= cap else Decimal(0)
    if st == "greater":
        floor = to_decimal(m["floor_strike"])
        return floor - value if value <= floor else Decimal(0)
    raise SchemaDrift(f"{m.get('ticker')}: unknown strike_type {st!r}")


def settlement_scalar(markets: Sequence[dict[str, Any]]) -> Decimal:
    """The event's ``expiration_value``: one value shared by every market, else drift."""
    values = {to_decimal(m.get("expiration_value")) for m in markets}
    if len(values) != 1:
        raise SchemaDrift(f"markets disagree on expiration_value: {sorted(map(str, values))}")
    return values.pop()


def select_rungs(markets: Sequence[dict[str, Any]], rungs: int | None) -> set[str]:
    """The tickers whose candles are pulled: the ``rungs`` nearest the money plus every YES
    rung; every ticker when ``rungs`` is None."""
    if rungs is None:
        return {m["ticker"] for m in markets}
    if rungs < 1:
        raise ValueError("rungs must be >= 1 (None = the full ladder)")
    value = settlement_scalar(markets)
    ranked = sorted(markets, key=lambda m: (rung_distance(m, value), m["ticker"]))
    keep = {m["ticker"] for m in ranked[:rungs]}
    return keep | {m["ticker"] for m in markets if m.get("result") == "yes"}


# ── the store ──────────────────────────────────────────────────────────────────────────────

MARKET_SCHEMA = pa.schema([
    ("series", pa.string()), ("event_ticker", pa.string()), ("ticker", pa.string()),
    ("strike_type", pa.string()), ("floor_strike", pa.string()), ("cap_strike", pa.string()),
    ("result", pa.string()), ("status", pa.string()), ("expiration_value", pa.string()),
    ("settlement_value_dollars", pa.string()), ("settlement_ts", pa.string()),
    ("open_time", pa.string()), ("close_time", pa.string()), ("source", pa.string()),
    ("fetched_at", pa.string()), ("partition_verdict", pa.string()),
    ("distance_to_settlement", pa.string()), ("candles_pulled", pa.bool_()),
    ("candle_skip_reason", pa.string()), ("candle_period", pa.int32()),
    ("candle_source", pa.string()), ("candle_count", pa.int64()), ("raw_json", pa.string()),
])  # fmt: skip

#: One row per (ticker, end_period_ts). ``*_dollars``: the venue's DOLLAR decimal strings,
#: verbatim and lossless (:func:`dollars_to_cents_exact` converts, refusing sub-cent);
#: ``price_*_dollars`` may be null (no trade in the period). ``volume``/``open_interest``:
#: CONTRACT counts as decimal strings, not dollars. ``has_bid``/``has_ask``: the close is a real
#: quote, not the venue's 0 / 1 placeholder (module docstring, PLACEHOLDERS).
CANDLE_SCHEMA = pa.schema(
    [("event_ticker", pa.string()), ("ticker", pa.string()), ("end_period_ts", pa.int64()),
     ("period_interval", pa.int32()), ("source", pa.string())]
    + [(f"{s}_{k}_dollars", pa.string()) for s in ("yes_bid", "yes_ask") for k in _OHLC]
    + [(f"price_{k}_dollars", pa.string()) for k in _PRICE]
    + [("volume", pa.string()), ("open_interest", pa.string()),
       ("has_bid", pa.bool_()), ("has_ask", pa.bool_())]
)  # fmt: skip


def _atomic_write(table: pa.Table, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            pq.write_table(table, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


@dataclass(frozen=True)
class EventState:
    """What the store holds for an event under a filter."""

    markets: list[dict[str, Any]] | None  # the stored ladder, or None
    missing: frozenset[str] = frozenset()  # selected tickers without VERIFIED candles at period
    other_period: frozenset[str] = frozenset()  # verified claims at another period
    covered: frozenset[str] = frozenset()  # verified claims at the period
    #: ``candles_pulled`` claims the candles file does not back (THE INVARIANT).
    unverified: frozenset[str] = frozenset()

    @property
    def stored(self) -> bool:
        return self.markets is not None

    @property
    def complete(self) -> bool:
        return self.stored and not self.missing and not self.unverified


class BackfillStore:
    """The parquet files under ``root`` (module docstring, THE STORE)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def markets_path(self, event: str) -> Path:
        return self.root / "markets" / series_of(event) / f"{event}.parquet"

    def candles_path(self, event: str) -> Path:
        return self.root / "candles" / series_of(event) / f"{event}.parquet"

    def read_markets(self, event: str) -> list[dict[str, Any]] | None:
        p = self.markets_path(event)
        return pq.read_table(p).to_pylist() if p.exists() else None

    def read_candles(self, event: str) -> list[dict[str, Any]]:
        p = self.candles_path(event)
        return pq.read_table(p).to_pylist() if p.exists() else []

    def write_markets(self, event: str, rows: list[dict[str, Any]]) -> None:
        _atomic_write(pa.Table.from_pylist(rows, schema=MARKET_SCHEMA), self.markets_path(event))

    def write_candles(self, event: str, rows: list[dict[str, Any]]) -> None:
        _atomic_write(pa.Table.from_pylist(rows, schema=CANDLE_SCHEMA), self.candles_path(event))

    def candle_counts(self, event: str) -> Counter[tuple[str, int]]:
        """Rows of the candles file per ``(ticker, period_interval)``."""
        p = self.candles_path(event)
        if not p.exists():
            return Counter()
        t = pq.read_table(p, columns=["ticker", "period_interval"])
        return Counter(zip(t.column("ticker").to_pylist(), t.column("period_interval").to_pylist(),
                           strict=True))  # fmt: skip

    def state(self, event: str, *, rungs: int | None, period: int) -> EventState:
        """What the store holds for ``event`` under the filter. Both files must exist, and every
        ``candles_pulled`` claim is CHECKED against the candles file (module docstring, THE
        INVARIANT): a claim holds iff the file has exactly ``candle_count`` rows for
        ``(ticker, candle_period)``. Complete iff every claim holds and every selected market
        has a holding claim at ``period``."""
        markets = self.read_markets(event)
        if markets is None or not self.candles_path(event).exists():
            return EventState(None)
        counts = self.candle_counts(event)
        covered: set[str] = set()
        other: set[str] = set()
        unverified: set[str] = set()
        for m in markets:
            if not m["candles_pulled"]:
                continue
            claim = m["candle_period"]
            n = m["candle_count"]
            if claim is None or n is None or counts[(m["ticker"], claim)] != n:
                unverified.add(m["ticker"])
            elif claim == period:
                covered.add(m["ticker"])
            else:
                other.add(m["ticker"])
        selected = select_rungs(markets, rungs)
        return EventState(markets, frozenset(selected - covered), frozenset(other),
                          frozenset(covered), frozenset(unverified))  # fmt: skip


class EventsLog:
    """``events.jsonl``: one JSON object per line, append-only; a torn LAST line is ignored on
    read and dropped before the next append; a damaged line elsewhere is :class:`CorruptLog`."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _scan(self, data: bytes) -> tuple[list[dict[str, Any]], int]:
        out: list[dict[str, Any]] = []
        pos = 0
        while pos < len(data):
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            try:
                rec = json.loads(data[pos:nl].decode())
            except (ValueError, UnicodeDecodeError):
                rec = None
            if not isinstance(rec, dict) or not isinstance(rec.get("event"), str):
                if nl + 1 == len(data):
                    break
                raise CorruptLog(f"{self.path}: line {len(out) + 1} is not a record")
            out.append(rec)
            pos = nl + 1
        return out, pos

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return self._scan(self.path.read_bytes())[0]

    def terminal(self) -> set[str]:
        """Events whose last logged outcome is ``unlisted``."""
        last: dict[str, str] = {}
        for rec in self.read():
            last[rec["event"]] = str(rec.get("outcome"))
        return {e for e, o in last.items() if o == OUT_UNLISTED}

    def append(self, event: str, outcome: str, reason: str = "") -> None:
        rec = {"at": datetime.now(UTC).isoformat(), "event": event, "outcome": outcome,
               "reason": reason}  # fmt: skip
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+b") as fh:
            fh.seek(0)
            _, end = self._scan(fh.read())
            fh.truncate(end)
            fh.write((json.dumps(rec, sort_keys=True) + "\n").encode())
            fh.flush()
            os.fsync(fh.fileno())


# ── one event ──────────────────────────────────────────────────────────────────────────────


def fetch_listing(client: BackfillClient, source: str, event: str) -> list[Any]:
    """Every market of ``event`` on one path, following ``cursor``, at most :data:`MAX_PAGES`."""
    markets: list[Any] = []
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        status, body = client.get(listing_url(source, event, cursor))
        if status != 200:
            raise EventError(f"{source} listing HTTP {status}", transient=status >= 500)
        page = body.get("markets") if isinstance(body, dict) else None
        nxt = body.get("cursor") if isinstance(body, dict) else None
        if not isinstance(page, list) or not (nxt is None or isinstance(nxt, str)):
            raise SchemaDrift(f"{source} listing has no `markets` list or a non-string cursor")
        markets.extend(page)
        if not page or not nxt:
            return markets
        cursor = nxt
    raise EventError(f"{source} listing truncated: cursor still open after {MAX_PAGES} pages")


def candle_reserve(rows: Iterable[dict[str, Any]]) -> int:
    """The worst-case candle GETs for ``rows``: 2 for a live-listed market (the live path, then
    the archive on its 404, :func:`pull_candles`), 1 for an archive-listed one."""
    return sum(2 if r["source"] == LIVE else 1 for r in rows)


def event_reserve(series: str, state: EventState, rungs: int | None) -> int:
    """The worst-case GETs to finish an event: the missing candles of a stored event
    (:func:`candle_reserve`); else every listing page plus TWO candle requests per market the
    filter can select (the listing's path is not known before it is asked)."""
    if state.stored:
        missing = state.missing
        return candle_reserve(r for r in state.markets or [] if r["ticker"] in missing)
    candles = rungs + 1 if rungs is not None else MARKETS_PER_EVENT[series]
    return LISTING_RESERVE + 2 * candles


def _epoch(value: Any, what: str) -> int:
    return int(_iso(value, what).timestamp())


def _market_row(m: dict[str, Any], *, event: str, source: str, fetched_at: str,
                verdict: str, value: Decimal) -> dict[str, Any]:  # fmt: skip
    def opt(k: str) -> str | None:
        return _num_str(m[k]) if m.get(k) is not None else None

    return {
        "series": series_of(event), "event_ticker": event, "ticker": m["ticker"],
        "strike_type": m["strike_type"], "floor_strike": opt("floor_strike"),
        "cap_strike": opt("cap_strike"), "result": m["result"], "status": m["status"],
        "expiration_value": str(m["expiration_value"]),
        "settlement_value_dollars": str(m["settlement_value_dollars"]),
        "settlement_ts": m["settlement_ts"], "open_time": m["open_time"],
        "close_time": m["close_time"], "source": source, "fetched_at": fetched_at,
        "partition_verdict": verdict, "distance_to_settlement": str(rung_distance(m, value)),
        "candles_pulled": False, "candle_skip_reason": SKIP_NOT_NEAR, "candle_period": None,
        "candle_source": None, "candle_count": None,
        "raw_json": json.dumps(m, sort_keys=True, separators=(",", ":")),
    }  # fmt: skip


def pull_candles(
    client: BackfillClient, row: dict[str, Any], *, start_ts: int, end_ts: int, period: int
) -> tuple[str, list[dict[str, Any]]]:
    """``(source, rows)`` for one market: the archive directly for an archive-listed market;
    live first for a live-listed one, then the archive on the live path's 404."""
    ticker, event = row["ticker"], row["event_ticker"]
    sources = (LIVE, HISTORICAL) if row["source"] == LIVE else (HISTORICAL,)
    for source in sources:
        url = candles_url(source, ticker, start_ts=start_ts, end_ts=end_ts, period=period)
        status, body = client.get(url)
        if status == 404 and source == LIVE:
            continue
        if status != 200:
            raise EventError(f"{ticker}: {source} candles HTTP {status}", transient=status >= 500)
        return source, normalize_candles(
            body, ticker=ticker, source=source, period=period, event=event
        )
    raise EventError(f"{ticker}: no candles on either path (live 404, archive 404)")


def period_mismatch_reason(state: EventState, period: int) -> str:
    stored = sorted({r["candle_period"] for r in state.markets or []
                     if r["ticker"] in state.other_period})  # fmt: skip
    return (f"candles stored at period {stored}, asked {period}; rerun at the stored period, "
            f"or pass replace_period (--replace-period) to drop them")  # fmt: skip


@dataclass
class EventResult:
    event: str
    outcome: str  # "complete", "widened", or one of OUT_*
    reason: str = ""
    candles_pulled: int = 0  # markets whose candles this run pulled
    rungs_skipped: int = 0  # markets left without candles by the filter


def process_event(
    client: BackfillClient,
    store: BackfillStore,
    event: str,
    state: EventState,
    *,
    rungs: int | None,
    period: int,
    replace_period: bool = False,
) -> EventResult:
    """Fetch, check and store one event. Raises :class:`EventError` (nothing written),
    :class:`RateLimited` and :class:`BudgetExhausted` to the caller. A stored event holding
    candles of another period is :data:`OUT_PERIOD_MISMATCH` (zero requests, nothing written)
    unless ``replace_period``: then every other-period row is dropped (a candles file never
    mixes periods) and the selected markets are pulled at ``period``. A stored claim that does
    not verify (THE INVARIANT) is withdrawn: redone when selected, else reset to
    :data:`SKIP_UNVERIFIED`. Only the rows of verified claims at ``period`` are kept."""
    fetched_at = datetime.now(UTC).isoformat()
    if state.stored and state.other_period and not replace_period:
        return EventResult(event, OUT_PERIOD_MISMATCH, period_mismatch_reason(state, period))
    withdrawn: list[dict[str, Any]] | None = None
    if state.stored:
        rows = [dict(r) for r in state.markets or []]
        todo = set(state.missing)
        kept = [c for c in store.read_candles(event)
                if c["ticker"] in state.covered and c["period_interval"] == period]  # fmt: skip
        for r in rows:
            if r["candles_pulled"] and r["ticker"] not in state.covered:
                other = r["ticker"] in state.other_period
                skip = SKIP_PERIOD_REPLACED if other else SKIP_UNVERIFIED
                r.update(candles_pulled=False, candle_skip_reason=skip, candle_period=None,
                         candle_source=None, candle_count=None)  # fmt: skip
        if any(r != dict(s) for r, s in zip(rows, state.markets or [], strict=True)):
            # Written BEFORE the candles file: no crash point leaves a claim the file lacks.
            withdrawn = [dict(r) for r in rows]
        outcome = "widened"
        anomaly = ""
    else:
        source = LIVE
        listed = fetch_listing(client, LIVE, event)
        if not listed:
            source = HISTORICAL
            listed = fetch_listing(client, HISTORICAL, event)
        if not listed:
            return EventResult(event, OUT_UNLISTED, "neither listing has the event")
        for m in listed:
            validate_market(m, event)
        if len({m["ticker"] for m in listed}) != len(listed):
            raise SchemaDrift("the listing names a ticker twice")
        verdict, why = partition_verdict(listed)
        if verdict == PARTITION_PENDING:
            return EventResult(event, OUT_PENDING, "a listed market is not finalized")
        for m in listed:
            validate_final_market(m)
        value = settlement_scalar(listed)
        rows = [_market_row(m, event=event, source=source, fetched_at=fetched_at,
                            verdict=verdict, value=value) for m in listed]  # fmt: skip
        todo = select_rungs(rows, rungs)
        need = candle_reserve(r for r in rows if r["ticker"] in todo)
        if need > client.remaining:
            return EventResult(event, OUT_OVER_BUDGET, f"up to {need} candle requests exceed "
                               f"the {client.remaining} left in the budget")  # fmt: skip
        kept = []
        outcome = "complete"
        anomaly = (why or "anomalous partition") if verdict == PARTITION_ANOMALOUS else ""
        if anomaly:
            outcome = OUT_ANOMALOUS
    start_ts = min(_epoch(r["open_time"], "open_time") for r in rows)
    end_ts = max(_epoch(r["close_time"], "close_time") for r in rows)
    pulled: list[dict[str, Any]] = []
    by_ticker = {r["ticker"]: r for r in rows}
    for ticker in sorted(todo):
        row = by_ticker[ticker]
        src, candles = pull_candles(client, row, start_ts=start_ts, end_ts=end_ts, period=period)
        pulled.extend(candles)
        row.update(candles_pulled=True, candle_skip_reason=None, candle_period=period,
                   candle_source=src, candle_count=len(candles))  # fmt: skip
    all_candles = sorted(kept + pulled, key=lambda c: (c["ticker"], c["end_period_ts"]))
    if withdrawn is not None:
        store.write_markets(event, sorted(withdrawn, key=lambda r: r["ticker"]))
    store.write_candles(event, all_candles)  # FIRST: the markets file is the completion record
    store.write_markets(event, sorted(rows, key=lambda r: r["ticker"]))
    skipped = sum(1 for r in rows if not r["candles_pulled"])
    return EventResult(event, outcome, anomaly, candles_pulled=len(todo), rungs_skipped=skipped)


# ── a run ──────────────────────────────────────────────────────────────────────────────────


@dataclass
class RunResult:
    planned: int
    requests: int = 0
    skipped_complete: int = 0
    skipped_terminal: int = 0
    completed: int = 0  # events stored this run (complete, widened, anomalous)
    candles_pulled: int = 0
    rungs_skipped: int = 0
    rate_limited: bool = False
    cap_reached: bool = False
    breaker_tripped: bool = False
    #: Outcomes that are not a stored event: pending, unlisted, error, drift, over_budget,
    #: period_mismatch.
    outcomes: list[EventResult] = field(default_factory=list)
    anomalies: list[EventResult] = field(default_factory=list)  # stored, partition anomalous
    log_failed: int = 0

    @property
    def failures(self) -> list[EventResult]:
        return [o for o in self.outcomes
                if o.outcome in (OUT_ERROR, OUT_DRIFT, OUT_PERIOD_MISMATCH)]  # fmt: skip


def backfill(
    events: Sequence[str],
    *,
    client: BackfillClient,
    store: BackfillStore,
    log: EventsLog,
    rungs: int | None = DEFAULT_RUNGS,
    period: int = DEFAULT_PERIOD,
    retry_unlisted: bool = False,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    replace_period: bool = False,
) -> RunResult:
    """Process ``events`` in the order given. See the module docstring."""
    if period not in PERIODS:
        raise ValueError(f"period must be one of {PERIODS}")
    if rungs is not None and rungs < 1:
        raise ValueError("rungs must be >= 1 (None = the full ladder)")
    if max_consecutive_failures < 1:
        raise ValueError("max_consecutive_failures must be >= 1")
    result = RunResult(planned=len(events))
    terminal = set() if retry_unlisted else log.terminal()
    consecutive = 0
    for event in events:
        state = store.state(event, rungs=rungs, period=period)
        if state.complete:
            result.skipped_complete += 1
            continue
        if not state.stored and event in terminal:
            result.skipped_terminal += 1
            continue
        mismatch = state.stored and bool(state.other_period) and not replace_period
        if not mismatch and event_reserve(series_of(event), state, rungs) > client.remaining:
            result.cap_reached = True
            break
        try:
            res = process_event(client, store, event, state, rungs=rungs, period=period,
                                replace_period=replace_period)  # fmt: skip
            if not mismatch:
                consecutive = 0
        except RateLimited:
            result.rate_limited = True
            break
        except BudgetExhausted:
            result.cap_reached = True
            break
        except EventError as exc:
            res = EventResult(event, exc.outcome, exc.reason)
            consecutive = consecutive + 1 if exc.transient else 0
        if res.outcome in ("complete", "widened", OUT_ANOMALOUS):
            result.completed += 1
            result.candles_pulled += res.candles_pulled
            result.rungs_skipped += res.rungs_skipped
            if res.outcome == OUT_ANOMALOUS:
                result.anomalies.append(res)
        else:
            result.outcomes.append(res)
        if res.outcome not in ("complete", "widened"):
            try:
                log.append(event, res.outcome, res.reason)
            except (OSError, CorruptLog):
                result.log_failed += 1
        if res.outcome == OUT_OVER_BUDGET:
            result.cap_reached = True
            break
        if consecutive >= max_consecutive_failures:
            result.breaker_tripped = True
            break
    result.requests = client.requests
    return result


# ── the plan (zero requests) ───────────────────────────────────────────────────────────────


@dataclass
class Plan:
    events: int = 0
    complete: int = 0
    terminal: int = 0
    stored_partial: int = 0  # stored, missing candles under this filter
    period_mismatch: int = 0  # stored at another period; skipped unless replace_period
    new: int = 0
    listing_upper: int = 0
    candles_exact: int = 0  # for stored events
    candles_estimate: int = 0  # for unstored events: an ESTIMATE

    @property
    def total(self) -> int:
        return self.listing_upper + self.candles_exact + self.candles_estimate


def plan(
    events: Sequence[str],
    *,
    store: BackfillStore,
    log: EventsLog,
    rungs: int | None,
    period: int,
    retry_unlisted: bool = False,
    replace_period: bool = False,
) -> Plan:
    """What a run would ask, read from the store alone (no client exists here). Candle counts
    are MARKETS (one GET each, two for a live-listed market whose live candles 404)."""
    p = Plan(events=len(events))
    terminal = set() if retry_unlisted else log.terminal()
    for event in events:
        state = store.state(event, rungs=rungs, period=period)
        if state.complete:
            p.complete += 1
        elif state.stored and state.other_period and not replace_period:
            p.period_mismatch += 1
        elif state.stored:
            p.stored_partial += 1
            p.candles_exact += len(state.missing)
        elif event in terminal:
            p.terminal += 1
        else:
            p.new += 1
            p.listing_upper += LISTING_RESERVE
            est = MARKETS_PER_EVENT[series_of(event)]
            p.candles_estimate += min(rungs, est) if rungs is not None else est
    return p
