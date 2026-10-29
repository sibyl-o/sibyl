#!/usr/bin/env python3
"""The crypto holdout exposure scan, REPO side (ADR-032 Amendment 2026-10-29 (c); the audit
``docs/process/2026-10-29-crypto-holdout-exposure.md``): which tracked files name a KXBTC* /
KXETH* ticker dated inside the crypto holdout, and, for fixture files, which outcome-bearing
KEYS they carry. OUTCOME-BLIND: it prints paths, counts and key NAMES only, never a ticker,
a strike or a value.

    python scripts/hunt/crypto_holdout_exposure_scan.py [--root <checkout>] [--json]

THE GRAMMAR. A ticker is ``<SERIES>-<YY><MON><DD><HH>[-<STRIKE>]`` with ``SERIES`` a KXBTC* or
KXETH* series (``crypto_backfill``'s ``_EVENT_RE`` / ``event_et_date``: the ticker IS the ET
wall clock, so ``YYMONDD`` is the event's ET date). Matched case-insensitively and with ``_``
for ``-`` too, so a file NAME such as ``kxbtc_26aug2909.json`` counts. A ticker is
holdout-dated when that ET date is in ``holdout_start..holdout_end`` of the byte-frozen split;
one on an ``excluded_holdout_days`` day (2026-07-15) is listed and counted apart.

THE FILES. ``git ls-files`` under ``--root`` (or ``--paths``, for tests). A path the split's
own firewall refuses (``hunt_crypto_split.holdout_path_problem``) is skipped unread. Each
file's bytes are searched for the grammar (decoded latin-1, so a binary parquet is searched
too); nothing found means nothing printed for it.

THE KEYS (fixture files only: a path with a ``fixtures`` / ``fixture`` component, or a data
file (``.json``, ``.jsonl``, ``.ndjson``, ``.csv``, ``.parquet``) under ``tests/``). For each,
how many times each key of :data:`OUTCOME_KEYS` occurs: as a JSON object key (``.json`` /
``.jsonl``: parsed, keys walked, values never kept), a parquet column (the schema only; no
row is read), a CSV header cell (the first line only), or, for any other file, a quoted key
token (``"result"`` / ``'result'``) followed by ``:`` or ``=``.

Output: one line per file with ``tickers``, ``events``, ``days``, ``excluded_day_tickers``
(all counted in the file's CONTENT), ``name`` (the path itself names one) and the key
counts; then, per holdout ET day with any ticker, the number of files and of distinct
tickers. Exit 0.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from sibyl.research.hunt_crypto_split import CryptoSplit, holdout_path_problem, load_crypto_split

REPO = Path(__file__).resolve().parents[2]

#: Outcome-bearing key NAMES (counted, never read): the venue's settlement fields, ours, and
#: the ledgers' outcome columns.
OUTCOME_KEYS = (
    "result",
    "expiration_value",
    "settlement_value",
    "settlement_value_dollars",
    "settlement_price",
    "settled_price_cents",
    "settlement_ts",
    "settled_at",
    "settled",
    "realized_value",
    "outcome",
    "venue_result",
    "yes_settlement",
)
_DATA_EXT = frozenset({".json", ".jsonl", ".ndjson", ".csv", ".parquet"})
_MON = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_TICKER_RE = re.compile(
    r"(?<![A-Za-z0-9])(KX(?:BTC|ETH)[A-Z]*)[-_]([0-9]{2})(" + "|".join(_MON) + r")([0-9]{2})"
    r"([0-9]{2})?((?:[-_][A-Z0-9.]+)?)",
    re.IGNORECASE,
)
_QUOTED_KEY_RE = re.compile(r"""["'](""" + "|".join(OUTCOME_KEYS) + r""")["']\s*[:=]""")


@dataclass
class FileHit:
    path: str
    tickers: set[str] = field(default_factory=set)
    events: set[str] = field(default_factory=set)
    days: set[date] = field(default_factory=set)
    excluded_day_tickers: int = 0
    name_match: bool = False
    fixture: bool = False
    key_method: str | None = None
    keys: Counter[str] = field(default_factory=Counter)


def _holdout_tickers(text: str, split: CryptoSplit) -> Iterator[tuple[str, str, date]]:
    """``(ticker, event, et_date)`` for each holdout-dated match (normalised upper, ``-``)."""
    for m in _TICKER_RE.finditer(text):
        try:
            d = date(2000 + int(m[2]), _MON.index(m[3].upper()) + 1, int(m[4]))
        except ValueError:
            continue
        if not split.in_holdout(d):
            continue
        event = f"{m[1]}-{m[2]}{m[3]}{m[4]}{m[5] or ''}".upper()
        yield (event + (m[6] or "")).upper().replace("_", "-"), event, d


def is_fixture(path: str) -> bool:
    p = PurePosixPath(path)
    if {"fixtures", "fixture"} & set(p.parts[:-1]):
        return True
    return p.parts[:1] == ("tests",) and p.suffix.lower() in _DATA_EXT


