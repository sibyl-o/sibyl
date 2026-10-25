"""OUR receipt time for each new METAR at the 20 KXHIGH stations (the dead-bracket precondition).

WHY. The dead-bracket lens (structural synthesis 2026-10-24, lens 2) is verified at a median
11c, 25 of 25 legs settled NO, but only for a decision inside about 90-120 s of the
observation's valid time: the crowd sweeps the dead leg at +115 to +165 s. Our IEM capture
fetches the next day, so nobody has measured how fast WE receive a report. This module holds
the rules; ``scripts/weather_v4_metar_receipt.py`` is the daemon that polls and appends, and
``scripts/weather_v4_metar_receipt_summary.py`` reports the per-station lag.

THE FEED. aviationweather.gov's data API, ``GET /api/data/metar?ids=<20 ICAOs>&format=json``:
one request covers every station (read 2026-10-24). Each row has ``rawOb`` (the report),
``obsTime`` (epoch s) and ``receiptTime`` (the feed's own receipt). The response carries
``cache-control: max-age=60``, so a CDN may hand us a copy up to 60 s old; each record keeps
the response's ``date`` and ``age`` headers so that share of the lag can be measured.

WHAT A RECORD IS. One line per NEW report (METAR, SPECI, a correction is a new report):
- ``valid_utc``: the report's own DDHHMMZ group, resolved against the receipt time;
- ``receipt_utc``: OUR first-seen time. It is a wall-clock anchor taken at start plus the
  monotonic clock since, so an NTP step cannot move it (``receipt_wall_utc`` is the raw wall
  clock, for audit). A report already recorded is never recorded again, so a later poll can
  never make it later;
- ``backfill``: true for reports in the first poll after a start. They were published while
  nobody was watching, so their receipt is only an upper bound; the summary leaves them out;
- the temperatures, by the lens's own derivation (``build_dead.py``): the T-group in tenths
  of a degree C and in whole F (C x 1.8 + 32, half-up); without one, the whole-C main group
  read as C - 0.5 (a conservative lower bound); and the 6-hour maximum group ``1snTTT`` in the
  remarks of a report whose synoptic hour (its valid time plus 10 minutes, floored to the
  hour) is 00/06/12/18Z, so valid from hh-0:10 to hh+0:49; its window is the 6 hours before
  that hour. The lens's extra "within 15 minutes" test is kept verbatim but cannot bind
  (the floor puts the synoptic hour at most 10 minutes after the valid time).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from sibyl.civil import Basis, civil_day

FEED = "awc"
AWC_URL = "https://aviationweather.gov/api/data/metar"
#: Identifies us to the feed; deliberately no personal contact.
USER_AGENT = "sibyl-weather-v4-metar-receipt/1 (research receipt-latency logger)"
POLL_S = 30
#: How far back each request asks; reports older than this cannot reappear.
LOOKBACK_H = 2
FILE_NAME = "receipts.jsonl"

_TYPE = re.compile(r"^(METAR|SPECI)\s+")
_COR = re.compile(r"^COR\s+")
_STATION = re.compile(r"^([A-Z][A-Z0-9]{3})\s+")
_TIME = re.compile(r"^(\d{2})(\d{2})(\d{2})Z\b")
_T_GROUP = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")
_MAIN = re.compile(r"(?:^|\s)(M?\d{2})/(?:M?\d{2})?(?=\s|$)")
_SIX = re.compile(r"(?:^|\s)1([01])(\d{3})(?=\s|$)")


class ReportError(ValueError):
    """A report without a station or a valid DDHHMMZ group."""


def c_to_f(c: Decimal) -> int:
    """Whole F from C, half-up (away from zero on .5), the lens's rounding."""
    return int((c * Decimal("1.8") + 32).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _tenths(sign: str, digits: str) -> int:
    return -int(digits) if sign == "1" else int(digits)


@dataclass(frozen=True)
class Report:
    station: str
    raw: str
    kind: str
    valid: datetime
    t_c10: int | None = None
    t_f: int | None = None
    main_c: int | None = None
    six_max_c10: int | None = None
    six_max_f: int | None = None
    six_window_start: datetime | None = None
    feed_receipt: datetime | None = None
    feed_obs: datetime | None = None

    @property
    def value_f(self) -> int | None:
        """This report's own reading for the running max: the T-group, else main C - 0.5."""
        if self.t_f is not None:
            return self.t_f
        if self.main_c is not None:
            return c_to_f(Decimal(self.main_c) - Decimal("0.5"))
        return None

    @property
    def value_src(self) -> str | None:
        if self.t_f is not None:
            return "T"
        return "main" if self.main_c is not None else None


def _valid(day: int, hour: int, minute: int, ref: datetime) -> datetime:
    """The DDHHMMZ instant nearest at or before ``ref`` (+1 h of slack for a fast clock)."""
    if hour > 23 or minute > 59:
        raise ReportError(f"bad time group {day:02d}{hour:02d}{minute:02d}Z")
    year, month = ref.year, ref.month
    for _ in range(2):
        try:
            got = datetime(year, month, day, hour, minute, tzinfo=UTC)
        except ValueError:
            got = None
        if got is not None and got <= ref + timedelta(hours=1):
            return got
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    raise ReportError(f"time group {day:02d}{hour:02d}{minute:02d}Z fits no month before {ref}")


def parse_report(raw: str, ref: datetime) -> Report:
    """One raw METAR/SPECI, its valid time resolved against ``ref`` (the receipt time)."""
    text = " ".join(raw.split()).rstrip("=").rstrip()
    m = _TYPE.match(text)
    kind = m[1] if m else "METAR"
    rest = text[m.end() :] if m else text
    rest = _COR.sub("", rest)
    s = _STATION.match(rest)
    if not s:
        raise ReportError(f"no station in {raw!r}")
    rest = _COR.sub("", rest[s.end() :])
    t = _TIME.match(rest)
    if not t:
        raise ReportError(f"no DDHHMMZ group in {raw!r}")
    valid = _valid(int(t[1]), int(t[2]), int(t[3]), ref)
    body, _, remarks = rest.partition(" RMK ")

    t_c10 = t_f = main_c = six_c10 = six_f = None
    six_start = None
    g = _T_GROUP.search(remarks)
    if g:
        t_c10 = _tenths(g[1], g[2])
        t_f = c_to_f(Decimal(t_c10) / 10)
    mg = _MAIN.search(body)
    if mg:
        main_c = -int(mg[1][1:]) if mg[1].startswith("M") else int(mg[1])
    synoptic = (valid + timedelta(minutes=10)).replace(minute=0, second=0, microsecond=0)
    if remarks and synoptic.hour % 6 == 0 and synoptic - valid <= timedelta(minutes=15):
        g6 = _SIX.search(remarks)
        if g6:
            six_c10 = _tenths(g6[1], g6[2])
            six_f = c_to_f(Decimal(six_c10) / 10)
            six_start = synoptic - timedelta(hours=6)
    return Report(s[1], raw, kind, valid, t_c10, t_f, main_c, six_c10, six_f, six_start)


def _iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        got = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def parse_awc(
    rows: Iterable[Any], ref: datetime, stations: set[str], bad: list[str] | None = None
) -> list[Report]:
    """The feed's JSON rows for ``stations``; a row that does not parse goes to ``bad``."""
    out = []
    for row in rows:
        raw = row.get("rawOb") if isinstance(row, Mapping) else None
        if not isinstance(raw, str):
            if bad is not None:
                bad.append(repr(row)[:200])
            continue
        try:
            rep = parse_report(raw, ref)
        except ReportError as exc:
            if bad is not None:
                bad.append(str(exc)[:200])
            continue
        if rep.station not in stations:
            continue
        obs = row.get("obsTime")
        feed_obs = datetime.fromtimestamp(obs, UTC) if isinstance(obs, int | float) else None
        out.append(replace(rep, feed_receipt=_iso(row.get("receiptTime")), feed_obs=feed_obs))
    return out


def running_max_f(reports: Iterable[Report], start: datetime, end: datetime) -> int | None:
    """The lens's running max over a climate day [start, end): each report's own value when
    observed inside it, and a 6-hour maximum whose window lies wholly inside it."""
    values = []
    for r in reports:
        if start <= r.valid < end and r.value_f is not None:
            values.append(r.value_f)
        if r.six_max_f is not None and r.six_window_start is not None:
            if r.six_window_start >= start and r.valid <= end:
                values.append(r.six_max_f)
    return max(values) if values else None


@dataclass(frozen=True)
class Now:
    receipt: datetime
    wall: datetime


class ReceiptClock:
    """UTC that only moves forward: a wall-clock anchor plus the monotonic clock since."""

    def __init__(self, wall: Callable[[], float], monotonic_ns: Callable[[], int]) -> None:
        self._wall, self._mono = wall, monotonic_ns
        self._anchor = datetime.fromtimestamp(wall(), UTC)
        self._anchor_ns = monotonic_ns()

    def now(self) -> Now:
        elapsed = timedelta(microseconds=(self._mono() - self._anchor_ns) // 1000)
        return Now(self._anchor + elapsed, datetime.fromtimestamp(self._wall(), UTC))


def dedupe_key(station: str, raw: str) -> str:
    return f"{station}|{' '.join(raw.split()).rstrip('=').rstrip()}"


@dataclass
class Tracker:
    """First-seen bookkeeping. A key is recorded once; the first poll is backfill."""

    seen: set[str] = field(default_factory=set)
    polls: int = 0

    def observe(self, reports: Sequence[Report], receipt: datetime) -> list[tuple[Report, bool]]:
        backfill = self.polls == 0
        self.polls += 1
        new = []
        for r in reports:
            key = dedupe_key(r.station, r.raw)
            if key in self.seen:
                continue
            self.seen.add(key)
            new.append((r, backfill))
        return new


def _s(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def record(rep: Report, now: Now, *, backfill: bool, poll: Mapping[str, Any]) -> dict[str, Any]:
    """One jsonl row."""
    return {
        "station": rep.station,
        "kind": rep.kind,
        "raw": rep.raw,
        "valid_utc": _s(rep.valid),
        "receipt_utc": _s(now.receipt),
        "receipt_wall_utc": _s(now.wall),
        "receipt_lag_s": (now.receipt - rep.valid).total_seconds(),
        "feed": FEED,
        "feed_receipt_utc": _s(rep.feed_receipt),
        "feed_obs_utc": _s(rep.feed_obs),
        "t_c10": rep.t_c10,
        "t_f": rep.t_f,
        "main_c": rep.main_c,
        "value_f": rep.value_f,
        "value_src": rep.value_src,
        "six_max_c10": rep.six_max_c10,
        "six_max_f": rep.six_max_f,
        "six_window_start_utc": _s(rep.six_window_start),
        "backfill": backfill,
        "poll": dict(poll),
    }


def day_file(root: Path, day: str) -> Path:
    return Path(root) / day / FILE_NAME


def append(root: Path, rows: Sequence[Mapping[str, Any]]) -> list[Path]:
    """Append rows under ``<root>/<receipt UTC date>/receipts.jsonl``, flushed and fsynced."""
    by_day: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_day.setdefault(str(row["receipt_utc"])[:10], []).append(row)
    paths = []
    for day, batch in sorted(by_day.items()):
        path = day_file(root, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for row in batch:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        paths.append(path)
    return paths


def read_rows(path: Path) -> list[dict[str, Any]]:
    """A day's rows; a torn (partial) line from a crash is skipped."""
    out: list[dict[str, Any]] = []
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def load_seen(root: Path, now: datetime) -> set[str]:
    """The keys already recorded today and yesterday (UTC): a restart records nothing twice."""
    seen = set()
    for day in (now - timedelta(days=1), now):
        for row in read_rows(day_file(root, civil_day(day, Basis.INTERNAL_UTC).isoformat())):
            if isinstance(row.get("station"), str) and isinstance(row.get("raw"), str):
                seen.add(dedupe_key(row["station"], row["raw"]))
    return seen
