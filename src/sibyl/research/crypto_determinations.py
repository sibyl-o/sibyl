"""The venue's determination for every settled Kalshi crypto hourly event (RECORDER_SCOPE G10).

WHY. ``venue_determination`` held 0 crypto rows on 2026-10-24 (the scope's query), and a crypto
score needs the venue's own verdict and settlement scalar (ADR-031). The old public sweep asked
about 188 markets one GET at a time per event; this asks for the whole EVENT in one
event-filtered listing, ``GET /markets?event_ticker=<event>``, paginated on ``cursor`` and
bounded at ``MAX_PAGES`` pages.

WHAT IT REUSES (no fork). The decode is ``kalshi_determination.determination_from_listing``,
the same ``_transcribe`` as the single-market fetch: the venue's bytes, untransformed, the
same fatal/non-fatal field split. The write is the existing ``DeterminationStore.record_many``
into ``venue_determination`` with domain ``crypto``: ``venue_result``, ``venue_status``,
``venue_expiration_value``, ``venue_settlement_value`` and ``venue_rules_primary``, one row per
listed MARKET and nothing else (PM ruling 4 on PR #2704): an EVENT-level failure (an unlisted
event, a truncated listing, an HTTP or network error, a listed market with no ticker under
the event) is never a row, because a row keyed on the event reads as a market with a NULL
result. It is a line in the anomaly log (:class:`AnomalyLog`), once per :func:`anomaly_key`
(``(event, reason)``, plus the offending market's content hash for an unkeyable market), so a
failure met on every hourly run is written once. "Already final" is the store's own
``finalized_capture_timing``. The weather paths are not touched.

THE CALENDAR. One event per series per Eastern wall-clock hour: the ticker is
``<SERIES>-<YY><MON><DD><HH>`` and ``HH`` is the ET hour of the venue's ``close_time``
(``KXBTC-26AUG2909`` closes 2026-08-29T13:00:00Z, 09:00 EDT, from the captured venue object in
``tests/unit/reality/fixtures/kxbtc_26aug2909.json``; ``domains/crypto/expiry.py`` quotes the
same rule). An event is asked once ``close + margin <= now``; the venue's
``expected_expiration_time`` is 5 minutes after ``close_time`` on the quoted object, and the
default margin is 30 minutes. Whether the venue has settled is read off each market's
``status``, never assumed: an event not yet ``finalized`` is asked again on the next run.

IDEMPOTENT. ``venue_determination`` is append-only and has no natural unique key (migration
069, the store's docstring). An event is DONE only when the capture's OWN completion log
(:class:`CompletionLog`, an append-only JSONL under ``data/crypto_forward/`` beside the
anomaly log) holds its line: ``{"event", "verdict", "completed_at", "settlement_ts",
"settlement_ts_unparsed", "yes_ticker", "yes_settlement_ts"}`` (the last four: SETTLEMENT
TIMES below). The marker is NOT a
``venue_determination`` row (PM ruling on PR #2704): settlers, the reality decode path,
calibration and every ``domain='crypto'`` reader read that table, and a marker row reads as a
market with a NULL result. Nor is it ``research_verdicts`` (the hunt ledger, allowlisted
readers). The line is appended only after the WHOLE listed partition was transcribed: the
listing came back whole (no error, no truncation), every listed market is ``finalized`` on
the venue, and ``record_many`` wrote every row it was handed (``n_failed == 0``). "Every row
the table holds is final" is NOT the key (PR #2704 review): a failed INSERT leaves a partition
whose stored rows are all final and one market missing, and that event must be asked again. A
failed append leaves the event open too (and the run BROKEN). An event without a line is
asked again; a re-asked event writes rows only for its markets not yet final, so a re-run
over a finished window asks nothing and writes nothing, and an event already marked is never
marked twice. An ANOMALOUS finalized partition (say, a result ``''``) is done too, its verdict
in its line: re-asking cannot change what the venue finalized, and asking every run duplicated
its rows and its anomaly line. THE ORDERING, per event (review 3 of PR #2704): the event's
anomaly lines are appended FIRST and its completion line AFTER, only once those lines are in
the anomaly log. A failed anomaly append writes no completion line (the event is asked again
and the run is BROKEN); a run killed between the two leaves the event open, and the re-ask
finds its anomaly line already held (deduped, not doubled) and then marks it. So a completion
line never stands for an anomaly the log does not hold. Only the log's TAIL may be damaged
(an fsync'd append-only file tears nowhere else, PM ruling 5): a torn last line is ignored on
read, so it can only leave an event OPEN, never mark one done, and the next append drops it
first; a damaged line anywhere else is :class:`CorruptLog` and the run is BROKEN. No
migration, no UPDATE, no DELETE.

THE PARTITION (scope §1b). Each event is a mutually exclusive ladder: exactly one market
settles YES. Once every listed market is ``finalized`` the count is checked
(:func:`partition_verdict`); any other count, or a result that is neither ``yes`` nor ``no``,
is an ANOMALY: the rows are still the venue's bytes, recorded as they came, and the event is
SURFACED with the venue's strike fields (``strike_type``, ``floor_strike``, ``cap_strike``) as
evidence. Nothing is fixed up. ``venue_determination`` has no strike columns (and this change
adds none), so the strike fields live only in the anomaly record.

SETTLEMENT TIMES (tau 2026-10-28, for the forward source's anchor rule). A completion line
records each listed market's venue ``settlement_ts`` (``{ticker: string or null}``: the
venue's string VERBATIM when it parses as a tz-aware ISO-8601 instant, else null),
``settlement_ts_unparsed`` (the sorted tickers whose value was null: missing, not a string,
empty, naive or unparsable; a venue format change shows here instead of silently dropping
every forward event), ``yes_ticker`` (the single YES market; null unless the partition has
exactly one YES) and ``yes_settlement_ts`` (that market's time). It is
the instant the prior event's verdict became public: a forward event whose prior settled
after ``close + ANCHOR_PUBLIC_LAG_S`` is dropped the same way TRAIN drops one (#2738 stores
the same field, verbatim, as ``anchor_public_ts``). A reader that takes the anchor VALUE from
``venue_determination`` and the TIME from this line checks that both name the same YES
market (``yes_ticker``; every rung of an event normally settles at one instant, so a time
cannot tell rungs apart) and refuses on a mismatch or a missing side, never mixing two
settlements. Lines written before this change carry none of these keys: a reader treats
absent as UNKNOWN and drops the dependent event, never guessing. An anomaly record's evidence
carries each market's ``settlement_ts`` too (:data:`EVIDENCE_EXTRA_KEYS`), outside the
market's IDENTITY (:func:`market_sha256`), so a stray that settles later is still the same
stray. No migration: nothing reaches ``venue_determination``.

TRAFFIC. GET only, public and unauthenticated by default (no key, no signer here), through
:class:`GetOnlyClient`, which refuses every URL but ``https://api.elections.kalshi.com
/trade-api/v2/markets`` with only ``event_ticker``/``limit``/``cursor`` parameters, and
exposes nothing but ``get``. A 429 stops the run at once (no retry). A 5xx or a network error
is recorded and the run moves on, until ``max_consecutive_failures`` events in a row failed
that way. A run refuses before any request when it plans more events than ``cap`` GETs, and
never starts an event it could not finish inside ``cap``. SIGNED (the script's ``--signed``;
dro 2026-10-29, "Yes, sign it"): the client the script hands in is the backfill's
``SignedGetSession`` (GET only, its own allowlist before signing, >= 1 s apart), and
``stop_on_auth=True`` makes a 401/403 stop the run at once (``RunResult.auth_refused``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from sibyl.civil import Basis, civil_day
from sibyl.reality.determination_store import (
    VENUE_TABLE,
    CaptureSummary,
    DeterminationStore,
    finalized_capture_timing,
)
from sibyl.reality.kalshi_determination import VenueDetermination, determination_from_listing

DOMAIN = "crypto"
DEFAULT_SERIES: tuple[str, ...] = ("KXBTC", "KXETH")
#: Behind a flag, off by default (the operator's brief): its index name is unverified.
OPTIONAL_SERIES: tuple[str, ...] = ("KXSOL",)

#: The ONE endpoint this module may reach.
MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/markets"
_ALLOWED_SCHEME = "https"
_ALLOWED_HOST = "api.elections.kalshi.com"
_ALLOWED_PATH = "/trade-api/v2/markets"
_ALLOWED_PARAMS: frozenset[str] = frozenset({"event_ticker", "limit", "cursor"})

#: ``exchanges/kalshi/client.py`` documents 200 as the listing maximum. KXBTC lists 188 markets
#: per event and KXETH 300 (the scope's ledger count), so 1-2 full pages plus, when the venue
#: returns a cursor on the last page (it does: the captured KXHIGHNY listing), one empty page.
PAGE_LIMIT = 200
#: 4 x 200 = 800 markets. A cursor still open after this many non-empty pages is TRUNCATED: no
#: row is written for the event (never a partial ladder), only an anomaly-log line.
MAX_PAGES = 4
MIN_THROTTLE_S = 0.15
DEFAULT_CAP = 600
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3
DEFAULT_MARGIN = timedelta(minutes=30)

#: The calendar an event ticker's ``YYMONDDHH`` is written in (``domains/crypto/expiry.py``).
_BASIS = Basis.KALSHI_ET
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_EVENT = re.compile(r"^[A-Z0-9]+-\d{2}[A-Z]{3}\d{4}$")

#: The market fields copied into an anomaly record, verbatim (ADR-031's evidence).
EVIDENCE_KEYS: tuple[str, ...] = (
    "ticker", "event_ticker", "strike_type", "floor_strike", "cap_strike", "result", "status",
    "expiration_value", "close_time", "expected_expiration_time",
)  # fmt: skip
#: Evidence copied beside :data:`EVIDENCE_KEYS` but NOT part of a market's identity
#: (:func:`market_sha256`): it appears when the market settles, and a stray must hash the same
#: before and after.
EVIDENCE_EXTRA_KEYS: tuple[str, ...] = ("settlement_ts",)

#: An anomaly's kind: a finalized partition that is not exactly one YES; an EVENT-level
#: failure (the listing never came back whole: unlisted, truncated, an HTTP or network error);
#: a listed market that cannot be keyed under the event (no ``ticker``, or one not under it).
KIND_PARTITION = "partition"
KIND_EVENT = "event"
KIND_ATTACHMENT = "attachment"
NO_MARKETS = "the event listed no markets"

#: Where the capture's two logs live, relative to the repo root on gmk (the unit's ExecStart
#: passes no override). A reader of the completion log (the forward extract, #2740) imports
#: these rather than spelling the path.
FORWARD_DATA_DIR = "data/crypto_forward"
#: The ``table`` name of the TRAIN capture's FILE store (``crypto_train_determinations``): the
#: only store besides ``venue_determination`` :func:`capture` writes (tau 2026-10-29, option 3:
#: 2025 TRAIN outcomes stay out of every domain-blind PG reader).
TRAIN_FILE_STORE = "crypto_train_determination_files"
COMPLETION_LOG_NAME = "crypto_determination_complete.jsonl"
ANOMALY_LOG_NAME = "crypto_determination_anomalies.jsonl"

PARTITION_OK = "ok"
PARTITION_PENDING = "pending"
PARTITION_ANOMALOUS = "anomalous"


class ForbiddenRequest(Exception):
    """A URL outside the allowlist. Raised before the inner client sees it."""


# ── the calendar ───────────────────────────────────────────────────────────────────────────


def series_for(*, include_sol: bool) -> tuple[str, ...]:
    return DEFAULT_SERIES + (OPTIONAL_SERIES if include_sol else ())


def event_ticker(series: str, close_utc: datetime) -> str:
    """``<SERIES>-<YY><MON><DD><HH>``, the ET wall-clock hour of the close.

    ONE reading of the instant in :attr:`Basis.KALSHI_ET`'s zone gives both parts: ``HH`` is
    its wall-clock hour, and ``YYMONDD`` is its civil day, named through
    :func:`sibyl.civil.civil_day` (KALSHI_ET's day starts at local midnight, so that is the
    reading's own date). Never the UTC hour or the UTC day.
    """
    et = close_utc.astimezone(_BASIS.zone)
    day = civil_day(et, _BASIS)
    return f"{series}-{day.year % 100:02d}{_MONTHS[day.month - 1]}{day.day:02d}{et.hour:02d}"


def planned_events(
    series: Iterable[str], *, since: datetime, now: datetime, margin: timedelta = DEFAULT_MARGIN
) -> list[str]:
    """Every event of ``series`` whose close is at or after ``since`` and at or before
    ``now - margin``, series by series, oldest first. The repeated fall-back hour is ONE ET
    wall-clock ticker and is listed once."""
    for t in (since, now):
        if t.tzinfo is None or t.utcoffset() is None:
            raise ValueError("since and now must be timezone-aware")
    start = since.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if start < since:
        start += timedelta(hours=1)
    out: list[str] = []
    seen: set[str] = set()
    for s in series:
        t = start
        while t + margin <= now:
            tick = event_ticker(s, t)
            if tick not in seen:
                seen.add(tick)
                out.append(tick)
            t += timedelta(hours=1)
    return out


# ── the allowlist ──────────────────────────────────────────────────────────────────────────


def guard_url(url: str) -> str:
    """``url`` iff it is the listing endpoint with only allowlisted parameters."""
    parts = urlsplit(url)
    keys = {k for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if (
        parts.scheme != _ALLOWED_SCHEME
        or parts.netloc != _ALLOWED_HOST
        or parts.path != _ALLOWED_PATH
        or parts.fragment
        or "event_ticker" not in keys
        or not keys <= _ALLOWED_PARAMS
    ):
        raise ForbiddenRequest(url)
    return url


class GetOnlyClient:
    """Wraps an HTTP client so the ONLY thing reachable is ``get`` on an allowlisted URL.
    No attribute delegation: a write verb on the inner client is not reachable through it.
    ``guard`` is the allowlist (default :func:`guard_url`; the TRAIN capture passes its
    historical one)."""

    __slots__ = ("__inner", "__guard")

    def __init__(self, inner: Any, guard: Callable[[str], str] | None = None) -> None:
        self.__inner = inner
        self.__guard = guard or guard_url

    def __enter__(self) -> GetOnlyClient:
        self.__inner = self.__inner.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self.__inner.__exit__(*exc)

    def get(self, url: str) -> Any:
        return self.__inner.get(self.__guard(url))


def list_url(event: str, cursor: str | None = None) -> str:
    params: dict[str, str] = {"event_ticker": event, "limit": str(PAGE_LIMIT)}
    if cursor:
        params["cursor"] = cursor
    return f"{MARKETS_URL}?{urlencode(params)}"


# ── one event ──────────────────────────────────────────────────────────────────────────────


@dataclass
class EventFetch:
    event: str
    pages: int = 0
    markets: list[Any] = field(default_factory=list)
    http_status: int | None = None
    error: str | None = None
    source_url: str = ""
    truncated: bool = False
    rate_limited: bool = False
    transient: bool = False
    #: A SIGNED run's 401/403: the key was refused (``stop_on_auth``); the run stops at once.
    auth_refused: bool = False


def fetch_event(
    client: GetOnlyClient,
    event: str,
    *,
    max_pages: int = MAX_PAGES,
    throttle_s: float = MIN_THROTTLE_S,
    sleep: Callable[[float], None] = time.sleep,
    stop_on_auth: bool = False,
    url_for: Callable[[str, str | None], str] = list_url,
    health: Callable[[], None] | None = None,
) -> EventFetch:
    """Every market the venue lists for ``event``, following ``cursor`` until it is empty or
    a page is empty, at most ``max_pages`` GETs. Never raises (but a ForbiddenRequest).
    ``stop_on_auth`` (a signed run): a 401/403 is ``auth_refused``, never a recorded HTTP
    error the run moves past. ``url_for`` builds each page's URL (default :func:`list_url`).
    ``health`` runs before EVERY GET, OUTSIDE the network-error catch: it may wait, or raise
    to stop the run (the TRAIN capture's live-job watch), and its raise is never recorded."""
    f = EventFetch(event=event)
    cursor: str | None = None
    while True:
        if f.pages:
            sleep(throttle_s)
        f.source_url = url_for(event, cursor)
        if health is not None:
            health()
        f.pages += 1
        try:
            resp = client.get(f.source_url)
        except ForbiddenRequest:
            raise
        except Exception as exc:  # noqa: BLE001 — a network error is a recorded outcome
            f.error, f.transient = f"network error: {type(exc).__name__}", True
            return f
        f.http_status = getattr(resp, "status_code", None)
        if f.http_status == 429:
            f.error, f.rate_limited = "HTTP 429", True
            return f
        if stop_on_auth and f.http_status in (401, 403):
            f.error, f.auth_refused = f"HTTP {f.http_status} (the key was refused)", True
            return f
        if f.http_status != 200:
            f.error = f"HTTP {f.http_status}"
            f.transient = f.http_status is None or f.http_status >= 500
            return f
        try:
            body = resp.json()
        except Exception as exc:  # noqa: BLE001 — a malformed body is a real answer
            f.error = f"undecodable body: {type(exc).__name__}"
            return f
        page = body.get("markets") if isinstance(body, dict) else None
        nxt = body.get("cursor") if isinstance(body, dict) else None
        if not isinstance(page, list) or not (nxt is None or isinstance(nxt, str)):
            f.error = "response carried no `markets` list or a non-string `cursor`"
            return f
        f.markets.extend(page)
        if not page or not nxt:
            return f
        if f.pages >= max_pages:
            f.truncated = True
            f.error = f"truncated: cursor still open after {f.pages} pages"
            return f
        cursor = nxt


def partition_verdict(markets: list[Any]) -> tuple[str, str | None]:
    """``(PARTITION_PENDING, None)`` until every market is ``finalized``; then
    ``(PARTITION_OK, None)`` iff exactly one settled ``yes`` and every other ``no``, else
    ``(PARTITION_ANOMALOUS, reason)``."""
    for m in markets:
        status = m.get("status") if isinstance(m, dict) else None
        if not isinstance(status, str) or status.lower() != "finalized":
            return PARTITION_PENDING, None
    results = [m.get("result") for m in markets]
    n = len(results)
    unreadable = sorted({repr(r) for r in results if r not in ("yes", "no")})
    if unreadable:
        return PARTITION_ANOMALOUS, f"unreadable result {', '.join(unreadable)} among {n}"
    n_yes = results.count("yes")
    if n_yes != 1:
        return PARTITION_ANOMALOUS, f"{n_yes} of {n} finalized markets settled yes, not 1"
    return PARTITION_OK, None


@dataclass(frozen=True)
class Anomaly:
    """One finding that is NOT a market row: it goes to the anomaly log (:class:`AnomalyLog`,
    once per :func:`anomaly_key`), never into ``venue_determination`` (PM ruling 4)."""

    event: str
    reason: str
    evidence: tuple[dict[str, Any], ...] = ()
    kind: str = KIND_PARTITION
    #: ATTACHMENT only: :func:`market_sha256` of the offending market object, part of the
    #: dedupe key, so two DISTINCT unkeyable markets under one event are two lines.
    market_sha256: str | None = None


def market_sha256(market: Any) -> str:
    """sha256 of the market's IDENTITY: its :data:`EVIDENCE_KEYS` fields as canonical JSON
    (sorted keys, no whitespace). A stray's identity is the fields that make it unkeyable or
    unattached, never its quotes: hashing the whole object would mint a new anomaly line
    every run its volume or prices moved (review 4 of PR #2704). A non-mapping is hashed
    whole (it has no fields to select)."""
    if isinstance(market, dict):
        market = {k: market.get(k) for k in EVIDENCE_KEYS if k in market}
    canon = json.dumps(market, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canon.encode()).hexdigest()


def anomaly_key(rec: dict[str, Any]) -> tuple[str, str, str | None]:
    """The anomaly log's dedupe key: ``(event, reason, market_sha256)`` for an ATTACHMENT
    anomaly (review 3 of PR #2704: two strays share a reason), ``(event, reason, None)``
    for a partition or event anomaly, whose ``(event, reason)`` already names it."""
    sha = rec.get("market_sha256") if rec.get("kind") == KIND_ATTACHMENT else None
    return rec["event"], rec["reason"], sha


def _evidence(markets: list[Any]) -> tuple[dict[str, Any], ...]:
    keys = (*EVIDENCE_KEYS, *EVIDENCE_EXTRA_KEYS)
    return tuple({k: m.get(k) for k in keys if k in m} for m in markets if isinstance(m, dict))


def is_aware_instant(value: Any) -> bool:
    """True for a string that parses as a tz-aware ISO-8601 instant (``Z`` or an offset)."""
    if not isinstance(value, str) or not value:
        return False
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return t.tzinfo is not None and t.tzinfo.utcoffset(t) is not None


@dataclass(frozen=True)
class SettlementTimes:
    """A listed partition's settlement times (module docstring, SETTLEMENT TIMES)."""

    times: Mapping[str, str | None]
    unparsed: tuple[str, ...]
    yes_ticker: str | None
    yes_settlement_ts: str | None


def settlement_times(markets: list[Any]) -> SettlementTimes:
    """Each keyed market's venue ``settlement_ts``, VERBATIM when it is a tz-aware ISO-8601
    instant (:func:`is_aware_instant`), else None and listed in ``unparsed``; and the single
    ``yes`` market's ticker and time (both None unless exactly one market settled ``yes``).
    A market without a string ticker is skipped (an attachment anomaly)."""
    times: dict[str, str | None] = {}
    yes: list[str] = []
    for m in markets:
        if not isinstance(m, dict) or not isinstance(m.get("ticker"), str):
            continue
        ts = m.get("settlement_ts")
        times[m["ticker"]] = ts if is_aware_instant(ts) else None
        if m.get("result") == "yes":
            yes.append(m["ticker"])
    unparsed = tuple(sorted(t for t, v in times.items() if v is None))
    if len(yes) != 1:
        return SettlementTimes(times, unparsed, None, None)
    return SettlementTimes(times, unparsed, yes[0], times[yes[0]])


def _determinations(
    f: EventFetch, final: frozenset[str] | set[str]
) -> tuple[list[VenueDetermination], list[Anomaly]]:
    """A WHOLE listing (no error, at least one market) → ``(rows, stray)``: one row per
    listed market keyed ``<event>-…`` and not already final, and one ATTACHMENT anomaly per
    listed market that cannot be keyed under the event. Only market rows reach the store
    (PM ruling 4): an event-keyed row reads as a market with a NULL result."""
    now = datetime.now(UTC)
    rows: list[VenueDetermination] = []
    stray: list[Anomaly] = []
    for m in f.markets:
        d = determination_from_listing(
            m, requested_event=f.event, source_url=f.source_url,
            http_status=f.http_status, fetched_at=now,
        )  # fmt: skip
        if not d.requested_ticker.startswith(f.event + "-"):
            why = f"listed market not keyed under the event: ticker {d.venue_ticker!r}"
            if d.fetch_error:
                why += f"; {d.fetch_error}"
            stray.append(
                Anomaly(f.event, why, _evidence([m]), kind=KIND_ATTACHMENT,
                        market_sha256=market_sha256(m))
            )  # fmt: skip
            continue
        if d.requested_ticker in final:
            continue
        rows.append(d)
    return rows, stray


# ── the capture's own JSONL logs: append-only, torn only at the tail ──────────────────────


class CorruptLog(Exception):
    """A line OTHER than the last is not a record (PM ruling 5, PR #2704). An fsync'd
    append-only log can tear only at its tail; damage anywhere else is disk trouble or a hand
    edit, so the reader refuses (the run is BROKEN) instead of skipping the line."""


def _parse(raw: bytes, valid: Callable[[Any], bool]) -> dict[str, Any] | None:
    try:
        rec = json.loads(raw.decode())
    except (ValueError, UnicodeDecodeError):
        return None
    return rec if isinstance(rec, dict) and valid(rec) else None


def _scan(
    data: bytes, valid: Callable[[Any], bool], *, where: object
) -> tuple[list[dict[str, Any]], int]:
    """``(records, end)``: every record, and the byte offset just past the last one.

    The TAIL alone may be damaged: bytes after the last newline (a write cut short), or a
    final newline-terminated line that is not a record. That tail is ignored (it can only
    leave its event open) and ``end`` stops before it. Any OTHER line that is not a record
    raises :class:`CorruptLog`."""
    out: list[dict[str, Any]] = []
    pos = 0
    while pos < len(data):
        nl = data.find(b"\n", pos)
        if nl < 0:
            break  # a torn tail: no newline
        rec = _parse(data[pos:nl], valid)
        if rec is None:
            if nl + 1 == len(data):
                break  # the final line, torn mid-record
            raise CorruptLog(f"{where}: line {len(out) + 1} is not a record (not the tail)")
        out.append(rec)
        pos = nl + 1
    return out, pos


class _JsonlLog:
    """An append-only JSONL file. :meth:`_records` raises ``OSError`` when the file exists
    but cannot be read and :class:`CorruptLog` on a damaged middle line; a missing file is
    empty. :meth:`_append_new` drops an ignored tail before it appends, so a torn tail never
    becomes a middle line, and appends only records whose key the log does not hold."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @staticmethod
    def _valid(rec: dict[str, Any]) -> bool:
        raise NotImplementedError

    def _records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return _scan(self.path.read_bytes(), self._valid, where=self.path)[0]

    def _append_new(
        self, recs: Iterable[dict[str, Any]], key: Callable[[dict[str, Any]], object]
    ) -> int:
        """Append each of ``recs`` whose key is new; how many were appended. Raises
        ``OSError`` or :class:`CorruptLog` (nothing is then written)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+b") as fh:
            fh.seek(0)
            held, end = _scan(fh.read(), self._valid, where=self.path)
            seen = {key(r) for r in held}
            lines = []
            for r in recs:
                k = key(r)
                if k not in seen:
                    seen.add(k)
                    lines.append(json.dumps(r, sort_keys=True, default=str) + "\n")
            if not lines:
                return 0
            fh.truncate(end)
            fh.write("".join(lines).encode())
            fh.flush()
            os.fsync(fh.fileno())
        return len(lines)


class CompletionLog(_JsonlLog):
    """One JSONL line per COMPLETED event (module docstring, IDEMPOTENT): ``{"event": str,
    "verdict": str, "completed_at", "settlement_ts": {ticker: str | None},
    "settlement_ts_unparsed": [ticker], "yes_ticker": str | None, "yes_settlement_ts": str |
    None}`` (SETTLEMENT TIMES; a line from before carries none of these).
    Read by the tail-only rule of :func:`_scan`."""

    @staticmethod
    def _valid(rec: dict[str, Any]) -> bool:
        return isinstance(rec.get("event"), str) and isinstance(rec.get("verdict"), str)

    def read(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for rec in self._records():
            out.setdefault(rec["event"], rec["verdict"])
        return out

    def mark(self, event: str, verdict: str, settlement: SettlementTimes | None = None) -> bool:
        """Append ``event``'s line unless the log already holds one. True when the event is
        marked (now or before); False when the log could not be read or appended to. The
        settlement times (:func:`settlement_times`) are always written, null when unknown."""
        st = settlement or SettlementTimes({}, (), None, None)
        rec = {"completed_at": datetime.now(UTC).isoformat(), "event": event,
               "verdict": verdict, "settlement_ts": dict(st.times),
               "settlement_ts_unparsed": list(st.unparsed), "yes_ticker": st.yes_ticker,
               "yes_settlement_ts": st.yes_settlement_ts}  # fmt: skip
        try:
            self._append_new([rec], key=lambda r: r["event"])
        except (OSError, CorruptLog):
            return False
        return True


class AnomalyLog(_JsonlLog):
    """Every finding that is not a market row (:class:`Anomaly`), one JSONL line per
    :func:`anomaly_key`: a re-run that meets the same failure writes nothing new (PM ruling
    4). Read by the same tail-only rule as the completion log."""

    @staticmethod
    def _valid(rec: dict[str, Any]) -> bool:
        return isinstance(rec.get("event"), str) and isinstance(rec.get("reason"), str)

    def read(self) -> list[dict[str, Any]]:
        """Raises ``OSError`` or :class:`CorruptLog`, as :meth:`_JsonlLog._records`."""
        return self._records()

    def record(self, anomalies: Iterable[Anomaly]) -> int:
        """Append each anomaly whose :func:`anomaly_key` is new; how many lines were written.
        Raises ``OSError`` or :class:`CorruptLog` (then nothing is written)."""
        at = datetime.now(UTC).isoformat()
        recs = [{"observed_at": at, **asdict(a)} for a in anomalies]
        return self._append_new(recs, key=anomaly_key)


# ── the store's state ──────────────────────────────────────────────────────────────────────

#: Every ticker the table holds for these events in one domain. A FETCH bound: rows are
#: regrouped by exact ``<event>-`` prefix in Python.
_EVENT_TICKERS_SQL = f"""
SELECT DISTINCT d.requested_ticker AS ticker
  FROM {VENUE_TABLE} d
 WHERE d.domain = %s
   AND d.requested_ticker LIKE ANY(%s)
"""


def event_like_patterns(events: Iterable[str]) -> list[str]:
    """``<event>-%`` per event; an event ticker that is not ``SERIES-YYMONDDHH`` (and so
    could carry a LIKE wildcard) is refused."""
    out = []
    for e in events:
        if not _EVENT.match(e):
            raise ValueError(f"not an hourly event ticker: {e!r}")
        out.append(f"{e}-%")
    return out


@dataclass(frozen=True)
class StoreState:
    done: set[str]  # events the completion log holds
    final: set[str]  # market tickers the store holds final


def store_state(
    events: Iterable[str], *, completions: CompletionLog, domain: str = DOMAIN, db: Any = None
) -> StoreState | None:
    """Which events are finished (the completion log), and which markets are final (the
    table). None when either read FAILS: unknown, never "nothing done"."""
    events = list(events)
    patterns = event_like_patterns(events)
    if not patterns:
        return StoreState(set(), set())
    try:
        marked = completions.read()
    except (OSError, CorruptLog):
        return None
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return None
        rows = handle.fetch_all_dicts(_EVENT_TICKERS_SQL, (domain, patterns))
    except Exception:  # noqa: BLE001 — a failed lookup is unknown, reported by the caller
        return None
    captured = {str(r["ticker"]) for r in rows if r.get("ticker")}
    timing = finalized_capture_timing(captured, domain=domain, db=handle)
    if timing is None:
        return None
    return StoreState(done={e for e in events if e in marked}, final=set(timing))


def to_ask(events: Iterable[str], state: StoreState) -> list[str]:
    return [e for e in events if e not in state.done]


# ── a run ──────────────────────────────────────────────────────────────────────────────────


@dataclass
class RunResult:
    planned: int
    requests: int = 0
    events_asked: int = 0
    event_errors: int = 0
    refused: bool = False
    rate_limited: bool = False
    #: A signed run's 401/403 (``capture(stop_on_auth=True)``): the run stopped at once.
    auth_refused: bool = False
    breaker_tripped: bool = False
    cap_reached: bool = False
    events_completed: int = 0
    completion_failed: int = 0  # completion-log appends that failed (the event stays open)
    anomaly_lines_new: int = 0  # anomaly-log lines this run appended (deduped)
    #: Anomaly-log appends that failed: that event gets no completion line (asked again).
    anomaly_log_failed: int = 0
    #: Exit 6: a finalized partition not exactly one YES, a TRUNCATED listing, a listed
    #: market not keyed under its event.
    anomalies: list[Anomaly] = field(default_factory=list)
    #: The other event-level failures (unlisted, HTTP/network error, 429, undecodable body):
    #: surfaced in the anomaly log and the journal, not an exit-6 anomaly by themselves.
    event_failures: list[Anomaly] = field(default_factory=list)
    summary: CaptureSummary = field(default_factory=lambda: CaptureSummary(domain=DOMAIN))


def _add(total: CaptureSummary, s: CaptureSummary) -> None:
    total.n_attempted += s.n_attempted
    total.n_recorded += s.n_recorded
    total.n_failed += s.n_failed
    total.n_usable += s.n_usable
    total.n_unverifiable += s.n_unverifiable
    total.n_fetch_error += s.n_fetch_error
    total.terminal_tickers |= s.terminal_tickers


def _log_anomalies(log: AnomalyLog, found: list[Anomaly], result: RunResult) -> bool:
    """Append ``found`` (one event's anomalies) to the anomaly log; True when every one of
    them is in the log now (written, or held before). A failed append is counted on
    ``result`` and returns False: the caller then writes no completion line."""
    if not found:
        return True
    try:
        result.anomaly_lines_new += log.record(found)
    except (OSError, CorruptLog):
        result.anomaly_log_failed += 1
        return False
    return True


def capture(
    events: list[str],
    *,
    store: DeterminationStore,
    completions: CompletionLog,
    anomaly_log: AnomalyLog,
    final: frozenset[str] | set[str] = frozenset(),
    cap: int = DEFAULT_CAP,
    throttle_s: float = MIN_THROTTLE_S,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    max_pages: int = MAX_PAGES,
    client_factory: Callable[[float], Any] | None = None,
    timeout_s: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    stop_on_auth: bool = False,
    url_for: Callable[[str, str | None], str] = list_url,
    guard: Callable[[str], str] | None = None,
    health: Callable[[], None] | None = None,
    screen: Callable[[EventFetch], str | None] | None = None,
) -> RunResult:
    """Ask the venue about each event and record every answer. See the module docstring.
    ``url_for``/``guard``/``health``: :func:`fetch_event`'s and :class:`GetOnlyClient`'s (the
    TRAIN capture's historical listing, its allowlist, the live-job watch); the defaults are
    the forward capture's, unchanged. ``screen`` (the TRAIN capture's firewall) reads each
    clean listing FIRST: a reason refuses the whole event before any row, anomaly evidence or
    partition is built from it, and the page is dropped (the reason alone is logged)."""
    if store.table not in (VENUE_TABLE, TRAIN_FILE_STORE):
        raise ValueError(f"the crypto capture writes only {VENUE_TABLE} or the TRAIN files "
                         f"({TRAIN_FILE_STORE}), not {store.table!r}")  # fmt: skip
    if throttle_s < MIN_THROTTLE_S:
        raise ValueError(f"throttle_s {throttle_s} is below the {MIN_THROTTLE_S} s floor")
    if max_consecutive_failures < 1:
        raise ValueError("max_consecutive_failures must be >= 1")
    result = RunResult(planned=len(events))
    if len(events) > cap:
        result.refused = True
        return result
    if not events:
        return result
    if client_factory is not None:
        inner = client_factory(timeout_s)
    else:
        import httpx

        inner = httpx.Client(timeout=timeout_s)
    consecutive = 0
    with GetOnlyClient(inner, guard) as client:
        for i, event in enumerate(events):
            if result.requests + max_pages > cap:
                result.cap_reached = True
                break
            if i:
                sleep(throttle_s)
            f = fetch_event(client, event, max_pages=max_pages, throttle_s=throttle_s,
                            sleep=sleep, stop_on_auth=stop_on_auth, url_for=url_for,
                            health=health)  # fmt: skip
            result.requests += f.pages
            result.events_asked += 1
            if screen is not None and f.error is None and f.markets:
                refused = screen(f)
                # nothing of the page is kept, logged or printed: f.error alone already routes
                # the event to the no-evidence failure path; clearing f.markets is a backstop
                if refused is not None:
                    f.error, f.markets, f.truncated = refused, [], False
            if f.error is not None or not f.markets:
                # An EVENT-level failure: no row at all (PM ruling 4), one anomaly-log line.
                result.event_errors += 1
                fail = Anomaly(event, f.error or NO_MARKETS, kind=KIND_EVENT)
                (result.anomalies if f.truncated else result.event_failures).append(fail)
                _log_anomalies(anomaly_log, [fail], result)
            else:
                rows, stray = _determinations(f, final)
                written = store.record_many(rows, domain=DOMAIN)
                _add(result.summary, written)
                found = list(stray)
                verdict, reason = partition_verdict(f.markets)
                if verdict == PARTITION_ANOMALOUS:
                    found.append(Anomaly(event, reason or "", _evidence(f.markets)))
                result.anomalies.extend(found)
                # THE ORDERING: the event's anomaly lines FIRST, its completion line after,
                # and only when those lines landed. A completion line therefore never stands
                # for an anomaly the log does not hold; a run killed between the two leaves
                # the event open, and the re-ask dedupes the anomaly and marks it.
                logged = _log_anomalies(anomaly_log, found, result)
                # Whole only if the venue finalized every listed market AND every one of them
                # is a row in the table; otherwise no completion line, asked again.
                whole = verdict != PARTITION_PENDING and written.n_failed == 0 and not stray
                if whole and logged:
                    if completions.mark(event, verdict, settlement_times(f.markets)):
                        result.events_completed += 1
                    else:
                        result.completion_failed += 1
            if f.rate_limited:
                result.rate_limited = True
                break
            if f.auth_refused:
                result.auth_refused = True
                break
            consecutive = consecutive + 1 if f.transient else 0
            if consecutive >= max_consecutive_failures:
                result.breaker_tripped = True
                break
    return result
