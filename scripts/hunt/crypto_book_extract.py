#!/usr/bin/env python3
"""Extract the crypto recorder's book on gmk for a crypto forward look (crypto plan step 6).

Usage::

    scripts/hunt/crypto_book_extract.py --start 2026-11-02 --end 2026-11-09 \\
        --out crypto_tops.csv.gz [--grid-s 300] [--series KXBTC,KXETH] [--ssh-host gmk | --local]

READ-ONLY ON gmk, and the same transport as ``wx20_book_extract.py`` (whose
:func:`remote_argv` and :func:`write_extract` it calls): gmk's own interpreter runs the SOURCE
of ``sibyl/research/weather_v4/book_replay.py`` plus :data:`DRIVER`, shipped on the command
line; nothing is copied to or written on gmk. The program reads
``<root>/<UTC date>/*.parquet`` for every date folder in ``[start, end]`` (the crypto
recorder's root, ``configs/book_recorder_series.toml`` ``[recorders.crypto]``) and prints
CSV on stdout, gzipped locally into ``--out``:

* ``G,<ticker>,<at_ns>,<yes_bid_micro>,<yes_ask_micro>,<changed_ns>``: every valid book's
  top at each ``--grid-s`` UTC-aligned instant, for the tickers of ``--series`` (an empty
  side is an empty field). A book that is not provably current there (no snapshot yet, a
  sequence gap, a dropped connection, 120 s without a frame) is NO line: a missing quote,
  never a carried-forward one;
* ``M,<json>``: each distinct venue market object the recorder's discovery listed
  (``markets_page``), projected to :data:`MARKET_FIELDS`: the strikes and times are the
  venue's own fields, never parsed from a ticker;
* ``C,<json>``: each distinct ``partition_check`` the recorder made (its ``series``,
  ``event_ticker``, ``ok``, ``reason`` and the event's full ``tickers`` ladder);
* ``D,<json>``: ``{event, settlement_ts, yes_ticker}`` for each finished event of ``--series``
  in the determination capture's completion log (:data:`DETERMINATIONS_FILE`) that carries
  the venue's per-market settlement instants (verbatim strings) and its one YES ticker;
  never its verdict. Only an event whose ticker's ET date is in the extract's range (the day
  before ``start``, whose last ET hours the ``start`` UTC folder holds, through ``end``)
  and on or after the committed split's ``forward_start`` (baked into the program by
  :func:`driver`); every other is dropped and counted (``determinations_out_of_range``);
* ``S,<json>``: the replay's counters, the discovery counts, and the extract's own range:
  ``extract_start`` / ``extract_end`` (the UTC date folders read), ``grid_s``, ``series``,
  ``extracted_at`` (taken BEFORE the files are listed) and the determination counts
  (``determinations_read`` None: no completion log was read). A look refuses an extract
  whose range or series is not its charge's (``look_reader``: EXTRACT_RANGE_*,
  EXTRACT_GRID_MISMATCH, EXTRACT_SERIES_MISMATCH, ANCHOR_PUBLIC_UNVERIFIED).

No venue call is made. The local reader is :mod:`sibyl.research.hunt_crypto_forward`.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from datetime import date
from pathlib import Path
from typing import Any

REMOTE_ROOT = "/home/sibyl/sibyl/data/crypto_forward/kalshi_book"
#: The crypto determination capture's completion log (crypto_capture_determinations.py,
#: under data/crypto_forward/): one JSON line per finished event; 26's capture adds each
#: market's venue ``settlement_ts`` (``{ticker: string | null}``) to it.
DETERMINATIONS_FILE = "/home/sibyl/sibyl/data/crypto_forward/crypto_determination_complete.jsonl"
#: the v1 population's series (plan §8 A6: KXBTC / KXETH hourlies; KXSOL is not recorded)
SERIES_DEFAULT = ("KXBTC", "KXETH")
#: The venue market fields an ``M`` line carries (``hunt_crypto.build_view``'s market row).
MARKET_FIELDS = ("ticker", "event_ticker", "strike_type", "floor_strike", "cap_strike",
                 "open_time", "close_time")  # fmt: skip

#: Appended to book_replay.py's source and executed on gmk. argv: root start end grid series.
DRIVER = r"""
import sys as _sys, glob as _glob, os as _os, json as _json
from datetime import date as _date, datetime as _dt, timedelta as _td, timezone as _tz
_root, _start, _end, _grid = _sys.argv[1], _sys.argv[2], _sys.argv[3], int(_sys.argv[4])
_series = tuple(s for s in _sys.argv[5].split(",") if s)
_det_path = _sys.argv[6]
_FIELDS = __FIELDS__
# a D line only for a forward-dated event inside the extract's ET range
_FWD = _date.fromisoformat(__FORWARD_START__)
_d_lo = max(_date.fromisoformat(_start) - _td(days=1), _FWD)
_d_hi = _date.fromisoformat(_end)
_MON = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG",
                                    "SEP", "OCT", "NOV", "DEC"), 1)}
