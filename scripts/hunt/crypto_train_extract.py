#!/usr/bin/env python3
"""Extract the crypto backfill store's TRAIN rows on gmk for a crypto TRAIN packet (crypto plan
step 5a).

Usage::

    scripts/hunt/crypto_train_extract.py --train-end 2026-06-21 --out crypto_train.jsonl.gz \\
        [--series KXBTC,KXETH] [--ssh-host gmk | --local]

READ-ONLY ON gmk, and the transport of ``wx20_book_extract.py`` (whose :func:`write_extract`
it calls): gmk's own interpreter runs :data:`DRIVER`, shipped on the command line; nothing is
copied to or written on gmk. The driver imports gmk's installed
``sibyl.research.hunt_crypto_split`` (the firewall: this file may not name the holdout root),
loads gmk's committed split, and lists ``<split.train_root>/{markets,candles}/<SERIES>/*.parquet``
under gmk's checkout and nothing else. Before any file is opened, EVERY listed path must pass
``hunt_crypto_split.holdout_path_problem`` on gmk (realpath, then the holdout root by inode
identity and by name), and must not resolve under the split's ``forward_backfill_root``: one
that fails stops the extract with nothing printed (exit 3). It prints JSON lines, gzipped
locally into ``--out``:

* ``M,<json>``: each market row (``crypto_backfill.MARKET_SCHEMA``'s columns) whose venue
  ``close_time`` is on an ET day on or before ``--train-end``;
* ``C,<json>``: each candle row (``CANDLE_SCHEMA``) of those markets' events;
* ``S,<json>``: ``train_end``, ``series``, ``extracted_at`` (taken BEFORE the files are
  listed), ``files_markets`` / ``files_candles`` and ``listing_sha256`` (sha256 of the sorted
  relative paths with their sizes), the row counts, ``rows_after_train_end`` (markets cut),
  gmk's ``split_sha256`` and ``firewall_sha256`` (sha256 of gmk's ``hunt_crypto_split.py``).

The local reader is :func:`read_extract`: it refuses a missing or second ``S`` line, an
unparsable line, a split or firewall that is not this checkout's (``EXTRACT_SPLIT_SKEW``,
``EXTRACT_FIREWALL_SKEW``), a series or train_end that is not the one asked, and then hands
every path and row to ``hunt_crypto.assert_train_only`` (TRAIN family) before anything is
computed: never filtered.

Exit codes: 0 written; 1 the remote run or transport failed (nothing written); 2 refused
arguments or an existing ``--out``.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

#: gmk's checkout: the data base the split's relative roots join to.
REMOTE_BASE = "/home/sibyl/sibyl"
SERIES_DEFAULT = ("KXBTC", "KXETH")

#: Executed on gmk by gmk's interpreter. argv: data_base train_end series.
DRIVER = r"""
import sys as _sys, os as _os, glob as _glob, json as _json, hashlib as _hl
from datetime import date as _date, datetime as _dt, timezone as _tz
from pathlib import Path as _P
from zoneinfo import ZoneInfo as _Z
import sibyl.research.hunt_crypto_split as _hcs
_base, _te, _series = _P(_sys.argv[1]), _date.fromisoformat(_sys.argv[2]), _sys.argv[3].split(",")
_split = _hcs.load_crypto_split()
_ET = _Z("America/New_York")
# BEFORE the files are listed: a file written after the listing is never read
_extracted_at = _dt.now(_tz.utc).isoformat()
_train = _base / _split.train_root
_fwd = _P(_os.path.realpath(_base / _split.forward_backfill_root))
_paths = []
for _kind in ("markets", "candles"):
    for _s in _series:
        _paths += sorted(_glob.glob(str(_train / _kind / _s / "*.parquet")))
for _p in _paths:
    _why = _hcs.holdout_path_problem(_p, _split, data_base=_base)
    _real = _P(_os.path.realpath(_p))
    if _why is None and (_real == _fwd or _fwd in _real.parents):
        _why = "%s resolves under the forward backfill root (%s)" % (_p, _real)
    if _why is not None:
        _sys.stderr.write("REFUSED %s\n" % _why)
        _sys.exit(3)
