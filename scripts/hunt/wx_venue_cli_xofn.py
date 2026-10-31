#!/usr/bin/env python3
"""X of N: the venue's weather verdict vs the verdict the NWS CLI high implies (read-only, gmk).

Usage (on gmk, piped, so it runs against gmk's checkout and data)::

    ssh gmk-ts 'cd /home/sibyl/sibyl && .venv/bin/python - --since 2026-07-01' \\
        < scripts/hunt/wx_venue_cli_xofn.py > xofn.json

VERDICT SOURCES (both read under ``default_transaction_read_only=on``, ``BEGIN READ ONLY``):
- ``core5``: ``venue_determination`` (domain weather), the 5 series the paper book trades.
- ``wx20``: ``weather_research_determination`` (migration 076, #2676), the research clone the
  v4 determinations capture writes for all 20 ``stations.py`` series. ``--table`` picks one.
Per ticker the LATEST USABLE row wins (``fetch_error IS NULL`` and ``attachment = 'confirmed'``;
``fetched_at DESC, determination_id``). An EVENT is (series, day) from the ticker. An event
with a leg that has NO usable row is ``no_verdict`` (census); otherwise it is IN SCOPE when its
day is ``>= --since`` and EVERY leg is ``finalized`` / ``determined`` with result ``yes`` /
``no`` (else ``not_settled``, census).

GEOMETRY from each leg's OWN ``rules_primary``, read by the R4 doctor probe's whole-text parser
(``sibyl.doctor.probes.venue_rules.rules_identity``): "between a-b" is YES iff a <= h <= b,
"less than c" iff h < c, "greater than f" iff h > f. A leg whose text that parser rejects, or
whose metric is not the max or whose unit is not °F, makes the event ``rules_unreadable``.

WORDING per event from its legs' own source phrase: ``NWS`` ("the national weather service's
climatological report (daily)"), ``TWC`` ("the weather company"), ``MIXED`` or ``OTHER``; an
event with no readable leg falls back to its day (``<= 2026-08-13`` NWS, else TWC) and is
labelled ``NWS(date)`` / ``TWC(date)``.

CLI from the v4 capture's IEM ``json/cli.py`` station-year snapshots
(``<capture>/cli/<stamp>/<ICAO>_<year>.json.gz``), the station from ``stations.py``:
- LATEST issuance: the high in the NEWEST snapshot holding the station-year (``no_cli`` when
  the day is absent or its high is not a number, IEM's "M");
- FIRST issuance: the high in the EARLIEST snapshot stamped at or after the day's readiness
  instant (D+1 17:00Z, the capture's own ``cli_history`` rule) that holds the day. For a day
  before the capture began (2026-10-02) that snapshot is weeks later, so it is "the first the
  capture saw", not the first the NWS issued: ``first_snapshot`` is reported with it.
- E4 (#2445): ``first != latest`` and the venue YES set equals the FIRST-issuance implied set.

Also per event: ``ladder_complete`` (the readable legs form the venue's partition: one less
tail, contiguous whole-degree 'between' rungs, one greater tail), and per leg the rules text's
CLI code against ``stations.py`` (``station_code_mismatch``; TWC-era texts name it, NWS-era do
not). Output: one JSON document. Outcome counts are reported: weather has no holdout firewall.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from sibyl.doctor.probes.venue_rules import rules_identity
from sibyl.research.weather_v4.stations import BY_SERIES

CAPTURE = Path("/home/sibyl/sibyl/data/v4_forward/capture")
TABLES = {"core5": "venue_determination", "wx20": "weather_research_determination"}
DECIDED = frozenset({"finalized", "determined"})
NWS_LAST_DAY = date(2026, 8, 13)  # the last NWS-worded event day, all 5 core series (0c, q5)
READY_UTC = time(17, 0)  # forward.MORNING_END_UTC
_TICKER = re.compile(r"^(KXHIGH[A-Z]+)-(\d{2})([A-Z]{3})(\d{2})-")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_SNAP = re.compile(r"^\d{8}T\d{6}Z$")
_SOURCES = {
    "the weather company": "TWC",
    "the national weather service's climatological report (daily)": "NWS",
}


def sql(table: str) -> str:
    """The latest USABLE row per requested ticker (``fetch_error IS NULL`` and ``attachment =
    'confirmed'``), or, for a ticker with none, its latest row flagged unusable (a 404'd
    archive ask): ``[ticker, status, result, rules, usable]``."""
    return (
        "SELECT json_build_array(requested_ticker, venue_status, venue_result, "
        "coalesce(venue_rules_primary, ''), usable)::text FROM (SELECT DISTINCT ON "
        "(requested_ticker) requested_ticker, venue_status, venue_result, venue_rules_primary, "
        "(fetch_error IS NULL AND attachment = 'confirmed') AS usable "
        f"FROM {table} WHERE domain = 'weather' "
        "AND requested_ticker ~ '^KXHIGH[A-Z]+-[0-9]{2}[A-Z]{3}[0-9]{2}-' "
        "ORDER BY requested_ticker, (fetch_error IS NULL AND attachment = 'confirmed') DESC, "
        "fetched_at DESC, determination_id) z"
    )


def read_rows(table: str) -> list[list[str]]:
    out = subprocess.run(
        ["docker", "exec", "-i", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
         "sibyl-db-1", "psql", "-X", "-U", "sibyl", "-d", "sibyl", "-At", "-v", "ON_ERROR_STOP=1"],
        input=f"BEGIN READ ONLY;\n{sql(table)};\nROLLBACK;\n",
        capture_output=True, text=True, check=True, timeout=120,
    ).stdout  # fmt: skip
    return [json.loads(ln) for ln in out.splitlines() if ln.startswith("[")]


def ticker_day(ticker: str) -> tuple[str, date] | None:
    m = _TICKER.match(ticker)
    if m is None or m[3] not in _MONTHS:
        return None
    return m[1], date(2000 + int(m[2]), _MONTHS.index(m[3]) + 1, int(m[4]))


def strike_yes(strike: tuple[str, float | None, float | None], high: float) -> bool:
    """The rules' geometry (parity-pinned to ``forward.strike_yes`` by a test)."""
    kind, floor, cap = strike
    if kind == "between":
        assert floor is not None and cap is not None
        return floor <= high <= cap
    if kind == "less":
        assert cap is not None
        return high < cap
    if kind == "greater":
        assert floor is not None
        return high > floor
    raise ValueError(f"unknown strike kind {kind!r}")


