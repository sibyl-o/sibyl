#!/usr/bin/env python3
"""Extract top-of-book quotes from the v4 recorder's parquet on gmk (weather-20 hunt source).

Usage::

    scripts/hunt/wx20_book_extract.py --start 2026-10-07 --end 2026-10-22 \\
        --out wx20_tops.csv.gz [--probes ledger_probes.csv] [--grid-s 300] [--ssh-host gmk]

READ-ONLY ON gmk. ``--local`` (on gmk itself: the daily forward look) runs the same
program as a local subprocess instead of over ssh. Otherwise it runs ONE ssh command:
gmk's own interpreter executes the SOURCE of
``sibyl/research/weather_v4/book_replay.py`` (plus the small driver below), shipped
zlib+base64 on the command line, so no file is ever copied to gmk and nothing is written
there. The program reads ``<root>/<UTC date>/*.parquet`` for every date folder in
``[start, end]`` and prints CSV on stdout, which is gzipped locally into ``--out``:

* ``G,<ticker>,<at_ns>,<yes_bid_micro>,<yes_ask_micro>,<changed_ns>``: every valid book's
  top at each ``--grid-s`` UTC-aligned instant, for weather daily-HIGH tickers whose target
  date D has ``at < D+2 00:00Z`` (the local builder cuts to the climate day);
* ``P,<key>,<ticker>,<at_ns>,<bid>,<ask>,<changed_ns>``: the top at each probe instant
  (``--probes``: CSV ``key,ticker,at_ns`` lines, sent on ssh stdin), empty fields when the
  book was not valid there;
* ``S,<json>``: the replay's counters (snapshots, deltas, seq gaps, drops, and the REST QA
  comparison ``qa_match`` / ``qa_mismatch``: the venue's own REST book vs the replay).

No venue call is made (the parquet is what the recorder already captured).
"""

from __future__ import annotations

import argparse
import base64
import gzip
import shlex
import subprocess
import sys
import zlib
from collections.abc import Sequence
from datetime import date
from pathlib import Path

REPLAY_SRC = Path(__file__).resolve().parents[2] / "src/sibyl/research/weather_v4/book_replay.py"
REMOTE_PYTHON = "/home/sibyl/sibyl/.venv/bin/python"
REMOTE_ROOT = "/home/sibyl/sibyl/data/v4_forward/kalshi_book"

#: Appended to book_replay.py's source and executed on gmk. argv: root start end grid_s.
DRIVER = r"""
import sys as _sys, glob as _glob, os as _os, csv as _csv, re as _re
from datetime import date as _date, datetime as _dt, timedelta as _td, timezone as _tz
_root, _start, _end, _grid = _sys.argv[1], _sys.argv[2], _sys.argv[3], int(_sys.argv[4])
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
_probes = [(k, t, int(n)) for k, t, n in _csv.reader(_sys.stdin) if k]
_MON = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_TD = _re.compile(r"^KXHIGH[A-Z]+-(\d{2})([A-Z]{3})(\d{2})-")
_lim = {}
def _keep(ticker, at_ns):
    lim = _lim.get(ticker)
    if lim is None:
        m = _TD.match(ticker)
        lim = 0
        if m and m.group(2) in _MON:
            d = _date(2000 + int(m.group(1)), _MON[m.group(2)], int(m.group(3)))
            lim = int(_dt(d.year, d.month, d.day, tzinfo=_tz.utc).timestamp() + 2 * 86400) * NS
        _lim[ticker] = lim
    return at_ns < lim
_s = int(_dt.fromisoformat(_start).replace(tzinfo=_tz.utc).timestamp()) * NS
_e = int((_dt.fromisoformat(_end) + _td(days=1)).replace(tzinfo=_tz.utc).timestamp()) * NS
_w = _sys.stdout.write
_f = lambda v: "" if v is None else str(v)
_sys.stderr.write("files=%d probes=%d\n" % (len(_paths), len(_probes)))
for _kind, _x in run(iter_parquet(_paths), grid_s=_grid, start_ns=_s, end_ns=_e,
                     probes=_probes, keep_ticker=_keep):
    if _kind == "grid":
        _q = (_x.ticker, _x.at_ns, _f(_x.yes_bid), _f(_x.yes_ask), _x.changed_ns)
        _w("G,%s,%d,%s,%s,%d\n" % _q)
    elif _kind == "probe":
        _k, _t = _x
        if _t is None:
            _w("P,%s,,,,,\n" % _k)
        else:
            _q = (_k, _t.ticker, _t.at_ns, _f(_t.yes_bid), _f(_t.yes_ask), _t.changed_ns)
            _w("P,%s,%s,%d,%s,%s,%d\n" % _q)
    else:
        import json as _json
        _w("S," + _json.dumps(_x, sort_keys=True) + "\n")
"""