import pyarrow.parquet as _pq
_w = _sys.stdout.write
_rel = sorted((str(_P(_p).relative_to(_train)), _os.path.getsize(_p)) for _p in _paths)
_listing = _hl.sha256(_json.dumps(_rel).encode()).hexdigest()
def _et_day(v):
    try:
        t = _dt.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone(_ET).date() if t.tzinfo is not None else None
_keep, _cut, _nm, _nc = set(), 0, 0, 0
_fm = [p for p in _paths if "/markets/" in p]
_fc = [p for p in _paths if "/candles/" in p]
for _p in _fm:
    for _r in _pq.read_table(_p).to_pylist():
        _d = _et_day(_r.get("close_time"))
        if _d is not None and _d > _te:
            _cut += 1
            continue
        _keep.add(_r.get("event_ticker"))
        _w("M," + _json.dumps(_r, sort_keys=True, default=str) + "\n"); _nm += 1
for _p in _fc:
    for _r in _pq.read_table(_p).to_pylist():
        if _r.get("event_ticker") in _keep:
            _w("C," + _json.dumps(_r, sort_keys=True, default=str) + "\n"); _nc += 1
_fw = _hl.sha256(open(_hcs.__file__, "rb").read()).hexdigest()
_w("S," + _json.dumps({
    "train_end": _te.isoformat(), "series": _series, "extracted_at": _extracted_at,
    "train_root": str(_split.train_root), "files_markets": len(_fm), "files_candles": len(_fc),
    "listing_sha256": _listing, "markets_rows": _nm, "candles_rows": _nc,
    "rows_after_train_end": _cut, "split_sha256": _split.sha256, "firewall_sha256": _fw,
}, sort_keys=True) + "\n")
"""


class ExtractRefused(Exception):
    """The extract cannot be used: ``code`` names why."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class TrainExtract:
    markets: list[dict[str, Any]]
    candles: list[dict[str, Any]]
    summary: dict[str, Any]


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


def remote_argv(train_end: str, series: Sequence[str], host: str | None) -> list[str]:
    """The command gmk runs (``host`` None: the same command, run on gmk itself)."""
    import base64
    import shlex
    import zlib

    blob = base64.b64encode(zlib.compress(DRIVER.encode("utf-8"), 9)).decode("ascii")
    boot = (
        "import base64,zlib,sys;sys.argv[0]='crypto_train_extract';"
        f"exec(compile(zlib.decompress(base64.b64decode('{blob}')),'crypto_train_extract','exec'))"
    )
    cmd = ["nice", "-n", "19", _wx20().REMOTE_PYTHON, "-c", boot, REMOTE_BASE, train_end,
           ",".join(series)]  # fmt: skip
    if host is None:
        return cmd
    return ["ssh", "-o", "BatchMode=yes", host, shlex.join(cmd)]


def _local_firewall_sha() -> str:
    from sibyl.research import hunt_crypto_split

    return hashlib.sha256(Path(hunt_crypto_split.__file__).read_bytes()).hexdigest()


