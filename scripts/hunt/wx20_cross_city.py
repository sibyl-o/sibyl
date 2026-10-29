#!/usr/bin/env python3
"""Cross-city dependence of weather outcome residuals in a hunt packet's TRAIN sandbox.

Usage::

    scripts/hunt/wx20_cross_city.py <packet_dir>/train.sqlite [--ttc 24] [--window 6]

REPORT ONLY (the reviewer decides the cluster key). Read-only on the sandbox (``mode=ro``).

METHOD.

1. Per event (``event_ticker``, one city-day), the ladder is every ticker ``wx_verdicts``
   lists for it. A ladder snapshot is a 10-minute bucket of ``quote_observed_at`` in which
   EVERY ticker of the event has a quote (the latest in the bucket is used); an event with
   any ticker whose rules text is unreadable is left out (its ladder is not known to be
   complete). The snapshot used is the one whose mean ``ttc_h`` is nearest ``--ttc``
   (default 24 h), and within ``--window`` hours of it; an event without one is left out (counted).
2. Implied mean high = sum(mid_i * centre_i) / sum(mid_i), mid = (yes_bid + yes_ask) / 2,
   with the geometry and strikes read from the venue's RULES TEXT (``wx_verdicts.rules_primary``,
   never the ticker letter): "between a-b" -> (a + b) / 2, "less than x" -> x - 1.5,
   "greater than x" -> x + 1.5 (the tails' centres are an approximation, stated).
3. Residual = the venue's ``venue_expiration_value`` (the settled high) - implied mean, in F.
   Only settled events (a numeric expiration value) count; a settled event whose value is a
   label (``venue_value_label``, e.g. "70° to 71°") is counted ``events_venue_value_not_scalar``.
4. Pairwise same-date Pearson r over the dates both cities have a residual (pairs with fewer
   than ``--min-n`` common dates are listed but not averaged), the mean r over the pairs, and
   per date an effective cluster count ``k / (1 + (k - 1) * rbar)`` (k = cities with a
   residual that date; the design-effect formula for equicorrelated units).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from itertools import combinations
from pathlib import Path
from typing import Any

_BETWEEN = re.compile(r"between (-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)")
_LESS = re.compile(r"less than (-?\d+(?:\.\d+)?)")
_GREATER = re.compile(r"greater than (-?\d+(?:\.\d+)?)")
TAIL_OFFSET_F = 1.5


def centre(rules: str) -> float | None:
    """The bracket's centre in F from the venue's rules text, or None if unreadable."""
    if m := _BETWEEN.search(rules):
        return (float(m.group(1)) + float(m.group(2))) / 2
    if m := _LESS.search(rules):
        return float(m.group(1)) - TAIL_OFFSET_F
    if m := _GREATER.search(rules):
        return float(m.group(1)) + TAIL_OFFSET_F
    return None


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / math.sqrt(sxx * syy)


def residuals(
    quotes: Sequence[Mapping[str, Any]],
    verdicts: Sequence[Mapping[str, Any]],
    *,
    ttc: float = 24.0,
    window: float = 6.0,
) -> tuple[dict[tuple[str, str], float], dict[str, int]]:
    """``{(series, target_date): residual_F}`` and a census (see the module docstring)."""
    census: dict[str, int] = defaultdict(int)
    ladder: dict[str, dict[str, float]] = defaultdict(dict)
    realized: dict[str, float] = {}
    meta: dict[str, tuple[str, str]] = {}
    broken: set[str] = set()  # an event with an unreadable ticker has no complete ladder
    not_scalar: set[str] = set()  # settled, but the venue's value is not a number
    for v in verdicts:
        ev = str(v["event_ticker"])
        c = centre(str(v.get("rules_primary") or ""))
        if c is None:
            census["ticker_rules_unreadable"] += 1
            broken.add(ev)
            continue
        ladder[ev][str(v["ticker"])] = c
        meta[ev] = (str(v["series"]), str(v["target_date"]))
        value, label = v.get("venue_expiration_value"), v.get("venue_value_label")
        try:
            realized[ev] = float(str(value if value is not None else ""))
        except ValueError:
            # a settled event whose value is a label ("70° to 71°"), not unsettled: from
            # venue_value_label, or, in a sandbox built before it, the old TEXT column
            if label or (isinstance(value, str) and value.strip()):
                not_scalar.add(ev)
    buckets: dict[tuple[str, str], dict[str, Mapping[str, Any]]] = defaultdict(dict)
    for q in sorted(quotes, key=lambda r: str(r["quote_observed_at"])):
        ev = str(q["event_ticker"])
        if ev in ladder and str(q["ticker"]) in ladder[ev]:
            buckets[(ev, str(q["quote_observed_at"])[:15])][str(q["ticker"])] = q
    best: dict[str, tuple[float, dict[str, Mapping[str, Any]]]] = {}
    for (ev, _), qs in buckets.items():
        if set(qs) != set(ladder[ev]):
            continue
        dist = abs(sum(float(q["ttc_h"]) for q in qs.values()) / len(qs) - ttc)
        if dist <= window and (ev not in best or dist < best[ev][0]):
            best[ev] = (dist, qs)
    out: dict[tuple[str, str], float] = {}
    for ev in sorted(ladder):
        census["events"] += 1
        if ev in broken:
            census["events_ladder_rules_unreadable"] += 1
            continue
        if ev not in realized:
            census["events_venue_value_not_scalar" if ev in not_scalar else "events_unsettled"] += 1
            continue
        if ev not in best:
            census["events_no_full_ladder_near_ttc"] += 1
            continue
        qs = best[ev][1]
        mids = {t: (int(q["yes_bid"]) + int(q["yes_ask"])) / 2 for t, q in qs.items()}
        total = sum(mids.values())
        if total <= 0:
            census["events_zero_mass"] += 1
            continue
        implied = sum(mids[t] * ladder[ev][t] for t in mids) / total
        out[meta[ev]] = realized[ev] - implied
        census["events_used"] += 1
    return out, dict(census)


def dependence(res: Mapping[tuple[str, str], float], min_n: int = 8) -> dict[str, Any]:
    by_city: dict[str, dict[str, float]] = defaultdict(dict)
    for (series, day), resid in res.items():
        by_city[series][day] = resid
    pairs: list[dict[str, Any]] = []
    used: list[float] = []
    for a, b in combinations(sorted(by_city), 2):
        days = sorted(set(by_city[a]) & set(by_city[b]))
        r = pearson([by_city[a][d] for d in days], [by_city[b][d] for d in days])
        pairs.append(
            {"a": a, "b": b, "n_dates": len(days), "r": None if r is None else round(r, 3)}
        )
        if r is not None and len(days) >= min_n:
            used.append(round(r, 3))
    rbar = sum(used) / len(used) if used else None
    per_date: dict[str, int] = defaultdict(int)
    for _, day in res:
        per_date[day] += 1
    eff: list[dict[str, Any]] = []
    effs: list[float] = []
    for day, k in sorted(per_date.items()):
        e = None
        if rbar is not None and 1 + (k - 1) * rbar > 0:
            e = round(k / (1 + (k - 1) * rbar), 2)
            effs.append(e)
        eff.append({"date": day, "k": k, "effective": e})
    return {
        "cities": sorted(by_city),
        "pairs": pairs,
        "pairs_averaged": f"{len(used)} of {len(pairs)} (n_dates >= {min_n})",
        "rbar": None if rbar is None else round(rbar, 3),
        "per_date": eff,
        "mean_k": round(sum(per_date.values()) / len(per_date), 2) if per_date else None,
        "mean_effective": round(sum(effs) / len(effs), 2) if effs else None,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("sandbox", type=Path)
    ap.add_argument("--ttc", type=float, default=24.0)
    ap.add_argument("--window", type=float, default=6.0)
    ap.add_argument("--min-n", type=int, default=8)
    args = ap.parse_args(argv)
    con = sqlite3.connect(Path(args.sandbox).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        quotes = [dict(r) for r in con.execute("SELECT * FROM wx_quotes")]
        verdicts = [dict(r) for r in con.execute("SELECT * FROM wx_verdicts")]
    finally:
        con.close()
    res, census = residuals(quotes, verdicts, ttc=args.ttc, window=args.window)
    report = {
        "ttc": args.ttc,
        "window": args.window,
        "census": census,
        **dependence(res, args.min_n),
    }
    json.dump(report, sys.stdout, indent=1, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