def _ev_day(ev):
    p = ev.split("-")
    if len(p) < 2 or len(p[1]) != 9 or p[1][2:5] not in _MON:
        return None
    try:
        return _date(2000 + int(p[1][:2]), _MON[p[1][2:5]], int(p[1][5:7]))
    except ValueError:
        return None
# BEFORE the files are listed: rows written after the listing are never read, so the
# extract covers the recorder's data no later than this instant
_extracted_at = _dt.now(_tz.utc).isoformat()
_days = []
_d = _date.fromisoformat(_start)
while _d <= _date.fromisoformat(_end):
    _days.append(_d.isoformat()); _d += _td(days=1)
def _fkey(p):
    h, pid, n = _os.path.basename(p)[:-8].split("_")
    return (h, int(pid), int(n))
_paths = []
for _day in _days:
    _paths += sorted(_glob.glob(_os.path.join(_root, _day, "*.parquet")), key=_fkey)
_pre = tuple(s + "-" for s in _series)
def _keep(ticker, at_ns):
    return ticker.startswith(_pre)
_w = _sys.stdout.write
_f = lambda v: "" if v is None else str(v)
_seen = set()
_disc = {"markets_pages": 0, "partition_checks": 0, "discovery_unreadable": 0}
def _discovery(paths):
    import pyarrow.parquet as _pq
    for p in paths:
        # the raw column is the bulk of a file: read only the discovery rows' raws
        t = _pq.read_table(p, columns=["kind", "type", "raw"],
                           filters=[("kind", "==", "discovery")])
        types, raws = t.column("type").to_pylist(), t.column("raw").to_pylist()
        for i in range(len(types)):
            try:
                obj = _json.loads(raws[i])
            except (TypeError, ValueError):
                _disc["discovery_unreadable"] += 1
                continue
            if types[i] == "markets_page":
                _disc["markets_pages"] += 1
                for m in obj.get("markets") or ():
                    if not str(m.get("ticker", "")).startswith(_pre):
                        continue
                    line = "M," + _json.dumps({k: m.get(k) for k in _FIELDS}, sort_keys=True)
                    if line not in _seen:
                        _seen.add(line); _w(line + "\n")
            elif types[i] == "partition_check":
                _disc["partition_checks"] += 1
                if str(obj.get("series")) not in _series:
                    continue
                _ks = ("series", "event_ticker", "ok", "reason", "tickers")
                keep = {k: obj.get(k) for k in _ks}
                line = "C," + _json.dumps(keep, sort_keys=True)
                if line not in _seen:
                    _seen.add(line); _w(line + "\n")
_sys.stderr.write("files=%d\n" % len(_paths))
_discovery(_paths)
# the venue's settlement instants (the crypto determination capture's completion log):
# {event, settlement_ts} only, never its verdict; a torn LAST line is ignored, any other
# unreadable line is counted
_det = {"determinations_read": None, "determinations_with_settlement": 0,
        "determinations_unreadable": 0, "determinations_out_of_range": 0}
if _os.path.exists(_det_path):
    with open(_det_path, encoding="utf-8") as _fh:
        _text = _fh.read()
    _lines = _text.split("\n")
    # a TORN tail is the last piece when the file does not end in a newline; a complete
    # last line (newline-terminated) that does not parse is damage, and is counted
    _torn = len(_lines) - 1 if not _text.endswith("\n") else -1
    _det["determinations_read"] = 0
    for _i, _ln in enumerate(_lines):
        if not _ln.strip():
            continue
        try:
            _o = _json.loads(_ln)
        except ValueError:
            if _i != _torn:
                _det["determinations_unreadable"] += 1
            continue
        _det["determinations_read"] += 1
        _ev, _map = str(_o.get("event", "")), _o.get("settlement_ts")
        if not _ev.startswith(_pre) or not isinstance(_map, dict):
            continue
        _day_ev = _ev_day(_ev)
        if _day_ev is None or not _d_lo <= _day_ev <= _d_hi:
            _det["determinations_out_of_range"] += 1
            continue
        _det["determinations_with_settlement"] += 1
        _rec = {"event": _ev, "settlement_ts": _map, "yes_ticker": _o.get("yes_ticker")}
        _w("D," + _json.dumps(_rec, sort_keys=True) + "\n")
