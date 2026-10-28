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
* ``S,<json>``: the replay's counters, the discovery counts, and the extract's own range:
  ``extract_start`` / ``extract_end`` (the UTC date folders read), ``grid_s`` and
  ``series``. A look refuses an extract whose range or series is not its charge's
  (``look_reader``: EXTRACT_RANGE_*, EXTRACT_GRID_MISMATCH, EXTRACT_SERIES_MISMATCH).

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
_FIELDS = __FIELDS__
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
_s = int(_dt.fromisoformat(_start).replace(tzinfo=_tz.utc).timestamp()) * NS
_e = int((_dt.fromisoformat(_end) + _td(days=1)).replace(tzinfo=_tz.utc).timestamp()) * NS
for _kind, _x in run(iter_parquet(_paths), grid_s=_grid, start_ns=_s, end_ns=_e,
                     keep_ticker=_keep):
    if _kind == "grid":
        _q = (_x.ticker, _x.at_ns, _f(_x.yes_bid), _f(_x.yes_ask), _x.changed_ns)
        _w("G,%s,%d,%s,%s,%d\n" % _q)
    elif _kind == "stats":
        _rng = {"extract_start": _start, "extract_end": _end, "grid_s": _grid,
                "series": list(_series)}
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


def remote_program() -> str:
    """The exact program text gmk executes."""
    return str(_wx20().remote_program(DRIVER))


def remote_argv(
    start: str, end: str, grid_s: int, host: str | None, series: tuple[str, ...] = SERIES_DEFAULT
) -> list[str]:
    """The ssh command (``host`` None: the same command, run locally on gmk)."""
    out: list[str] = _wx20().remote_argv(
        start, end, grid_s, host, REMOTE_ROOT, driver=DRIVER, extra=[",".join(series)]
    )
    return out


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
    if args.out.exists():
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    host = None if args.local else args.ssh_host
    argv_ = remote_argv(args.start.isoformat(), args.end.isoformat(), args.grid_s, host, series)
    return int(_wx20().write_extract(argv_, args.out))


if __name__ == "__main__":
    raise SystemExit(main())
