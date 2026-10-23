"""Ask the venue for its determination of every settled leg of the 20 v4 series (0c wx20,
ruling B, approved by the operator 2026-10-23).

WHY. ``venue_determination`` is written only by the live trader's capture and by
``scripts/remediate_weather_from_venue.py --capture-missing``, and both pick their tickers
from the PAPER BOOK, so the 15 series nobody trades never get a row, and so never get a terms
card (``scripts/hunt/sql/wx_terms.sql`` reads ``venue_rules_primary`` from that table).

WHERE (#2676, PM ruling B). Every row this module writes goes to ``RESEARCH_TABLE``
(``weather_research_determination``, migration 076), a schema clone of ``venue_determination``,
and NEVER to ``venue_determination`` itself. A domain label does not isolate rows there: the
v4 falsifier's join (``scripts/weather_v4_capture.py`` ``gmk_venue``), the weather straddle
probe, ``scripts/check_determination_agreement.py`` and v3's ``weather_fitness._EVENT_LEGS_SQL``
all read it without regard to who wrote a row, so a separate table keeps every existing reader
byte-identical. The "already final" lookup reads ``RESEARCH_TABLE`` too, so idempotency is
judged against this capture's own rows, and :func:`capture` refuses a store on any other table.

WHAT. Tickers come from the v4 order-book recorder's parquet (its ``ticker`` column), never
from the ledger. The series set is ``stations.py``'s 20, and the ticker is parsed HERE, against
that table: ``domains/weather/parser.py`` reads ``KXHIGHTATL-…`` as city ``TATL`` and
``normalize_city('TATL')`` is None, a known gap this module deliberately does not route through.
Writes go ONLY through the existing ``fetch_determinations`` + ``DeterminationStore.record_many``,
as ``--capture-missing`` does: the venue's bytes, untransformed, every failure recorded too.

ELIGIBLE. A leg of event day D (the ticker's ``YYMMMDD``) is asked iff ``since <= D`` and D is
BEFORE the station's local calendar day at ``now`` (``now`` in the station's IANA zone): only a
day that is over where it is measured can be settled.

IDEMPOTENT. A ticker ``RESEARCH_TABLE`` already holds FINAL is not asked: final is the store's own
notion, a usable (``fetch_error`` NULL, ``attachment='confirmed'``, a non-empty result)
``finalized`` capture, read through ``determination_store.finalized_capture_timing`` (the
helper the live trader's arm uses for tickers no ledger arm offers). A non-final ticker
(``determined``, ``''``, a failed fetch) is asked again on every run while it is in the window.
The store's finalized re-ask (#2396, weekly for 45 days) and outcome-review re-ask (#2394) arms
are NOT mirrored: both are ledger-keyed cadences for traded contracts, and this capture is a
coverage backfill. ``recheck_series`` re-asks final tickers of named series on purpose (the
X-of-N agreement run). A lookup that FAILS is unknown, never "nothing final": the caller stops.

PACING. ``fetch_determinations``' own throttle (``throttle_s`` between tickers and before the
archive ask, exponential backoff on 429/5xx/network, 3 retries) with a floor of
``MIN_THROTTLE_S``. A run REFUSES, before any request, when it plans more tickers than ``cap``
(one live GET each; an archive GET after a live 404 and retries are extra), and stops once the
counted GETs reach ``cap``. A breaker stops it after ``max_consecutive_failures`` tickers in a
row that ended on a transient failure (no status, 429, 5xx: what the fetch retries). A 404 or a
malformed 200 is a real answer, recorded, and resets the breaker.

Observe-only: it reads the venue's public endpoints and appends to one table, ``RESEARCH_TABLE``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sibyl.reality.determination_store import (
    CaptureSummary,
    DeterminationStore,
    finalized_capture_timing,
)
from sibyl.reality.kalshi_determination import VenueDetermination, fetch_determinations
from sibyl.research.weather_v4.stations import BY_SERIES, STATIONS, Station

DOMAIN = "weather"
#: The ONLY table this capture reads or writes (#2676, PM ruling B; migration 076).
RESEARCH_TABLE = "weather_research_determination"
MIN_THROTTLE_S = 0.15
DEFAULT_CAP = 2500
DEFAULT_MAX_CONSECUTIVE_FAILURES = 5
#: Recorder folders (UTC day) older than ``since`` minus this are not read. A leg is on the
#: book on its own event day, so its ticker is in that day's folder; the margin is slack.
FOLDER_MARGIN = timedelta(days=7)

SERIES: frozenset[str] = frozenset(s.series for s in STATIONS)

# SERIES-YYMMMDD-{T|B}<strike>. Upper case only: the venue's tickers are, and the request
# must echo byte-identically (ADR-031 attachment), so a folded ticker is not the venue's.
_TICKER = re.compile(r"^(KXHIGH[A-Z]+)-(\d{2})([A-Z]{3})(\d{2})-[TB]-?\d+(?:\.\d+)?$")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def station_for(series: str) -> Station:
    """The station the capture files ``series`` under (``stations.py``)."""
    return BY_SERIES[series]


def parse_ticker(ticker: str) -> tuple[Station, date] | None:
    """``(station, event day)`` for a leg of one of the 20 series, else None."""
    m = _TICKER.match(ticker or "")
    if m is None:
        return None
    series, yy, mon, dd = m.groups()
    station = BY_SERIES.get(series)
    if station is None or mon not in _MONTHS:
        return None
    try:
        day = date(2000 + int(yy), _MONTHS.index(mon) + 1, int(dd))
    except ValueError:
        return None
    return station, day


def day_has_ended(station: Station, day: date, *, now: datetime) -> bool:
    """Has ``day`` ended on the station's WALL-CLOCK civil day (its IANA zone) as of ``now``?

    Widens the day to its end instant rather than narrowing ``now`` to a day, which is
    ``sibyl.civil.day_bounds``'s rule; ``civil.Basis`` has no per-station zone. This is a
    coarse "is past" filter, not the venue's LST climate day: a day whose verdict is not
    final yet just comes back non-final and is asked again on the next run.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=ZoneInfo(station.tz))
    return now >= end


