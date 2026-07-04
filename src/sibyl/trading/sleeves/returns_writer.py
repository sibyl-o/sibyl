"""Sleeve NAV history → daily fractional returns.jsonl (r_strategies CONTRACT shape).

History is OURS (unlike the OCaml snapshot the ocaml_paper_returns accumulator
wraps), so no reset detection is needed: one {"date","nav_cents"} line per date,
ascending, same-date re-append overwrites (intraday re-runs update today's
point). Output feeds strategy_tournament._load_returns verbatim.

A return is only emitted between two NAV points that are exactly ONE business
day apart (weekends skipped). A withheld day (an unmarkable sleeve, see
options_sleeve.mark_sleeve) would otherwise make the next return silently span
multiple days while being scored as a single daily observation — the
gap-spanning return is instead withheld too: a missing point, never a
mislabeled one.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)


def _business_days_between(d1: str, d2: str) -> int:
    """Business days from d1 to d2 exclusive of d1, inclusive of d2 (weekends skipped)."""
    a, b = date.fromisoformat(d1), date.fromisoformat(d2)
    days = 0
    while a < b:
        a += timedelta(days=1)
        if a.weekday() < 5:
            days += 1
    return days


def append_nav_point(history_path: Path, date_iso: str, nav_cents: int) -> None:
    """Upsert one (date, nav) into the ascending JSONL history."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[str, int] = {}
    if history_path.exists():
        for i, line in enumerate(history_path.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                logger.warning(
                    "options sleeve: corrupt history line %d in %s — skipped", i, history_path
                )
                continue
            rows[str(r["date"])] = int(r["nav_cents"])
    rows[date_iso] = int(nav_cents)
    lines = [json.dumps({"date": d, "nav_cents": rows[d]}) for d in sorted(rows)]
    tmp = history_path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(history_path)


def write_returns_jsonl(history_path: Path, out_path: Path) -> int:
    """Derive daily fractional returns from consecutive NAV points; return count."""
    navs: list[tuple[str, int]] = []
    if history_path.exists():
        for i, line in enumerate(history_path.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                logger.warning(
                    "options sleeve: corrupt history line %d in %s — skipped", i, history_path
                )
                continue
            navs.append((str(r["date"]), int(r["nav_cents"])))
    navs.sort()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for (prev_date, prev), (cur_date, cur) in zip(navs, navs[1:]):
        if prev <= 0:
            continue  # never divide by a non-positive NAV
        if _business_days_between(prev_date, cur_date) != 1:
            continue  # gap (a withheld day) — the spanning return is withheld too
        lines.append(json.dumps({"date": cur_date, "return": round((cur - prev) / prev, 8)}))
    tmp = out_path.with_suffix(".jsonl.tmp")
    tmp.write_text(("\n".join(lines) + "\n") if lines else "")
    tmp.replace(out_path)
    return len(lines)