_s = int(_dt.fromisoformat(_start).replace(tzinfo=_tz.utc).timestamp()) * NS
_e = int((_dt.fromisoformat(_end) + _td(days=1)).replace(tzinfo=_tz.utc).timestamp()) * NS
for _kind, _x in run(iter_parquet(_paths), grid_s=_grid, start_ns=_s, end_ns=_e,
                     keep_ticker=_keep):
    if _kind == "grid":
        _q = (_x.ticker, _x.at_ns, _f(_x.yes_bid), _f(_x.yes_ask), _x.changed_ns)
        _w("G,%s,%d,%s,%s,%d\n" % _q)
    elif _kind == "stats":
        _rng = {"extract_start": _start, "extract_end": _end, "grid_s": _grid,
                "series": list(_series), "extracted_at": _extracted_at, **_det}
        _w("S," + _json.dumps({**_x, **_disc, **_rng}, sort_keys=True) + "\n")
""".replace("__FIELDS__", repr(MARKET_FIELDS))


def _wx20() -> Any:
    """``wx20_book_extract.py`` (a script), for its transport."""
    name = "hunt_wx20_book_extract"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parent / "wx20_book_extract.py"
        )
        if spec is None or spec.loader is None:
            raise ImportError("scripts/hunt/wx20_book_extract.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def driver() -> str:
    """:data:`DRIVER` with the committed split's ``forward_start`` baked in."""
    from sibyl.research.hunt_crypto_split import load_crypto_split

    return DRIVER.replace("__FORWARD_START__", repr(load_crypto_split().forward_start.isoformat()))


def remote_program() -> str:
    """The exact program text gmk executes."""
    return str(_wx20().remote_program(driver()))


def remote_argv(
    start: str, end: str, grid_s: int, host: str | None, series: tuple[str, ...] = SERIES_DEFAULT,
    determinations: str = DETERMINATIONS_FILE,
) -> list[str]:  # fmt: skip
    """The ssh command (``host`` None: the same command, run locally on gmk)."""
    out: list[str] = _wx20().remote_argv(
        start, end, grid_s, host, REMOTE_ROOT, driver=driver(),
        extra=[",".join(series), determinations],
    )  # fmt: skip
    return out


def forward_range_problem(start: date, end: date, split: Any = None) -> str | None:
    """Why the extract may not read ``[start, end]`` (None: it may): it is a FORWARD reader
    (plan §9.2), and its folders are UTC dates, whose first hours are the PREVIOUS ET day
    (00:00Z is 20:00 ET), so ``start``'s previous day must already be forward-dated by the
    committed split (``hunt_crypto_split``): no holdout or TRAIN quote is ever read."""
    from datetime import timedelta

    from sibyl.research.hunt_crypto_split import ROUTE_FORWARD, load_crypto_split

    s = split if split is not None else load_crypto_split()
    first_et = start - timedelta(days=1)
    if first_et < s.train_start or s.route(first_et) != ROUTE_FORWARD or end < start:
        return (
            f"--start {start}: its first UTC hours are ET {first_et}, not forward-dated"
            f" (the forward family starts {s.forward_start}; --start >= the day after)"
        )
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--start", required=True, type=date.fromisoformat)
    ap.add_argument("--end", required=True, type=date.fromisoformat)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--grid-s", type=int, default=300)
    ap.add_argument("--series", default=",".join(SERIES_DEFAULT))
    ap.add_argument("--ssh-host", default="gmk")
    ap.add_argument("--local", action="store_true",
                    help="on gmk itself: no ssh, the same program and root")  # fmt: skip
    args = ap.parse_args(argv)
    series = tuple(s for s in args.series.split(",") if s)
    if args.end < args.start or not 60 <= args.grid_s <= 3600 or args.grid_s % 60:
        print("REFUSED bad --start/--end/--grid-s", file=sys.stderr)
        return 2
    if (
        not series
        or len(set(series)) != len(series)
        or not all(s.isalnum() and s.isupper() for s in series)
    ):
        print(f"REFUSED --series {args.series!r}", file=sys.stderr)
        return 2
    problem = forward_range_problem(args.start, args.end)
    if problem:
        print(f"REFUSED {problem}", file=sys.stderr)
        return 2
    if args.out.exists():
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    host = None if args.local else args.ssh_host
    argv_ = remote_argv(args.start.isoformat(), args.end.isoformat(), args.grid_s, host, series)
    return int(_wx20().write_extract(argv_, args.out))


if __name__ == "__main__":
    raise SystemExit(main())