def is_eligible(station: Station, day: date, *, since: date, now: datetime) -> bool:
    """``since <= day`` and ``day`` has ended in the station's zone at ``now``."""
    return since <= day and day_has_ended(station, day, now=now)


@dataclass(frozen=True)
class TickerScan:
    tickers: frozenset[str]
    n_unparsed: int  # distinct non-null tickers that are not a leg of the 20 series
    n_files: int


def read_tickers(root: Path, *, since: date) -> TickerScan:
    """Every distinct leg ticker of the 20 series in the recorder's published parquet under
    ``root/<UTC date>/*.parquet`` (a ``.tmp`` is never published), folders from
    ``since - FOLDER_MARGIN`` on."""
    import pyarrow.parquet as pq

    floor = since - FOLDER_MARGIN
    seen: set[str] = set()
    n_files = 0
    for folder in sorted(p for p in Path(root).iterdir() if p.is_dir()):
        try:
            folder_day = date.fromisoformat(folder.name)
        except ValueError:
            continue
        if folder_day < floor:
            continue
        for path in sorted(folder.glob("*.parquet")):
            n_files += 1
            column = pq.read_table(path, columns=["ticker"]).column("ticker")
            seen.update(t for t in column.to_pylist() if t)
    legs = frozenset(t for t in seen if parse_ticker(t) is not None)
    return TickerScan(tickers=legs, n_unparsed=len(seen) - len(legs), n_files=n_files)


@dataclass(frozen=True)
class Plan:
    to_ask: tuple[str, ...]
    n_eligible: int
    n_skipped_final: int
    n_rechecked_final: int
    n_not_yet_past: int
    n_before_since: int