def ladder_complete(strikes: Sequence[tuple[str, float | None, float | None]]) -> bool:
    """The legs form the venue's partition: one less tail (cap c), 'between' rungs [a, b] with
    the first a == c, each next a == the previous b + 1, and one greater tail (floor == the last
    b)."""
    less = [s for s in strikes if s[0] == "less"]
    greater = [s for s in strikes if s[0] == "greater"]
    bands = sorted((s for s in strikes if s[0] == "between"), key=lambda s: s[1] or 0)
    if len(less) != 1 or len(greater) != 1 or not bands:
        return False
    if less[0][2] != bands[0][1] or greater[0][1] != bands[-1][2]:
        return False
    return all(b[1] == a[2] + 1 for a, b in zip(bands, bands[1:], strict=False))  # type: ignore[operator]


def cli_history(
    snaps: Sequence[tuple[datetime, Mapping[str, Any]]], day: date
) -> list[tuple[str, Any]]:
    """[(snapshot stamp, high)] over the snapshots stamped at or after ``day``'s readiness,
    oldest first, one entry per CHANGE of the high (the capture's ``cli_history`` rule)."""
    ready = datetime.combine(day + timedelta(days=1), READY_UTC, tzinfo=UTC)
    out: list[tuple[str, Any]] = []
    for ts, rows in sorted(snaps, key=lambda s: s[0]):
        if ts < ready or day.isoformat() not in rows:
            continue
        h = rows[day.isoformat()]
        if not out or out[-1][1] != h:
            out.append((f"{ts:%Y%m%dT%H%M%SZ}", h))
    return out


