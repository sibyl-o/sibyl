"""The crypto determination capture's TRAIN mode: the venue's own verdict for TRAIN events.

WHY. 0c's R2 reality check compares the backfill's outcomes with an INDEPENDENT capture of the
venue's determinations. ``venue_determination`` holds crypto rows only from 2026-10-23 (the
forward capture), so R2 had nothing to compare on TRAIN. This captures them (tau 2026-10-29).

WHERE (tau's option 3). FILES under the split's TRAIN root, never Postgres:
``<train root>/determinations/`` holds ``determinations.jsonl`` (the rows), the completion and
anomaly logs, and the TRAIN capture's own 429 trip file. ``venue_determination`` has
domain-blind readers (migration 076's docstring lists them), so 2025 TRAIN outcomes written
there could reach running instruments; under the TRAIN root they sit inside the tree
``hunt_crypto.assert_train_only`` and the split's root checks already govern. Each row is
EXACTLY ``venue_determination``'s column set (:data:`VD_COLUMNS`, pinned against the migrations
and the store's INSERT by a test) plus ``split_sha256`` and ``role = "train"``.

WHAT IS ASKED. TRAIN events settled long before the venue's archive cutoff, so the live
listing no longer serves them: the capture asks ``GET /trade-api/v2/historical/markets
?event_ticker=...`` (:func:`train_list_url`), and :func:`guard_train_url` refuses every other
URL. Transcription is the forward capture's own (``kalshi_determination
.determination_from_listing`` via ``crypto_determinations.capture``), so the verdict is read
by a different path from the backfill's: the independence R2 needs.

THE RANGE (:func:`train_range_problem`). ``START..END`` ET dates with ``START >=
max(train_start, regime_start)`` (the caller's ``hunt_crypto.CRYPTO_RULE_REGIME_START``) and
``END <= train_end``; any date inside the holdout or
on an excluded day is refused (defensive: TRAIN ends before the holdout, but the check never
assumes it). Read-only GETs; the script (``scripts/crypto_train_determinations.py``) adds the
batch lock, the live-job watch, signing and the exit codes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from sibyl.reality.determination_store import CaptureSummary
from sibyl.reality.kalshi_determination import VenueDetermination
from sibyl.research import crypto_backfill as cb
from sibyl.research import crypto_determinations as cd
from sibyl.research.hunt_crypto_split import CryptoSplit
from sibyl.research.hunt_crypto_terms import close_et_date

ROLE = "train"
#: Under the split's TRAIN root.
TRAIN_DET_DIR = "determinations"
ROWS_NAME = "determinations.jsonl"
COMPLETE_NAME = "train_determination_complete.jsonl"
#: Events the venue listed NO market for: terminal ("unlisted"), asked again only with
#: ``--retry-unlisted`` (tau's #2757 review: not re-asked on every run).
UNLISTED_NAME = "train_determination_unlisted.jsonl"
UNLISTED = "unlisted"
ANOMALY_NAME = "train_determination_anomalies.jsonl"
#: This capture's OWN trip file: no recorder reads it (a batch job's 429 trips only itself).
TRIP_NAME = "train_determinations.429-TRIPPED"

HIST_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/historical/markets"
_HIST_PATH = "/trade-api/v2/historical/markets"
_ET = ZoneInfo("America/New_York")

#: ``venue_determination``'s columns, in the TABLE's order (069, then 070, 073 and 074 appended):
#: pinned by a test against the migrations' DDL and ``DeterminationStore``'s INSERT (which names
#: every column but ``created_at``, the table's ``DEFAULT now()``: here it is the write instant).
VD_COLUMNS: tuple[str, ...] = (
    "determination_id", "venue_ticker", "venue_result", "venue_status", "fetched_at",
    "http_status", "fetch_error", "source_url", "venue", "requested_ticker", "domain",
    "attachment", "created_at", "venue_expiration_value", "venue_settlement_value",
    "venue_rules_primary",
)  # fmt: skip
TRAIN_COLUMNS: tuple[str, ...] = (*VD_COLUMNS, "split_sha256", "role")


def guard_train_url(url: str) -> str:
    """``url`` iff it is the HISTORICAL listing endpoint and passes the backfill's allowlist
    (``cb.guard_url``: https, the host, no repeated key, only ``event_ticker``/``limit``/
    ``cursor``, ``limit`` exactly 200, an event of an allowed series); else
    ``cd.ForbiddenRequest`` (``cb.ForbiddenRequest`` is one), before any I/O."""
    if urlsplit(url).path != _HIST_PATH:
        raise cd.ForbiddenRequest(url)
    return cb.guard_url(url)


#: The ONLY text a refused listing leaves behind (anomaly log, stdout): no ticker, no field.
SCREEN_REFUSAL = "listing refused: a listed market is not this event's, or closes outside the range"


def screen_listing(f: cd.EventFetch, start: date, end: date) -> str | None:
    """The TRAIN firewall on an ANSWER (``guard_train_url`` guards only the ask; tau's #2757
    review): every listed market must be an object keyed under the requested event
    (``ticker`` ``<event>-...`` and ``event_ticker`` the event) whose ``close_time`` is an ET
    day in ``START..END``. Else
    :data:`SCREEN_REFUSAL`: ``cd.capture`` drops the page before any row, anomaly evidence
    or partition is built, so a stray's outcome (a holdout-dated one too) is never stored,
    logged or printed, not even its ticker."""
    for m in f.markets:
        if not isinstance(m, dict):
            return SCREEN_REFUSAL
        ticker, ev = m.get("ticker"), m.get("event_ticker")
        if not isinstance(ticker, str) or not ticker.startswith(f.event + "-") or ev != f.event:
            return SCREEN_REFUSAL
        if not isinstance(m.get("close_time"), str):
            return SCREEN_REFUSAL
        # its ticker names THIS event (checked above), whose day is in range by construction
        try:
            d = close_et_date(m)
        except (ValueError, OverflowError, TypeError):  # e.g. year 9999 at -12:00 (tau, #2757)
            return SCREEN_REFUSAL
        if d is None or not start <= d <= end:
            return SCREEN_REFUSAL
    return None


def train_list_url(event: str, cursor: str | None = None) -> str:
    params: dict[str, str] = {"event_ticker": event, "limit": str(cd.PAGE_LIMIT)}
    if cursor:
        params["cursor"] = cursor
    return f"{HIST_MARKETS_URL}?{urlencode(params)}"


def train_range_problem(
    start: date, end: date, split: CryptoSplit, *, regime_start: date
) -> str | None:
    """Why ``START..END`` may not be asked, or None (module docstring, THE RANGE).
    ``regime_start`` is the ET date of ``hunt_crypto.CRYPTO_RULE_REGIME_START``, passed in, not
    imported: ``hunt_crypto`` loads ``sibyl.domains``, which the backfill (importing this
    module) must never load."""
    floor = max(split.train_start, regime_start)
    if start > end:
        return f"start {start} is after end {end}"
    if start < floor:
        return f"start {start} precedes {floor} (max of train_start and the rule regime start)"
    if end > split.train_end:
        return f"end {end} is after train_end {split.train_end}"
    d = start
    while d <= end:
        if split.in_holdout(d):
            return f"{d} is inside the holdout"
        if d in split.excluded_holdout_days:
            return f"{d} is an excluded day"
        d += timedelta(days=1)
    return None


def range_events(series: Iterable[str], start: date, end: date) -> list[str]:
    """Every hourly event of ``series`` whose close falls on an ET day in ``START..END``."""
    since = datetime(start.year, start.month, start.day, tzinfo=_ET)
    nxt = end + timedelta(days=1)
    until = datetime(nxt.year, nxt.month, nxt.day, tzinfo=_ET) - timedelta(seconds=1)
    return cd.planned_events(series, since=since, now=until, margin=timedelta(0))


def _row(
    d: VenueDetermination, *, domain: str, split_sha256: str, created_at: datetime
) -> dict[str, Any]:
    return {
        "determination_id": str(uuid.uuid4()),
        "venue_ticker": d.venue_ticker,
        "venue_result": d.venue_result,
        "venue_status": d.venue_status,
        "venue_expiration_value": d.venue_expiration_value,
        "fetched_at": d.fetched_at.isoformat(),
        "http_status": d.http_status,
        "fetch_error": d.fetch_error,
        "source_url": d.source_url,
        "venue": d.venue,
        "requested_ticker": d.requested_ticker,
        "domain": domain,
        "attachment": d.attachment,
        "created_at": created_at.isoformat(),
        "venue_settlement_value": d.venue_settlement_value,
        "venue_rules_primary": d.venue_rules_primary,
        "split_sha256": split_sha256,
        "role": ROLE,
    }


class TrainDeterminationStore(cd._JsonlLog):
    """The TRAIN capture's FILE store: an append-only JSONL of :data:`TRAIN_COLUMNS` rows
    (every row kept, keyed by its ``determination_id``, as ``venue_determination`` keeps every
    capture), read by the capture logs' torn-tail rule. ``table`` is
    ``cd.TRAIN_FILE_STORE``: the only non-PG store ``cd.capture`` writes."""

    table = cd.TRAIN_FILE_STORE

    def __init__(self, path: Path, *, split_sha256: str) -> None:
        super().__init__(path)
        self.split_sha256 = split_sha256

    @staticmethod
    def _valid(rec: dict[str, Any]) -> bool:
        return (
            set(rec) == set(TRAIN_COLUMNS)
            and isinstance(rec.get("requested_ticker"), str)
            and rec.get("role") == ROLE
        )

    def rows(self) -> list[dict[str, Any]]:
        return self._records()

    def record_many(
        self, determinations: Iterable[VenueDetermination], *, domain: str
    ) -> CaptureSummary:
        """Append every determination in ONE fsync'd write, counting as
        ``DeterminationStore.record_many`` does. Never raises: a failed append counts every
        row as failed (none is then terminal, so the event is asked again)."""
        dets = list(determinations)
        summary = CaptureSummary(domain=domain)
        at = datetime.now(UTC)
        recs = [_row(d, domain=domain, split_sha256=self.split_sha256, created_at=at)
                for d in dets]  # fmt: skip
        try:
            self._append_new(recs, key=lambda r: r["determination_id"])
            ok = True
        except (OSError, cd.CorruptLog):
            ok = False
        for d in dets:
            summary.n_attempted += 1
            if d.fetch_error is not None:
                summary.n_fetch_error += 1
            if d.attachment != "confirmed":
                summary.n_unverifiable += 1
            if d.is_usable:
                summary.n_usable += 1
            if not ok:
                summary.n_failed += 1
                continue
            summary.n_recorded += 1
            if d.is_usable and (d.venue_status or "").lower() == "finalized":
                summary.terminal_tickers.add(d.requested_ticker)
        return summary

    def final_tickers(self) -> set[str]:
        """Tickers with a stored usable FINALIZED row (as ``_FINALIZED_SQL`` reads the PG
        table): fetch clean, attachment confirmed, a non-empty result, status finalized."""
        out: set[str] = set()
        for r in self._records():
            if (
                r.get("fetch_error") is None
                and r.get("attachment") == "confirmed"
                and r.get("venue_result") not in (None, "")
                and str(r.get("venue_status") or "").lower() == "finalized"
            ):
                out.add(str(r["requested_ticker"]))
        return out


@dataclass(frozen=True)
class TrainPaths:
    root: Path

    @property
    def rows(self) -> Path:
        return self.root / ROWS_NAME

    @property
    def complete(self) -> Path:
        return self.root / COMPLETE_NAME

    @property
    def unlisted(self) -> Path:
        return self.root / UNLISTED_NAME

    @property
    def anomalies(self) -> Path:
        return self.root / ANOMALY_NAME

    @property
    def trip(self) -> Path:
        return self.root / TRIP_NAME


def train_paths(train_root: Path) -> TrainPaths:
    return TrainPaths(Path(train_root) / TRAIN_DET_DIR)


def train_store_state(
    events: Iterable[str],
    *,
    completions: cd.CompletionLog,
    store: TrainDeterminationStore,
    unlisted: cd.CompletionLog | None = None,
    retry_unlisted: bool = False,
) -> cd.StoreState | None:
    """Which events are finished (the TRAIN completion log, and the unlisted log unless
    ``retry_unlisted``) and which markets are final (the TRAIN rows). None when a read fails:
    unknown, never "nothing done"."""
    events = list(events)
    try:
        marked = set(completions.read())
        if unlisted is not None and not retry_unlisted:
            marked |= set(unlisted.read())
        final = store.final_tickers()
    except (OSError, cd.CorruptLog):
        return None
    return cd.StoreState(done={e for e in events if e in marked}, final=final)


# ── the reader: R2's TRAIN determinations (0c and 26, 2026-10-30) ──────────────────────────


def _aware_iso(value: Any) -> bool:
    """True for exactly what ``_row`` writes: an ISO-8601 instant IN UTC, spelled ``+00:00``.
    R2's reduction orders ``fetched_at`` as STRINGS, which is time order only within one
    offset spelling (tau, #2760: ``12:30-04:00``, i.e. 16:30Z, lost to ``13:00+00:00``)."""
    if not isinstance(value, str) or not value.endswith("+00:00"):
        return False
    try:
        datetime.fromisoformat(value)  # a "+00:00" suffix that parses IS a zero offset
    except ValueError:
        return False
    return True


class TrainRowsRefused(ValueError):
    """A TRAIN determination record is not one this capture wrote for THIS split: the R2 input
    is refused whole, never filtered. The message names the record's index and the field,
    never a value."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def train_rows_from_records(
    records: Iterable[Mapping[str, Any]], split: CryptoSplit
) -> list[dict[str, Any]]:
    """R2's determination rows (``check_r2(..., vd_source="train_files")``) from the TRAIN
    determination records, with no I/O: the ONE validation of them, for both the gmk path form
    (:func:`read_train_rows`) and the packet builder, which gets the records shipped as lines.

    Every record must have exactly :data:`TRAIN_COLUMNS`, ``role`` :data:`ROLE` and this
    split's ``split_sha256``; then ``hunt_crypto.assert_train_only`` (every row dated inside
    TRAIN by its ticker). Else :class:`TrainRowsRefused` (or ``TrainOnlyRefused``). Returns the
    latest row per ``requested_ticker`` (fetched_at, then determination_id: R2's own
    reduction), sorted by ticker."""
    from sibyl.research import hunt_crypto  # noqa: PLC0415 — loads sibyl.domains (never at import)
    from sibyl.research.hunt_crypto_terms import _latest_vd  # noqa: PLC0415 — R2's reduction

    rows: list[dict[str, Any]] = []
    for i, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            raise TrainRowsRefused("NOT_A_RECORD", f"record {i}")
        if set(rec) != set(TRAIN_COLUMNS):
            missing, extra = (
                sorted(set(TRAIN_COLUMNS) - set(rec)),
                sorted(set(rec) - set(TRAIN_COLUMNS)),
            )
            raise TrainRowsRefused("COLUMNS", f"record {i}: missing {missing}, extra {extra}")
        if rec["role"] != ROLE:
            raise TrainRowsRefused("ROLE", f"record {i}: role is not {ROLE!r}")
        if rec["split_sha256"] != split.sha256:
            raise TrainRowsRefused("SPLIT_SHA_MISMATCH", f"record {i}: not split {split.sha256}")
        if not isinstance(rec["requested_ticker"], str):
            raise TrainRowsRefused("TICKER", f"record {i}: requested_ticker is not a string")
        # the outcome fields describe venue_ticker: the writer sets it to requested_ticker (or
        # None when the venue named none), so any other value is refused, never dated around
        if rec["venue_ticker"] not in (None, rec["requested_ticker"]):
            raise TrainRowsRefused("VENUE_TICKER", f"record {i}: venue_ticker != requested_ticker")
        # R2 keeps the latest row per ticker by (fetched_at, determination_id) as STRINGS: a
        # null or non-ISO fetched_at would sort after every real one and displace it (#2759
        # review), so both must be what the writer writes
        if not isinstance(rec["determination_id"], str) or not _aware_iso(rec["fetched_at"]):
            raise TrainRowsRefused("FETCHED_AT", f"record {i}: fetched_at or determination_id")
        rows.append(dict(rec))
    hunt_crypto.assert_train_only((), rows, split)
    latest = _latest_vd(rows)
    return [dict(latest[t]) for t in sorted(latest)]


def read_train_rows(
    train_root: Path, split: CryptoSplit, *, data_base: Path
) -> list[dict[str, Any]]:
    """:func:`train_rows_from_records` over ``<train_root>/determinations/determinations.jsonl``,
    for a caller on gmk: the paths through ``hunt_crypto.assert_train_only`` (none may resolve
    into the holdout) BEFORE the file is opened, then read by the capture logs' torn-tail rule:
    the LAST line is ignored when it is not a complete record (no newline yet, unparsable, or
    not a JSON object), exactly what the writer's append can leave; any other bad line is
    ``crypto_determinations.CorruptLog``. An
    absent file is no rows. A well-formed record that is not a valid TRAIN row, even the last,
    is refused (:func:`train_rows_from_records`), never skipped."""
    from sibyl.research import hunt_crypto  # noqa: PLC0415 — loads sibyl.domains (never at import)

    paths = train_paths(train_root)
    hunt_crypto.assert_train_only([paths.root, paths.rows], (), split, data_base=data_base)
    # ANY JSON object passes the read: a complete record with a wrong role, split or column
    # set is REFUSED by train_rows_from_records, never dropped as a "torn tail"; only a last
    # line that is not a complete JSON object is (the logs' tail rule)
    return train_rows_from_records(_AnyRecordLog(paths.rows)._records(), split)


class _AnyRecordLog(cd._JsonlLog):
    @staticmethod
    def _valid(rec: dict[str, Any]) -> bool:
        return isinstance(rec, dict)