def build_plan(
    tickers: Iterable[str],
    *,
    since: date,
    now: datetime,
    final: set[str],
    recheck_series: frozenset[str] = frozenset(),
) -> Plan:
    """Which tickers to ask. ``final`` is the set the store holds final; a final ticker is
    skipped unless its series is in ``recheck_series``."""
    unknown = set(recheck_series) - SERIES
    if unknown:
        raise ValueError(f"recheck series not among the 20: {sorted(unknown)}")
    ask: list[str] = []
    eligible = skipped = rechecked = not_past = before = 0
    for ticker in sorted(set(tickers)):
        parsed = parse_ticker(ticker)
        if parsed is None:
            continue
        station, day = parsed
        if day < since:
            before += 1
            continue
        if not is_eligible(station, day, since=since, now=now):
            not_past += 1
            continue
        eligible += 1
        if ticker in final:
            if station.series not in recheck_series:
                skipped += 1
                continue
            rechecked += 1
        ask.append(ticker)
    return Plan(tuple(ask), eligible, skipped, rechecked, not_past, before)


def final_tickers(tickers: Iterable[str], *, db: Any = None) -> set[str] | None:
    """The tickers ``RESEARCH_TABLE`` holds FINAL in ``DOMAIN``; None when the read fails."""
    timing = finalized_capture_timing(tickers, domain=DOMAIN, db=db, table=RESEARCH_TABLE)
    return None if timing is None else set(timing)


class _CountingClient:
    """Wraps the HTTP client so every GET is counted (retries and archive asks included)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._client: Any = None
        self.n = 0

    def __enter__(self) -> _CountingClient:
        self._client = self._inner.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._inner.__exit__(*exc)

    def get(self, url: str) -> Any:
        self.n += 1
        return self._client.get(url)


def _transient(d: VenueDetermination) -> bool:
    """A failure the fetch itself retries: no status, a 429 or a 5xx."""
    if d.fetch_error is None:
        return False
    s = d.http_status
    return s is None or s == 429 or s >= 500


@dataclass
class RunResult:
    planned: int
    requests: int = 0
    refused: bool = False
    breaker_tripped: bool = False
    cap_reached: bool = False
    summary: CaptureSummary | None = None


def capture(
    tickers: list[str],
    *,
    store: DeterminationStore,
    cap: int = DEFAULT_CAP,
    throttle_s: float = MIN_THROTTLE_S,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    client_factory: Callable[[float], Any] | None = None,
    timeout_s: float = 10.0,
) -> RunResult:
    """Ask the venue about ``tickers`` and record every answer. See the module docstring.

    ``store`` must append to ``RESEARCH_TABLE``; any other store is refused (ValueError)
    before any request."""
    if store.table != RESEARCH_TABLE:
        raise ValueError(f"the v4 capture writes only {RESEARCH_TABLE}, not {store.table!r}")
    if throttle_s < MIN_THROTTLE_S:
        raise ValueError(f"throttle_s {throttle_s} is below the {MIN_THROTTLE_S} s floor")
    if max_consecutive_failures < 1:
        raise ValueError("max_consecutive_failures must be >= 1")
    result = RunResult(planned=len(tickers))
    if len(tickers) > cap:
        result.refused = True
        return result

    counter: list[_CountingClient] = []

    def factory(t: float) -> _CountingClient:
        if client_factory is not None:
            inner = client_factory(t)
        else:
            import httpx

            inner = httpx.Client(timeout=t)
        c = _CountingClient(inner)
        counter.append(c)
        return c

    def requests() -> int:
        return sum(c.n for c in counter)

    def guarded(stream: Iterator[VenueDetermination]) -> Iterator[VenueDetermination]:
        consecutive = done = 0
        try:
            for d in stream:
                yield d  # recorded by the store before the next one is fetched
                done += 1
                consecutive = consecutive + 1 if _transient(d) else 0
                if consecutive >= max_consecutive_failures:
                    result.breaker_tripped = True
                    return
                if requests() >= cap and done < len(tickers):
                    result.cap_reached = True
                    return
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()

    stream = fetch_determinations(
        tickers, timeout_s=timeout_s, throttle_s=throttle_s, client_factory=factory
    )
    result.summary = store.record_many(guarded(stream), domain=DOMAIN)
    result.requests = requests()
    return result