def _num(h: Any) -> float | None:
    return h if isinstance(h, int | float) and not isinstance(h, bool) else None


def classify(
    legs: Sequence[tuple[str, str, str, str]],
    series: str,
    day: date,
    latest: Any,
    history: Sequence[tuple[str, Any]],
) -> dict[str, Any]:
    """One in-scope event: ``legs`` are (ticker, status, result, rules). Returns its class
    (``agree`` / ``disagree`` / ``incomplete`` / ``no_cli`` / ``rules_unreadable``), its
    wording, and the detail. ``incomplete``: the legs read hold neither the venue's YES rung
    nor the CLI-implied one (both sets empty), so nothing is compared; ``e4`` needs the
    venue's YES set non-empty (never two empty sets)."""
    ids = [(t, res, rules_identity(r)) for t, _, res, r in legs]
    srcs = {_SOURCES.get(i.source, "OTHER") for _, _, i in ids if i is not None}
    if not srcs:
        src = "NWS(date)" if day <= NWS_LAST_DAY else "TWC(date)"
    else:
        src = srcs.pop() if len(srcs) == 1 else "MIXED"
    st = BY_SERIES[series]
    code_mismatch = [
        t for t, _, i in ids if i is not None and i.cli_code not in (None, "CLI" + st.icao[1:])
    ]
    out: dict[str, Any] = {"series": series, "date": day.isoformat(), "src": src,
                           "code_mismatch": code_mismatch, "rungs": len(legs)}  # fmt: skip
    bad = sorted(t for t, _, i in ids if i is None or i.metric != "max" or i.unit != "F")
    if bad:
        return {**out, "cls": "rules_unreadable", "unreadable": bad}
    legs_k = [(t, res, i.strike) for t, res, i in ids if i is not None]
    out["ladder_complete"] = ladder_complete([k for *_, k in legs_k])
    h = _num(latest)
    if h is None:
        return {**out, "cls": "no_cli"}
    venue_yes = sorted(t for t, res, _ in legs_k if res == "yes")
    implied = {t: strike_yes(k, h) for t, _, k in legs_k}
    cli_yes = sorted(t for t, v in implied.items() if v)
    first = _num(history[0][1]) if history else None
    first_yes = None if first is None else sorted(t for t, _, k in legs_k if strike_yes(k, first))
    out.update(
        cli_high_latest=h, cli_high_first=first,
        first_snapshot=history[0][0] if history else None,
        rung_agree=sum((res == "yes") == implied[t] for t, res, _ in legs_k),
        venue_yes=venue_yes, cli_yes=cli_yes,
    )  # fmt: skip
    if not venue_yes and not cli_yes:
        return {**out, "cls": "incomplete"}
    if venue_yes == cli_yes:
        return {**out, "cls": "agree"}
    e4 = first is not None and first != h and bool(venue_yes) and venue_yes == first_yes
    return {**out, "cls": "disagree", "cli_first_yes": first_yes, "e4": e4}


