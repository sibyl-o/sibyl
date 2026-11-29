#!/usr/bin/env python3
"""Wait until the Sibyl Postgres accepts a connection: a unit's boot-race guard.

Used as ``ExecStartPre=`` by user-scope units that need PG in their first
seconds. At boot those ran before the ``sibyl-db-1`` docker container was up
and failed with ``127.0.0.1:5432 ... Connection refused`` (2026-11-28 boot:
host up 09:40:31, the units failed at 09:40:44, the container started at
09:40:53). ``After=network-online.target`` does nothing at user scope, and a
user unit cannot order itself after the system-scope docker.service, so the
unit waits for the database itself.

Connects the way the application does: ``SibylDatabase.from_env()`` (the
``DB_*`` env vars, then the repo ``.env``), the same DSN and password. Retries
until ``--timeout`` seconds have passed (default 180), then gives up.

Exit 0 once a connection succeeds; exit 1 on timeout, which fails the unit's
start with this script's last error in the journal instead of the job's.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from typing import Any

DEFAULT_TIMEOUT_S = 180.0
DEFAULT_INTERVAL_S = 3.0


def _connect_once() -> None:
    import psycopg2

    from sibyl.db import SibylDatabase

    db = SibylDatabase.from_env()
    conn = psycopg2.connect(db.dsn, password=db.config.password or "")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    finally:
        conn.close()


def wait_for_pg(
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    interval_s: float = DEFAULT_INTERVAL_S,
    connect: Callable[[], Any] = _connect_once,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda m: print(m, file=sys.stderr, flush=True),
) -> bool:
    """True once ``connect()`` succeeds, False when ``timeout_s`` runs out.

    Always makes at least one attempt. Logs the first failure and then one line
    per 30 s, so a 180 s wait is a handful of journal lines, not sixty.
    """
    start = clock()
    deadline = start + timeout_s
    attempts = 0
    last_logged = float("-inf")
    while True:
        attempts += 1
        try:
            connect()
        except Exception as exc:  # noqa: BLE001 — any failure is "not ready yet"
            now = clock()
            if now - last_logged >= 30.0:
                log(
                    f"wait_for_pg: attempt {attempts} failed after {now - start:.0f}s: "
                    f"{type(exc).__name__}: {str(exc).strip()[:200]}"
                )
                last_logged = now
            remaining = deadline - now
            if remaining <= 0:
                log(f"wait_for_pg: Postgres not reachable after {timeout_s:.0f}s; giving up")
                return False
            sleep(min(interval_s, remaining))
            continue
        if attempts > 1:
            log(f"wait_for_pg: Postgres up after {clock() - start:.0f}s ({attempts} attempts)")
        return True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="seconds")
    args = p.parse_args(argv)
    return 0 if wait_for_pg(timeout_s=args.timeout, interval_s=args.interval) else 1


if __name__ == "__main__":
    sys.exit(main())
