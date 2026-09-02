#!/usr/bin/env python
"""Weekly M2/M4 accrual health check (VS-13) — observe-only, detection exits.

Runs `sibyl.monitoring.accrual_health.run_checks` against the live repo data,
prints one block per clock to journald/stdout, and writes the JSON snapshot
`data/research/accrual_health_latest.json` (tool-owned, atomic).

Exit contract (unit sets `SuccessExitStatus=0 42` — the house DETECTION status;
bare 2 is banned tree-wide because argparse usage errors also exit 2, so a
crashed parser would masquerade as a detection):
  0 — every clock is advancing;
  42 — a stall or a broken gauge was DETECTED (a successful measurement);
  1 — this checker itself failed to run.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

logger = logging.getLogger("accrual_health")


def _settled_count(domain: str, window_days: int) -> int | None:
    """Settled, non-backtest ledger rows for a domain in the trailing window.

    None (never 0) when PG cannot answer — a broken gauge must not read as a
    starved clock, nor as a fed one.
    """
    try:
        from sibyl.db import SibylDatabase

        # `from_env()`, NEVER the bare `SibylDatabase()`: the bare constructor
        # builds its config from dataclass DEFAULTS — including `password=""` —
        # so the pool connects without auth and psycopg2 raises "no password
        # supplied" against gmk's Postgres. The broad except below then maps
        # that to None, i.e. a permanently UNMEASURABLE M4 gauge that reports
        # "PG unreachable?" while PG is perfectly reachable. Shipped that way in
        # #2084 and caught on the first live reading (2026-09-02, gmk).
        db = SibylDatabase.from_env()
        # Provenance on every read (panel F18): from_env() trusts the ambient
        # environment, and a wrong-but-reachable DB_NAME returns a PLAUSIBLE
        # count rather than failing — the exported-DB_NAME lesson. The resolved
        # identity travels with the run log so a wrong target is auditable.
        ident = db.fetch_one_dict("SELECT current_database() AS db, inet_server_addr() AS host")
        logger.info(
            "settled-count source: db=%s host=%s", ident.get("db"), ident.get("host")
        )
        row = db.fetch_one_dict(
            "SELECT COUNT(*) AS n FROM alpha_event_ledger "
            "WHERE domain = %s AND settled_at >= NOW() - make_interval(days => %s) "
            "AND COALESCE(is_backtest, FALSE) = FALSE",
            (domain, window_days),
        )
        return int(row["n"]) if row else None
    except Exception:  # noqa: BLE001 — unmeasurable, reported as such upstream
        logger.warning("settled-count query failed", exc_info=True)
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".", help="repo root (default: cwd)")
    parser.add_argument("--as-of", default=None, help="ISO date (default: today UTC)")
    parser.add_argument("--no-db", action="store_true", help="skip the PG starvation count")
    parser.add_argument(
        "--json-out",
        default="data/research/accrual_health_latest.json",
        help="snapshot path, repo-relative (tool-owned)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from sibyl.monitoring.accrual_health import evaluate_exit_code, run_checks

    repo = Path(args.repo_root).resolve()
    as_of = date.fromisoformat(args.as_of) if args.as_of else datetime.now(UTC).date()
    readings = run_checks(
        repo,
        as_of=as_of,
        now_ts=time.time(),
        settled_count_fn=None if args.no_db else _settled_count,
    )
    for r in readings:
        print(f"[{r.status.upper():12s}] {r.name}")
        for line in r.inferred:
            print(f"    {line}")
        print(f"    measured: {json.dumps(r.measured, default=str)}")

    out = repo / args.json_out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(
        json.dumps(
            {
                "checked_at": datetime.now(UTC).isoformat(),
                "as_of": as_of.isoformat(),
                "readings": [r.to_dict() for r in readings],
            },
            indent=2,
            default=str,
        )
    )
    tmp.replace(out)
    history = repo / "data/research/accrual_health_history.jsonl"
    with open(history, "a") as fh:
        fh.write(
            json.dumps(
                {
                    "as_of": as_of.isoformat(),
                    "checked_at": datetime.now(UTC).isoformat(),
                    "statuses": {r.name: r.status for r in readings},
                    "wave3b_k": (
                        readings[0].measured.get("windows", {}).get("k") if readings else None
                    ),
                },
                default=str,
            )
            + "\n"
        )
    return evaluate_exit_code(readings)


if __name__ == "__main__":
    sys.exit(main())
