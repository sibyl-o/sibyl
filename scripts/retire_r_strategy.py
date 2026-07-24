#!/usr/bin/env python3
# scripts/retire_r_strategy.py
"""Retire an R sleeve (wave-2 cull+autopsy, spec §6).

Moves the script to r_strategies/retired/ (out of the weekly glob),
deactivates its tournament challenger (freeing a roster slot), and enqueues a
theme-autopsy AUDIT ticket. NEVER touches the strategy_trials ledger — the
ever-tried count is append-only; culling frees compute, not the DSR penalty.

Evidence bar (pre-registered): 8 consecutive SCORED rounds with PSR < 0.30.
This CLI does not verify the bar itself — that's an operator judgment call
(it also serves the one-time wave-2 dud amnesty) — but it DOES enforce the
`kind` guard: `roster.toml`'s frozen nulls/metas are non-cullable by design,
so a `kind != "strategy"` row refuses before touching the filesystem, the
tournament, or the ticket queue.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

DEDUP_WINDOW_S = 90 * 86400


def retire(
    name: str,
    *,
    reason: str,
    r_dir: str = "r_strategies",
    state_path: str | None = None,
    queue: object | None = "auto",
    dedup: object | None = "auto",
) -> None:
    rd = Path(r_dir)

    from sibyl.research.rstrat_roster import load_roster, roster_row

    row = roster_row(load_roster(rd / "roster.toml"), name)
    if row.kind != "strategy":
        print(
            f"refusing to retire {name}: kind={row.kind} (nulls/metas are non-cullable by design)"
        )
        return
    theme = row.theme

    src = rd / f"{name}.R"
    retired = rd / "retired"
    if src.exists():
        retired.mkdir(exist_ok=True)
        src.rename(retired / src.name)
        print(f"moved {src} -> {retired / src.name}")
    else:
        print(f"WARNING: {src} not found (already retired?)")

    from sibyl.research.strategy_tournament import StrategyTournament

    t = StrategyTournament(domain="rstrat", state_path=state_path)
    try:
        t.deactivate_challenger(name)
        print(f"deactivated challenger {name}")
    except KeyError:
        print(f"WARNING: challenger {name} not in tournament state")

    if queue == "auto":
        try:
            from sibyl.research.queue import ResearchQueue

            queue = ResearchQueue()
        except Exception:  # noqa: BLE001 — no PG: ticket skipped, actions above stand
            logger.warning("retire: ResearchQueue unavailable — autopsy ticket skipped")
            queue = None
    if dedup == "auto":
        try:
            from sibyl.learning.anomaly_dedup_store import PgDedupStore

            dedup = PgDedupStore()
        except Exception:  # noqa: BLE001
            dedup = None
    if queue is None:
        return
    key = f"rstrat_cull:{name}"
    if dedup is not None and dedup.is_recently_seen(key, DEDUP_WINDOW_S):
        print(f"autopsy ticket already open for {name} — skipped")
        return
    ticket_id = queue.enqueue(
        "AUDIT",
        {
            "origin": "rstrat_cull",
            "domain": "rstrat",
            "strategy": name,
            "theme": theme,
            "reason": reason,
            "verdict_required": ["abandon", "mutate", "successor"],
        },
        priority=4,
    )
    if dedup is not None:
        try:
            dedup.record(
                key=key,
                ticket_id=ticket_id,
                kind="AUDIT",
                origin="rstrat_cull",
                payload={"strategy": name},
            )
        except Exception:  # noqa: BLE001
            pass
    print(f"autopsy ticket {ticket_id} enqueued (theme={theme})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("name")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--r-dir", default="r_strategies")
    ap.add_argument("--state-path", default=None)
    ap.add_argument("--no-ticket", action="store_true")
    a = ap.parse_args()
    retire(
        a.name,
        reason=a.reason,
        r_dir=a.r_dir,
        state_path=a.state_path,
        queue=None if a.no_ticket else "auto",
        dedup=None if a.no_ticket else "auto",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
