"""The hunt's ``wx_quotes`` rows from the v4 recorder's replayed book (weather-20).

``scripts/hunt/wx20_book_extract.py`` replays the recorder's parquet on gmk
(:mod:`sibyl.research.weather_v4.book_replay`) into a 5-minute grid of top-of-book quotes.
This module turns that grid into rows with EXACTLY the ``wx_quotes`` columns
``scripts/hunt/sql/wx_export_quotes.sql`` produces (``hunt_weather.SOURCE_QUOTE_COLUMNS``), so the
hunt sandbox reads the 20-series population through the same view.

THE CLOCK COMES FROM THE VENUE (ADR-031; tau's ruling 2026-10-23). Each series' settlement
station and time zone are read from ``domains/weather/venue_rules_snapshot.json``: the
series' ``rules_primary`` names the NWS climate report (``... recorded at Chicago (CLIMDW)
...``), the report's station is ``K`` + its three letters, and the station's zone is the NWS
station record captured beside it. No series list or offset is written here.
``research/weather_v4/stations.py`` is NOT read for the clock; :func:`disagreements` reports
where it differs from the venue (a test pins the result).

THE SETTLEMENT DAY. The rules say "the maximum temperature recorded at <city> (CLIxxx) for
<date>": the NWS climate report for that date, whose day is 00:00-24:00 local STANDARD time
(:func:`climate_day.climate_day_utc`). ``ttc_h`` is hours from the quote to that day's end,
the same definition ``wx_export_quotes.sql`` uses (its hardcoded ``off`` hours are the
standard offsets: CHI 6, DEN 7, LAX 8, MIA 5, NY 5; a test pins the agreement).

ROW RULES (each declared on the packet's data card):

* one row per (ticker, grid instant) on a ``cadence_s`` grid (UTC-aligned), from the
  replay's valid books only, with BOTH a YES bid and a YES ask (the ledger export's "touch");
* ``predicted_at = quote_observed_at = the instant``, ``quote_age_s = 0``: the replayed book
  is the venue's state at that instant (the replay refuses a book that is not provably
  current: no snapshot yet, a sequence gap, a dropped connection, or 120 s without a frame);
* ``0 < ttc_h <= MAX_TTC_H``: decided before the climate day ends, within 48 h of it;
* target date in ``[train_start, train_end]`` and the instant before ``as_of``;
* cents: the bid rounds DOWN and the ask UP to a whole cent (conservative for a taker);
  :class:`QuoteBuild` counts the sub-cent quotes so the rounding is never silent.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sibyl.research.weather_v4.climate_day import climate_day_utc

SNAPSHOT_PATH = (
    Path(__file__).resolve().parents[2] / "domains" / "weather" / "venue_rules_snapshot.json"
)
MAX_TTC_H = 48.0
MICRO_PER_CENT = 10_000
NS = 1_000_000_000
_CLI = re.compile(r"recorded at (?P<city>.+?) ?\((?P<cli>CLI[A-Z]{3})\)")
_TICKER = re.compile(r"^(?P<series>[A-Z]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})-\S+$")
_MON = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


class QuoteSourceError(ValueError):
    """The v4 source cannot be turned into rows honestly (no venue clock for a series, a
    malformed grid line)."""


@dataclass(frozen=True)
class VenueClock:
    """One series' settlement station and zone, as the venue snapshot states them."""

    series: str
    cli_code: str
    icao: str
    tz: str

    def day_end(self, day: date) -> datetime:
        """The UTC end of ``day``'s climate day (local standard time)."""
        return climate_day_utc(self.tz, day)[1]