def _walk_keys(value: Any, out: Counter[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if k in OUTCOME_KEYS:
                out[k] += 1
            _walk_keys(v, out)
    elif isinstance(value, list):
        for v in value:
            _walk_keys(v, out)


def outcome_keys(path: Path, raw: bytes) -> tuple[str, Counter[str]]:
    """``(method, {key: count})`` of :data:`OUTCOME_KEYS` in one fixture (module docstring,
    THE KEYS). Values are never returned."""
    out: Counter[str] = Counter()
    suffix = path.suffix.lower()
    text = raw.decode("utf-8", errors="replace")
    if suffix == ".json":
        try:
            _walk_keys(json.loads(text), out)
            return "json", out
        except ValueError:
            pass
    if suffix in (".jsonl", ".ndjson"):
        try:
            for line in text.splitlines():
                if line.strip():
                    _walk_keys(json.loads(line), out)
            return "jsonl", out
        except ValueError:
            out.clear()
    if suffix == ".parquet":
        import pyarrow.parquet as pq

        for name in pq.read_schema(io.BytesIO(raw)).names:
            if name in OUTCOME_KEYS:
                out[name] += 1
        return "parquet_schema", out
    if suffix == ".csv":
        header = next(csv.reader(io.StringIO(text.split("\n", 1)[0])), [])
        for name in header:
            if name.strip() in OUTCOME_KEYS:
                out[name.strip()] += 1
        return "csv_header", out
    for m in _QUOTED_KEY_RE.finditer(text):
        out[m[1]] += 1
    return "quoted_key", out


def git_paths(root: Path) -> list[str]:
    res = subprocess.run(
        ["git", "-C", str(root), "-c", "core.fsmonitor=false", "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    return sorted(p for p in res.stdout.decode().split("\0") if p)


def scan(root: Path, paths: Sequence[str], split: CryptoSplit) -> list[FileHit]:
    hits: list[FileHit] = []
    for rel in paths:
        full = root / rel
        if holdout_path_problem(full, split, data_base=root) is not None or not full.is_file():
            continue
        hit = FileHit(rel)
        hit.name_match = any(True for _ in _holdout_tickers(rel, split))
        found = list(_holdout_tickers(full.read_bytes().decode("latin-1"), split))
        if not found and not hit.name_match:
            continue
        for ticker, event, d in found:
            hit.tickers.add(ticker)
            hit.events.add(event)
            hit.days.add(d)
        hit.excluded_day_tickers = sum(
            1 for t in hit.tickers if _ticker_day(t) in split.excluded_holdout_days
        )
        hit.fixture = is_fixture(rel)
        if hit.fixture:
            hit.key_method, hit.keys = outcome_keys(full, full.read_bytes())
        hits.append(hit)
    return hits


def _ticker_day(ticker: str) -> date:
    code = ticker.split("-")[1]
    return date(2000 + int(code[:2]), _MON.index(code[2:5]) + 1, int(code[5:7]))


def report(hits: Sequence[FileHit], split: CryptoSplit, *, head: str) -> dict[str, Any]:
    per_day: dict[date, dict[str, set[str]]] = defaultdict(
        lambda: {"files": set(), "tickers": set()}
    )
    for h in hits:
        for t in h.tickers:
            d = _ticker_day(t)
            per_day[d]["files"].add(h.path)
            per_day[d]["tickers"].add(t)
    return {
        "head": head,
        "split_sha256": split.sha256,
        "holdout": f"{split.holdout_start}..{split.holdout_end}",
        "excluded_holdout_days": sorted(str(d) for d in split.excluded_holdout_days),
        "files": [
            {
                "path": h.path,
                "tickers": len(h.tickers),
                "events": len(h.events),
                "days": len(h.days),
                "excluded_day_tickers": h.excluded_day_tickers,
                "name": h.name_match,
                "fixture": h.fixture,
                "key_method": h.key_method,
                "outcome_keys": dict(sorted(h.keys.items())),
            }
            for h in hits
        ],
        "days": [
            {
                "et_day": str(d),
                "excluded": d in split.excluded_holdout_days,
                "files": len(v["files"]),
                "tickers": len(v["tickers"]),
            }
            for d, v in sorted(per_day.items())
        ],
    }


def render(rep: dict[str, Any]) -> str:
    lines = [
        f"head {rep['head']}  split sha256 {rep['split_sha256']}  holdout {rep['holdout']}"
        f"  excluded {','.join(rep['excluded_holdout_days'])}",
        f"files naming a holdout-dated KXBTC*/KXETH* ticker: {len(rep['files'])}",
    ]
    for f in rep["files"]:
        keys = ", ".join(f"{k}={n}" for k, n in f["outcome_keys"].items()) or "-"
        lines.append(
            f"  {f['path']}: tickers={f['tickers']} events={f['events']} days={f['days']}"
            f" excluded_day_tickers={f['excluded_day_tickers']} name={'yes' if f['name'] else 'no'}"
            + (f" fixture keys[{f['key_method']}]: {keys}" if f["fixture"] else "")
        )
    lines.append(f"holdout ET days with a ticker: {len(rep['days'])}")
    for d in rep["days"]:
        tag = " (excluded day)" if d["excluded"] else ""
        lines.append(f"  {d['et_day']}{tag}: files={d['files']} tickers={d['tickers']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=REPO)
    ap.add_argument("--split", type=Path, default=None)
    ap.add_argument("--paths", nargs="*", default=None, help="instead of git ls-files")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    split = load_crypto_split(args.split)
    root = args.root.resolve()
    paths = args.paths if args.paths is not None else git_paths(root)
    head = "-"
    if args.paths is None:
        head = subprocess.run(
            ["git", "-C", str(root), "-c", "core.fsmonitor=false", "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip
    rep = report(scan(root, paths, split), split, head=head)
    sys.stdout.write(json.dumps(rep, indent=1) + "\n" if args.json else render(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