def remote_program(driver: str = DRIVER) -> str:
    """The exact program text gmk executes: book_replay.py's source, then the driver
    (``crypto_book_extract.py`` passes its own)."""
    src = REPLAY_SRC.read_text(encoding="utf-8")
    if "from sibyl" in src or "import sibyl" in src:
        raise RuntimeError("book_replay.py must not import sibyl: it runs on gmk standalone")
    return src + "\n" + driver


def remote_argv(
    start: str, end: str, grid_s: int, host: str | None, root: str = REMOTE_ROOT, *,
    driver: str = DRIVER, extra: Sequence[str] = (),
) -> list[str]:  # fmt: skip
    """The ssh command that runs the program on ``host``; with ``host`` None (``--local``:
    already ON gmk, the daily forward look's timer) the same command with no ssh. ``extra``
    is appended to the program's argv (after ``grid_s``)."""
    program = remote_program(driver).encode("utf-8")
    blob = base64.b64encode(zlib.compress(program, 9)).decode("ascii")
    boot = (
        "import base64,zlib,sys;sys.argv[0]='book_replay';"
        f"exec(compile(zlib.decompress(base64.b64decode('{blob}')),'book_replay','exec'))"
    )
    cmd = ["nice", "-n", "19", REMOTE_PYTHON, "-c", boot, root, start, end, str(grid_s), *extra]
    if host is None:
        return cmd
    return ["ssh", "-o", "BatchMode=yes", host, shlex.join(cmd)]


def write_extract(argv_: Sequence[str], out: Path, stdin: bytes = b"") -> int:
    """Run ``argv_``, gzip its stdout into ``out`` (via ``out.partial``, renamed only on exit
    0): 0, or 1 with nothing at ``out``."""
    tmp = out.with_name(out.name + ".partial")
    with (
        gzip.open(tmp, "wb") as fh,
        subprocess.Popen(list(argv_), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc,
    ):
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(stdin)
        proc.stdin.close()
        for chunk in iter(lambda: proc.stdout.read(1 << 20), b""):  # type: ignore[union-attr]
            fh.write(chunk)
        rc = proc.wait()
    if rc != 0:
        tmp.unlink(missing_ok=True)
        print(f"ERROR remote exited {rc}", file=sys.stderr)
        return 1
    tmp.rename(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--start", required=True, type=date.fromisoformat)
    ap.add_argument("--end", required=True, type=date.fromisoformat)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--probes", type=Path, default=None)
    ap.add_argument("--grid-s", type=int, default=300)
    ap.add_argument("--ssh-host", default="gmk")
    ap.add_argument("--local", action="store_true",
                    help="on gmk itself: no ssh, the same program and root")  # fmt: skip
    args = ap.parse_args(argv)
    if args.end < args.start or not 60 <= args.grid_s <= 3600:
        print("REFUSED bad --start/--end/--grid-s", file=sys.stderr)
        return 2
    if args.out.exists():
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    probes = args.probes.read_bytes() if args.probes else b""
    host = None if args.local else args.ssh_host
    argv_ = remote_argv(args.start.isoformat(), args.end.isoformat(), args.grid_s, host)
    return write_extract(argv_, args.out, probes)


if __name__ == "__main__":
    raise SystemExit(main())
