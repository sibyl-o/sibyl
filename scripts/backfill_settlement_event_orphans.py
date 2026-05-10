#!/usr/bin/env python3
"""One-off migration: backfill ``domain`` on historical orphan settlements.

Background
----------
``AnomalyToTicketSubscriber`` filters settlement events by domain; any
event with empty/null domain is silently skipped from the flywheel.
The 2026-05-09 ingest-hardening session added a registry-based domain
fallback at ``LiveTrader._settle_expired`` and the 2026-05-10 fix
(PR #28) added a static ticker-prefix resolver as a third independent
fallback. Both protect AGAINST FUTURE orphans.

This script repairs the 44 historical orphans that landed in
``sibyl_events`` BEFORE either fix was deployed. They're stuck at
``domain=''``/NULL with their attribution information frozen in the
payload's ``contract_id``. Without a backfill, these events stay
invisible to the flywheel forever.

Verified breakdown (gmk, 2026-05-10):

| Prefix         | Count | Domain    |
|----------------|-------|-----------|
| KXPAYROLLS     |  23   | economics |
| KXFEDDECISION  |   9   | economics |
| KXCPI          |   7   | economics |
| KXNHLGAME      |   3   | nhl       |
| KXETH          |   2   | crypto    |
| **TOTAL**      | **44** |          |

Safety properties
-----------------
- **Dry-run by default** — ``--execute`` required to write anything.
- **Idempotent** — re-running finds 0 rows because we filter
  ``WHERE domain IS NULL OR domain = ''``.
- **Per-row transaction** — one bad row can't corrupt the rest.
- **Updates both the ``domain`` column AND ``payload->>'domain'``**
  because downstream readers (anomaly_router) check both depending on
  code path.
- **Unmapped prefixes left untouched** — script reports them and
  exits non-zero so the operator notices.

Usage::

    # Inspect what would be backfilled (no writes):
    uv run python scripts/backfill_settlement_event_orphans.py

    # Actually apply:
    uv run python scripts/backfill_settlement_event_orphans.py --execute

Run on gmk (where the DB lives). Local Mac runs report a connection
error, which is the desired no-op behavior.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from typing import Final

logger = logging.getLogger("backfill_orphans")


# Prefix → domain. Mirrors ``sibyl.learning.ticker_domain_resolver`` from
# PR #28 but kept inline here so the backfill script remains runnable
# even if that PR hasn't merged yet. Sorted longest-first to handle
# overlapping prefixes (e.g. KXFEDDECISION must beat KXFED).
_PREFIX_DOMAIN: Final[dict[str, str]] = {
    # Economics — multiple ticker families.
    "KXFEDDECISION": "economics",
    "KXFEDCOMBO": "economics",
    "KXRATECUTCOUNT": "economics",
    "KXPAYROLLS": "economics",
    "KXUNEMPLOYMENT": "economics",
    "KXLCPIMAXYOY": "economics",
    "KXRETAIL": "economics",
    "KXCPI": "economics",
    "KXGDP": "economics",
    "KXPCE": "economics",
    "KXRATE": "economics",
    # Crypto.
    "KXBTC": "crypto",
    "KXETH": "crypto",
    "KXSOL": "crypto",
    "KXAVAX": "crypto",
    # Sports — game tickers first so KXNHLGAME beats KXNHL.
    "KXNFLGAME": "nfl",
    "KXMLBGAME": "mlb",
    "KXNHLGAME": "nhl",
    "KXNFL": "nfl",
    "KXMLB": "mlb",
    "KXNHL": "nhl",
    # Weather.
    "KXHIGH": "weather",
    "KXLOW": "weather",
    "KXSNOW": "weather",
    "KXRAIN": "weather",
    "KXWIND": "weather",
}

_PREFIXES_LONGEST_FIRST: Final[tuple[tuple[str, str], ...]] = tuple(
    sorted(_PREFIX_DOMAIN.items(), key=lambda kv: -len(kv[0]))
)

# Strip a leading FX- ForecastEx prefix before lookup (IBKR weather contracts).
_FX_PREFIX_RE = re.compile(r"^FX-", re.IGNORECASE)


def resolve_domain(contract_id: str) -> str | None:
    """Return the domain for ``contract_id`` based on known prefixes."""
    if not contract_id:
        return None
    cid_upper = _FX_PREFIX_RE.sub("", contract_id.upper(), count=1)
    for prefix, domain in _PREFIXES_LONGEST_FIRST:
        if cid_upper.startswith(prefix):
            return domain
    return None


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="Actually write the backfill. Without this flag the script is a dry-run.",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Cap on rows to process (safety knob). Default 1000.",
    )
    return p


def _fetch_orphans(cursor, *, limit: int) -> list[tuple[int, str]]:
    """Return [(event_id, contract_id), ...] for current orphans.

    Pulls ``contract_id`` from the JSON payload so the SQL is portable
    even if a future schema migration moves ``contract_id`` to a column.
    """
    cursor.execute(
        """
        SELECT id, payload->>'contract_id' AS contract_id
        FROM sibyl_events
        WHERE channel = 'settlement'
          AND (domain IS NULL OR domain = '')
        ORDER BY id ASC
        LIMIT %s
        """,
        (limit,),
    )
    return list(cursor.fetchall())


def _backfill_row(cursor, *, event_id: int, domain: str) -> None:
    """Update both the column and the payload's domain field in one transaction."""
    cursor.execute(
        """
        UPDATE sibyl_events
        SET domain = %s,
            payload = jsonb_set(payload, '{domain}', to_jsonb(%s::text))
        WHERE id = %s
        """,
        (domain, domain, event_id),
    )