def load_clocks(path: Path = SNAPSHOT_PATH) -> dict[str, VenueClock]:
    """Every daily-HIGH series in the venue snapshot whose rules name a CLI report with a
    captured NWS station record. A series whose rules or station cannot be read is left out
    (and then refused by :func:`quote_rows` if the recorder recorded it)."""
    snap = json.loads(Path(path).read_text(encoding="utf-8"))
    stations = snap["nws_stations"]
    out: dict[str, VenueClock] = {}
    for series, row in sorted(snap["series"].items()):
        m = _CLI.search(str(row.get("rules_primary") or ""))
        if m is None:
            continue
        icao = "K" + m.group("cli")[3:]
        rec = stations.get(icao)
        if rec is None or not rec.get("tz"):
            continue
        out[series] = VenueClock(series, m.group("cli"), icao, str(rec["tz"]))
    return out


def disagreements(
    stations: Iterable[Any], clocks: Mapping[str, VenueClock]
) -> list[tuple[str, str, str | None, str | None]]:
    """``(series, field, stations.py value, venue value)`` for every station or zone that
    ``weather_v4.stations.STATIONS`` states differently from the venue snapshot, and every
    series one has and the other lacks."""
    out: list[tuple[str, str, str | None, str | None]] = []
    for st in stations:
        clk = clocks.get(st.series)
        if clk is None:
            out.append((st.series, "series", st.series, None))
            continue
        if st.icao != clk.icao:
            out.append((st.series, "icao", st.icao, clk.icao))
        if st.tz != clk.tz:
            out.append((st.series, "tz", st.tz, clk.tz))
    return out


def target_date(ticker: str) -> date | None:
    m = _TICKER.match(ticker)
    if m is None or m.group("mon") not in _MON:
        return None
    try:
        return date(2000 + int(m.group("yy")), _MON[m.group("mon")], int(m.group("dd")))
    except ValueError:
        return None


@dataclass(frozen=True)
class GridTop:
    ticker: str
    at_ns: int
    yes_bid_micro: int | None
    yes_ask_micro: int | None


