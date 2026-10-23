#!/usr/bin/env python3
"""Reality contact for the weather-20 quote source: the v4 replayed book vs the ledger's own
quotes, on the series and dates both cover.

Usage::

    # 1. the probe list (one line per ledger quote) from a ledger-built packet
    scripts/hunt/wx20_reality_check.py probes <ledger_packet>/train.sqlite \\
        --since 2026-10-07 > probes.csv
    # 2. the replay's answer at each probe instant (read-only on gmk; see that script)
    scripts/hunt/wx20_book_extract.py --start 2026-10-07 --end 2026-10-22 \\
        --probes probes.csv --out tops.csv.gz
    # 3. the comparison
    scripts/hunt/wx20_reality_check.py compare <ledger_packet>/train.sqlite tops.csv.gz \\
        --since 2026-10-07

``compare`` prints JSON: for each tolerance (0 and 1 cent), ``X of N`` ledger quotes whose
YES bid AND ask equal the replayed book's top at the ledger's ``quote_observed_at`` within
the tolerance, the other classes (no valid book there, one-sided book, no probe answer), the
signed differences of the mismatches, the same split per series, and the mismatch rate by
the replayed book's age at the probe (how long since it last changed): a mismatch
concentrated on books that changed within a second or two of the ledger's instant is a
timing difference (the ledger's REST read vs the WebSocket's receive time), not a price
error. Read-only: the sandbox opens with ``mode=ro``.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from sibyl.research.weather_v4 import hunt_quotes as hq

AGE_BUCKETS_S = (1, 2, 5, 30, 300, 3600)


def ledger_rows(sandbox: Path, since: str) -> list[dict[str, Any]]:
    con = sqlite3.connect(Path(sandbox).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        return [
            dict(r)
            for r in con.execute(
                "SELECT prediction_id, ticker, series, target_date, quote_observed_at, yes_bid,"
                " yes_ask FROM wx_quotes WHERE target_date >= ? ORDER BY prediction_id",
                (since,),
            )
        ]
    finally:
        con.close()


def _bucket(age_ns: int | None) -> str:
    if age_ns is None:
        return "none"
    for b in AGE_BUCKETS_S:
        if age_ns < b * hq.NS:
            return f"<{b}s"
    return f">={AGE_BUCKETS_S[-1]}s"


def report(rows: Sequence[Mapping[str, Any]], probes: Mapping[str, hq.ProbeResult]) -> dict:
    out: dict[str, Any] = {"n_ledger_quotes": len(rows)}
    for tol in (0, 1):
        out[f"tol_{tol}c"] = hq.compare(rows, probes, tol_c=tol)
    by_series: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_series[str(r["series"])].append(r)
    out["by_series_tol_0c"] = {
        s: hq.compare(rs, probes, tol_c=0)["classes"] for s, rs in sorted(by_series.items())
    }
    by_age: dict[str, dict[str, int]] = defaultdict(lambda: {"match": 0, "mismatch": 0})
    for r in rows:
        p = probes.get(str(r["prediction_id"]))
        if p is None or not p.valid or p.yes_bid_micro is None or p.yes_ask_micro is None:
            continue
        ok = (hq.bid_cents(p.yes_bid_micro), hq.ask_cents(p.yes_ask_micro)) == (
            int(r["yes_bid"]),
            int(r["yes_ask"]),
        )
        by_age[_bucket(p.book_age_ns)]["match" if ok else "mismatch"] += 1
    out["tol_0c_by_book_age"] = dict(sorted(by_age.items()))
    # Where the replay had no current book, by the ledger quote's UTC date: the recorder's
    # coverage (it started 2026-10-07 17:31Z; it was down 10-12 09:21Z to 10-14 06:01Z) and
    # its per-series subscriptions decide this, not the prices.
    no_book: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        day = str(r["quote_observed_at"])[:10]
        p = probes.get(str(r["prediction_id"]))
        no_book[day][1] += 1
        if p is not None and not p.valid:
            no_book[day][0] += 1
    out["no_valid_book_by_utc_date"] = {d: f"{x} of {n}" for d, (x, n) in sorted(no_book.items())}
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("probes")
    p1.add_argument("sandbox", type=Path)
    p1.add_argument("--since", required=True)
    p2 = sub.add_parser("compare")
    p2.add_argument("sandbox", type=Path)
    p2.add_argument("extract", type=Path)
    p2.add_argument("--since", required=True)
    args = ap.parse_args(argv)
    rows = ledger_rows(args.sandbox, args.since)
    if args.cmd == "probes":
        sys.stdout.write(hq.probe_lines(rows))
        return 0
    with gzip.open(args.extract, "rt", encoding="utf-8") as fh:
        probes = hq.parse_probes(fh)
    json.dump(report(rows, probes), sys.stdout, indent=1, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