def _open_db():
    """Open a SibylDatabase connection. Imported lazily so --help works without psycopg.

    Uses ``from_env()`` because the bare ``SibylDatabase()`` constructor
    builds a default-valued config with ``password=""`` (db.py:83), so
    the psycopg2 pool attempts to connect without auth and fails with
    "no password supplied" against gmk's Postgres.
    """
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def run(*, execute: bool, limit: int) -> dict:
    """Execute the backfill. Returns a structured summary dict."""
    db = _open_db()
    summary: dict = {
        "execute": execute,
        "n_orphans": 0,
        "n_backfilled": 0,
        "by_domain": {},
        "unmapped": [],
    }

    # SibylDatabase exposes ``get_connection()`` as its connection-pool
    # context manager. Caught at first prod-run: tests mocked the DB
    # surface so the API mismatch slipped through.
    with db.get_connection() as conn:
        with conn.cursor() as cursor:
            orphans = _fetch_orphans(cursor, limit=limit)
            summary["n_orphans"] = len(orphans)

            for event_id, contract_id in orphans:
                domain = resolve_domain(contract_id or "")
                if domain is None:
                    summary["unmapped"].append({"id": event_id, "contract_id": contract_id})
                    logger.warning(
                        "could not resolve domain for orphan id=%s contract=%r",
                        event_id,
                        contract_id,
                    )
                    continue

                summary["by_domain"][domain] = summary["by_domain"].get(domain, 0) + 1
                if execute:
                    _backfill_row(cursor, event_id=event_id, domain=domain)
                    summary["n_backfilled"] += 1
                else:
                    summary["n_backfilled"] += 1  # would-backfill

        if execute:
            conn.commit()
        else:
            conn.rollback()

    return summary


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    summary = run(execute=args.execute, limit=args.limit)

    # Always print a structured JSON summary on the last stdout line so
    # callers (CI / claude-routines / operator) can parse the outcome.
    print(json.dumps(summary, default=str))

    # Exit non-zero if anything was unmappable, so a future schema drift
    # surfaces as a CI failure rather than silent skip.
    if summary["unmapped"]:
        logger.error("%d unmapped orphans — extend _PREFIX_DOMAIN", len(summary["unmapped"]))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
