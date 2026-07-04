"""Sleeve NAV history → daily fractional returns.jsonl (r_strategies CONTRACT shape).

History is OURS (unlike the OCaml snapshot the ocaml_paper_returns accumulator
wraps), so no reset detection is needed: one {"date","nav_cents"} line per date,
ascending, same-date re-append overwrites (intraday re-runs update today's
point). Output feeds strategy_tournament._load_returns verbatim.
"""

from __future__ import annotations

import json
from pathlib import Path


def append_nav_point(history_path: Path, date_iso: str, nav_cents: int) -> None:
    """Upsert one (date, nav) into the ascending JSONL history."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[str, int] = {}
    if history_path.exists():
        for line in history_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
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
        for line in history_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            navs.append((str(r["date"]), int(r["nav_cents"])))
    navs.sort()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for (_, prev), (date, cur) in zip(navs, navs[1:]):
        if prev <= 0:
            continue  # never divide by a non-positive NAV
        lines.append(json.dumps({"date": date, "return": round((cur - prev) / prev, 8)}))
    tmp = out_path.with_suffix(".jsonl.tmp")
    tmp.write_text(("\n".join(lines) + "\n") if lines else "")
    tmp.replace(out_path)
    return len(lines)