def read_extract(
    path: Path, *, train_end: str, series: Sequence[str] = SERIES_DEFAULT, split: Any = None
) -> TrainExtract:
    """The extract's rows, checked (module docstring). Raises :class:`ExtractRefused`, or
    ``hunt_crypto.TrainOnlyRefused`` from the TRAIN firewall."""
    from sibyl.research import hunt_crypto
    from sibyl.research.hunt_crypto_split import load_crypto_split

    s = split if split is not None else load_crypto_split()
    markets: list[dict[str, Any]] = []
    candles: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for n, line in enumerate(fh, start=1):
            kind, sep, body = line.rstrip("\n").partition(",")
            try:
                obj = json.loads(body) if sep else None
            except ValueError:
                obj = None
            if not isinstance(obj, dict) or kind not in ("M", "C", "S"):
                raise ExtractRefused("EXTRACT_UNREADABLE", f"{path}: line {n} is not M/C/S JSON")
            if kind == "S":
                if summary is not None:
                    raise ExtractRefused("EXTRACT_UNREADABLE", f"{path}: a second S line ({n})")
                summary = obj
            elif summary is not None:
                raise ExtractRefused("EXTRACT_UNREADABLE", f"{path}: line {n} after the S line")
            else:
                (markets if kind == "M" else candles).append(obj)
    if summary is None:
        raise ExtractRefused("EXTRACT_UNREADABLE", f"{path}: no S line (a torn extract)")
    _check_summary(summary, markets, candles, train_end=train_end, series=series, split=s)
    # The inode check ran on gmk (the driver); here the root the rows came from is checked by
    # NAME, relative to this checkout, so a local read never stats gmk's live data tree.
    hunt_crypto.assert_train_only(
        [Path(str(summary["train_root"]))], markets, s,
        pinned_split_sha=str(summary["split_sha256"]),
    )  # fmt: skip
    events = {str(m.get("event_ticker")) for m in markets}
    stray = sorted({str(c.get("event_ticker")) for c in candles} - events)
    if stray:
        raise ExtractRefused("EXTRACT_STRAY_CANDLES", f"candles of {len(stray)} events with no"
                             f" market row (e.g. {stray[0]})")  # fmt: skip
    return TrainExtract(markets, candles, summary)


def _check_summary(
    summary: Mapping[str, Any],
    markets: Sequence[Mapping[str, Any]],
    candles: Sequence[Mapping[str, Any]],
    *,
    train_end: str,
    series: Sequence[str],
    split: Any,
) -> None:
    if summary.get("split_sha256") != split.sha256:
        raise ExtractRefused("EXTRACT_SPLIT_SKEW", f"gmk's split {summary.get('split_sha256')!r}"
                             f" is not this checkout's {split.sha256}")  # fmt: skip
    if summary.get("firewall_sha256") != _local_firewall_sha():
        raise ExtractRefused("EXTRACT_FIREWALL_SKEW", "gmk's hunt_crypto_split.py is not this"
                             " checkout's: deploy, then re-extract")  # fmt: skip
    if summary.get("train_end") != train_end:
        raise ExtractRefused("EXTRACT_TRAIN_END_MISMATCH",
                             f"extract {summary.get('train_end')!r} != {train_end!r}")  # fmt: skip
    if list(summary.get("series") or ()) != list(series):
        raise ExtractRefused("EXTRACT_SERIES_MISMATCH",
                             f"extract {summary.get('series')!r} != {list(series)!r}")  # fmt: skip
    if summary.get("train_root") != str(split.train_root):
        raise ExtractRefused("EXTRACT_ROOT_MISMATCH", f"{summary.get('train_root')!r} is not"
                             f" the split's train_root {str(split.train_root)!r}")  # fmt: skip
    counts = (summary.get("markets_rows"), summary.get("candles_rows"))
    if counts != (len(markets), len(candles)):
        raise ExtractRefused("EXTRACT_UNREADABLE", f"S counts {counts} != rows read"
                             f" {(len(markets), len(candles))}")  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--train-end", required=True, type=date.fromisoformat)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--series", default=",".join(SERIES_DEFAULT))
    ap.add_argument("--ssh-host", default="gmk")
    ap.add_argument("--local", action="store_true", help="on gmk itself: no ssh")
    args = ap.parse_args(argv)
    from sibyl.research.hunt_crypto_split import load_crypto_split

    split = load_crypto_split()
    series = tuple(s for s in args.series.split(",") if s)
    if not series or len(set(series)) != len(series) or not set(series) <= set(split.series):
        print(f"REFUSED --series {args.series!r} (the split's: {split.series})", file=sys.stderr)
        return 2
    if not split.train_start <= args.train_end <= split.train_end:
        print(f"REFUSED --train-end {args.train_end}: TRAIN is {split.train_start}.."
              f"{split.train_end}", file=sys.stderr)  # fmt: skip
        return 2
    if args.out.exists():
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    host = None if args.local else args.ssh_host
    return int(_wx20().write_extract(remote_argv(args.train_end.isoformat(), series, host),
                                     args.out))  # fmt: skip


if __name__ == "__main__":
    raise SystemExit(main())