def load_cli(
    root: Path, icaos: Iterable[str], years: Iterable[int]
) -> dict[str, list[tuple[datetime, dict[str, Any]]]]:
    """Per ICAO, [(snapshot instant, {valid: high})] over every snapshot that holds it, the
    station-year files of every year in ``years`` merged per snapshot."""
    out: dict[str, list[tuple[datetime, dict[str, Any]]]] = defaultdict(list)
    for snap in sorted(p for p in (root / "cli").iterdir() if _SNAP.match(p.name) and p.is_dir()):
        ts = datetime.strptime(snap.name, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        for icao in icaos:
            highs: dict[str, Any] = {}
            for year in sorted(set(years)):
                f = snap / f"{icao}_{year}.json.gz"
                if f.is_file():
                    payload = json.loads(gzip.decompress(f.read_bytes()))
                    highs.update({r["valid"]: r.get("high") for r in payload.get("results", [])})
            if highs:
                out[icao].append((ts, highs))
    return out


def run(
    rows: Sequence[Sequence[str]],
    cli: Mapping[str, Sequence[tuple[datetime, Mapping[str, Any]]]],
    since: date,
) -> dict[str, Any]:
    events: dict[tuple[str, date], list[tuple[str, str, str, str]]] = defaultdict(list)
    skipped: Counter[str] = Counter()
    unusable: set[tuple[str, date]] = set()
    for t, status, result, rules, usable in rows:
        got = ticker_day(t)
        if got is None or got[0] not in BY_SERIES:
            skipped["ticker_or_series_unknown"] += 1
            continue
        if not usable:
            unusable.add(got)
        events[got].append((t, status or "", result or "", rules or ""))
    census: Counter[str] = Counter(skipped)
    by: dict[str, Counter[str]] = defaultdict(Counter)
    detail: list[dict[str, Any]] = []
    for (series, day), legs in sorted(events.items()):
        if day < since:
            continue
        if (series, day) in unusable:  # a leg with no usable verdict row at all
            census["no_verdict"] += 1
            continue
        if not all(st in DECIDED and res in ("yes", "no") for _, st, res, _ in legs):
            census["not_settled"] += 1
            continue
        snaps = cli.get(BY_SERIES[series].icao, [])
        latest = snaps[-1][1].get(day.isoformat()) if snaps else None
        ev = classify(legs, series, day, latest, cli_history(snaps, day))
        c = by[f"{series}|{ev['src']}"]
        c["in_scope"] += 1
        c[ev["cls"]] += 1
        c["rungs"] += ev["rungs"]
        if ev["cls"] in ("agree", "disagree"):
            c["compared"] += 1
            c["rung_compared"] += ev["rungs"]
            c["rung_agree"] += ev["rung_agree"]
            c["ladder_complete"] += int(ev["ladder_complete"])
            c["e4"] += int(ev.get("e4", False))
        c["station_code_mismatch"] += len(ev["code_mismatch"])
        if ev["cls"] in ("disagree", "rules_unreadable") or ev["code_mismatch"]:
            detail.append(ev)
    return {
        "census": dict(census),
        "by": {k: dict(v) for k, v in sorted(by.items())},
        "detail": detail,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--since", type=date.fromisoformat, default=date(2026, 7, 1))
    p.add_argument("--table", choices=sorted(TABLES), action="append")
    p.add_argument("--capture", type=Path, default=CAPTURE)
    a = p.parse_args(argv)
    query_at = datetime.now(UTC)
    snaps = sorted(s.name for s in (a.capture / "cli").iterdir() if _SNAP.match(s.name))
    icaos = sorted({s.icao for s in BY_SERIES.values()})
    # the station-year files of every year from --since through the query (tau, fold 2)
    cli = load_cli(a.capture, icaos, range(a.since.year, query_at.year + 1))
    out: dict[str, Any] = {
        "query_at": query_at.isoformat(), "since": a.since.isoformat(),
        "cli_snapshots": {"n": len(snaps), "first": snaps[0] if snaps else None,
                          "newest": snaps[-1] if snaps else None},
    }  # fmt: skip
    for name in a.table or sorted(TABLES):
        out[name] = {
            "table": TABLES[name],
            "sql": sql(TABLES[name]),
            **run(read_rows(TABLES[name]), cli, a.since),
        }
    out["finished_at"] = datetime.now(UTC).isoformat()
    json.dump(out, sys.stdout, indent=1, default=str)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