def read_grid(path: Path) -> Iterator[GridTop]:
    """The ``G`` lines of a ``wx20_book_extract.py`` output (gzip CSV)."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        yield from parse_grid(fh)


def parse_grid(lines: Iterable[str]) -> Iterator[GridTop]:
    for n, line in enumerate(lines, 1):
        if not line.startswith("G,"):
            continue
        parts = line.rstrip("\n").split(",")
        if len(parts) != 6:
            raise QuoteSourceError(f"grid line {n}: {len(parts)} fields")
        _, ticker, at, bid, ask, _changed = parts
        yield GridTop(ticker, int(at), int(bid) if bid else None, int(ask) if ask else None)


def read_stats(path: Path) -> dict[str, int]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("S,"):
                return dict(json.loads(line[2:]))
    raise QuoteSourceError(f"{path}: no S (stats) line: the extract did not finish")


def _iso(ns: int) -> str:
    sec, rem = divmod(ns, NS)
    return datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%S") + f".{rem // 1000:06d}Z"


def bid_cents(micro: int) -> int:
    return micro // MICRO_PER_CENT


def ask_cents(micro: int) -> int:
    return -(-micro // MICRO_PER_CENT)


@dataclass
class QuoteBuild:
    rows: list[dict[str, Any]] = field(default_factory=list)
    census: dict[str, int] = field(default_factory=dict)

    def count(self, key: str) -> None:
        self.census[key] = self.census.get(key, 0) + 1


def quote_rows(
    tops: Iterable[GridTop],
    *,
    clocks: Mapping[str, VenueClock],
    train_start: str,
    train_end: str,
    as_of: str,
    cadence_s: int,
) -> QuoteBuild:
    """``wx_quotes`` rows (``hunt_weather.SOURCE_QUOTE_COLUMNS``) from replayed grid tops; see the
    module docstring for every rule. Raises :class:`QuoteSourceError` for a series with no
    venue clock: a row is never given a guessed close."""
    if cadence_s <= 0 or cadence_s % 60:
        raise QuoteSourceError(f"cadence_s={cadence_s} is not a positive whole minute")
    ts, te = date.fromisoformat(train_start), date.fromisoformat(train_end)
    cut = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    cut_ns = int(cut.timestamp()) * NS
    step = cadence_s * NS
    out = QuoteBuild()
    ends: dict[tuple[str, date], int] = {}
    for top in tops:
        out.count("grid_tops")
        if top.at_ns % step:
            continue
        out.count("on_cadence")
        td = target_date(top.ticker)
        if td is None:
            out.count("ticker_unparsed")
            continue
        series = top.ticker.split("-", 1)[0]
        clk = clocks.get(series)
        if clk is None:
            raise QuoteSourceError(f"{top.ticker}: series {series} has no venue clock")
        if not ts <= td <= te:
            out.count("outside_train_dates")
            continue
        if top.at_ns >= cut_ns:
            out.count("at_or_after_as_of")
            continue
        if top.yes_bid_micro is None or top.yes_ask_micro is None:
            out.count("one_sided")
            continue
        key = (series, td)
        if key not in ends:
            ends[key] = int(clk.day_end(td).timestamp()) * NS
        ttc_h = round((ends[key] - top.at_ns) / NS / 3600.0, 3)
        if not 0 < ttc_h <= MAX_TTC_H:
            out.count("ttc_out_of_range")
            continue
        if top.yes_bid_micro % MICRO_PER_CENT or top.yes_ask_micro % MICRO_PER_CENT:
            out.count("subcent_rounded")
        iso = _iso(top.at_ns)
        out.rows.append(
            {
                "prediction_id": f"v4:{top.ticker}@{iso}",
                "ticker": top.ticker,
                "event_ticker": "-".join(top.ticker.split("-")[:2]),
                "series": series,
                "target_date": td.isoformat(),
                "predicted_at": iso,
                "quote_observed_at": iso,
                "yes_bid": bid_cents(top.yes_bid_micro),
                "yes_ask": ask_cents(top.yes_ask_micro),
                "quote_age_s": 0,
                "ttc_h": ttc_h,
            }
        )
    out.rows.sort(key=lambda r: r["prediction_id"])
    out.census["rows"] = len(out.rows)
    return out


HOLE_ZONE = "America/New_York"
HOLE_MISSING_FRACTION = 0.9
#: An hour bin missing MORE than this fraction of its slots is named on the card's note.
HOLE_PARTIAL_FRACTION = 0.5
DAY_S = 86400


def _circular_runs(selected: set[int], step: int) -> list[tuple[int, int]]:
    """Maximal runs of ``selected`` bins (seconds of the UTC day, on a ``step`` grid) with
    the day treated as a circle, so 22:00-02:00 is one run. ``(lo, hi)`` with ``hi`` the end
    of the run's last bin; ``hi <= lo`` for a run across 00:00Z; a run over every bin is
    ``(0, DAY_S)``. Ordered by ``lo``."""
    n = DAY_S // step
    sel = [k * step in selected for k in range(n)]
    if all(sel):
        return [(0, DAY_S)]
    gap = next((k for k in range(n) if not sel[k]), None)
    if gap is None or not any(sel):
        return []
    runs: list[tuple[int, int]] = []
    first: int | None = None
    for i in range(1, n + 1):
        k = (gap + i) % n
        if sel[k] and first is None:
            first = k
        elif not sel[k] and first is not None:
            runs.append((first * step, k * step))
            first = None
    return sorted(runs)


def _run_len(run: tuple[int, int]) -> int:
    lo, hi = run
    return hi - lo if hi > lo else hi - lo + DAY_S


def _in_run(tod: int, run: tuple[int, int]) -> bool:
    lo, hi = run
    return lo <= tod < hi if hi > lo else tod >= lo or tod < hi


def _hhmm(sec: int) -> str:
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}Z"


def same_day_hole(
    rows: Iterable[Mapping[str, Any]],
    *,
    clocks: Mapping[str, VenueClock],
    cadence_s: int,
    as_of: str,
    zone: str = HOLE_ZONE,
) -> dict[str, Any]:
    """The recorder's daily same-day hole for ``zone``'s series, MEASURED from ``rows``.

    A slot is one (event, cadence instant) inside the event's own climate day and before
    ``as_of``; it is covered when ``rows`` hold a quote for that event at that instant. Slots
    are binned by UTC time of day (``by_hour_utc``: bin -> [missing, slots]), the day read as
    a circle. The hole (``window_utc``) is the longest run of bins missing at least
    ``HOLE_MISSING_FRACTION`` of their slots (a tie: the earliest start); ``partial_utc``
    lists every run of bins missing more than ``HOLE_PARTIAL_FRACTION``. Only events with at
    least one row count, so a whole-day recorder outage is not read as part of the hole."""
    cut = int(datetime.fromisoformat(as_of.replace("Z", "+00:00")).timestamp())
    covered: dict[tuple[str, str], set[int]] = {}
    for r in rows:
        clk = clocks.get(str(r["series"]))
        if clk is None or clk.tz != zone:
            continue
        at = int(datetime.fromisoformat(str(r["predicted_at"]).replace("Z", "+00:00")).timestamp())
        covered.setdefault((str(r["series"]), str(r["target_date"])), set()).add(at)
    bins: dict[int, list[int]] = {}  # second of UTC day -> [slots, missing]
    slots: list[tuple[int, bool]] = []
    for (series, td), seen in covered.items():
        start, end = climate_day_utc(clocks[series].tz, date.fromisoformat(td))
        t = -(-int(start.timestamp()) // cadence_s) * cadence_s
        while t < min(int(end.timestamp()), cut):
            tod = t % DAY_S
            miss = t not in seen
            b = bins.setdefault(tod, [0, 0])
            b[0] += 1
            b[1] += miss
            slots.append((tod, miss))
            t += cadence_s
    full = {tod for tod, (n, m) in bins.items() if m >= HOLE_MISSING_FRACTION * n}
    partial = {tod for tod, (n, m) in bins.items() if m > HOLE_PARTIAL_FRACTION * n}
    runs = _circular_runs(full, cadence_s)
    best = max(runs, key=lambda r: (_run_len(r), -r[0])) if runs else None
    inside = [m for tod, m in slots if best is not None and _in_run(tod, best)]
    outside = [m for tod, m in slots if best is None or not _in_run(tod, best)]
    return {
        "zone": zone,
        "series": sorted({s for s, _ in covered}),
        "events": len(covered),
        "window_utc": [None, None] if best is None else [_hhmm(best[0]), _hhmm(best[1])],
        "missing_fraction_threshold": HOLE_MISSING_FRACTION,
        "slots_in_window": len(inside),
        "missing_in_window": sum(inside),
        "slots_outside_window": len(outside),
        "missing_outside_window": sum(outside),
        "partial_fraction_threshold": HOLE_PARTIAL_FRACTION,
        "partial_utc": [[_hhmm(lo), _hhmm(hi)] for lo, hi in _circular_runs(partial, cadence_s)],
        "by_hour_utc": {_hhmm(tod): [bins[tod][1], bins[tod][0]] for tod in sorted(bins)},
    }


def hole_note(hole: Mapping[str, Any]) -> str:
    """The data-card note declaring :func:`same_day_hole`'s measurement: the near-total
    window and EVERY bin run missing more than the partial threshold."""
    lo, hi = hole["window_utc"]
    pct = round(100 * hole["partial_fraction_threshold"])
    partial = ", ".join(f"{a}-{b}" for a, b in hole["partial_utc"]) or "none"
    head = (
        f"recorder hole: none near-total for {hole['zone']} series' same-day markets"
        if lo is None
        else f"recorder hole: {hole['zone']} series ({len(hole['series'])}) have no quotes for "
        f"their same-day market between {lo} and {hi} daily (measured: "
        f"{hole['missing_in_window']} of {hole['slots_in_window']} same-day slots in that "
        f"window missing, vs {hole['missing_outside_window']} of "
        f"{hole['slots_outside_window']} outside it)"
    )
    return (
        f"{head}; UTC hours with more than {pct}% of same-day slots missing: {partial} "
        "(per-hour [missing, slots] in wx_quotes_source.same_day_hole.by_hour_utc); a spec "
        "deciding there has few or no TRAIN quotes."
    )


# ── reality contact: the v4 replay vs the ledger's own quotes ─────────────────────────


def iso_to_ns(text: str) -> int:
    """An ISO-8601 UTC instant (``...Z`` or with an offset) in integer nanoseconds."""
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise QuoteSourceError(f"{text!r} has no zone")
    whole = int(t.replace(microsecond=0).timestamp())
    return whole * NS + t.microsecond * 1000


def probe_lines(ledger_rows: Iterable[Mapping[str, Any]]) -> str:
    """``key,ticker,at_ns`` CSV for ``wx20_book_extract.py --probes``: one line per ledger
    quote, at its ``quote_observed_at``."""
    return "".join(
        f"{r['prediction_id']},{r['ticker']},{iso_to_ns(str(r['quote_observed_at']))}\n"
        for r in ledger_rows
    )


@dataclass(frozen=True)
class ProbeResult:
    key: str
    yes_bid_micro: int | None
    yes_ask_micro: int | None
    valid: bool
    #: The probe instant minus the replayed book's last change before it (None: no book).
    book_age_ns: int | None = None


def parse_probes(lines: Iterable[str]) -> dict[str, ProbeResult]:
    out: dict[str, ProbeResult] = {}
    for n, line in enumerate(lines, 1):
        if not line.startswith("P,"):
            continue
        parts = line.rstrip("\n").split(",")
        if len(parts) != 7:
            raise QuoteSourceError(f"probe line {n}: {len(parts)} fields")
        _, key, ticker, at, bid, ask, ch = parts
        out[key] = ProbeResult(
            key,
            int(bid) if bid else None,
            int(ask) if ask else None,
            bool(ticker),
            int(at) - int(ch) if at and ch else None,
        )
    return out


def compare(
    ledger_rows: Iterable[Mapping[str, Any]],
    probes: Mapping[str, ProbeResult],
    tol_c: int = 0,
) -> dict[str, Any]:
    """Per ledger quote: does the replayed book at its ``quote_observed_at`` show the same
    YES bid and ask, within ``tol_c`` cents on each side? Returns X-of-N counts by class:

    * ``no_probe``: the extract has no answer for it (a probe was not sent / not returned);
    * ``no_valid_book``: the replay had no provably-current book at that instant;
    * ``one_sided``: the replayed book lacks a side the ledger quoted;
    * ``match`` / ``mismatch`` (bid and ask both within ``tol_c``), with the signed
      differences (replay minus ledger) of the mismatches tallied per side."""
    n = 0
    cls: dict[str, int] = {}
    diffs: dict[str, dict[int, int]] = {"bid": {}, "ask": {}}

    def bump(k: str) -> None:
        cls[k] = cls.get(k, 0) + 1

    for r in ledger_rows:
        n += 1
        p = probes.get(str(r["prediction_id"]))
        if p is None:
            bump("no_probe")
            continue
        if not p.valid:
            bump("no_valid_book")
            continue
        if p.yes_bid_micro is None or p.yes_ask_micro is None:
            bump("one_sided")
            continue
        db = bid_cents(p.yes_bid_micro) - int(r["yes_bid"])
        da = ask_cents(p.yes_ask_micro) - int(r["yes_ask"])
        if abs(db) <= tol_c and abs(da) <= tol_c:
            bump("match")
            continue
        bump("mismatch")
        for side, d in (("bid", db), ("ask", da)):
            if d:
                diffs[side][d] = diffs[side].get(d, 0) + 1
    return {"n": n, "tol_c": tol_c, "classes": dict(sorted(cls.items())),
            "mismatch_diffs": {s: dict(sorted(v.items())) for s, v in diffs.items()}}  # fmt: skip
