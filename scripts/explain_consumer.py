"""Entry point for the EXPLAIN ticket consumer.

Wires :func:`sibyl.research.explain_consumer.consume_pending_explains`
to a CLI + a systemd unit. Opt-in via env var ``SIBYL_EXPLAIN_AGENT=1``
(set in the unit's Environment=) so a misconfigured drop doesn't trigger
new behavior.

Usage:
    explain_consumer.py                        # claim up to 5 tickets
    explain_consumer.py --max-tickets 1        # one shot
    explain_consumer.py --dry-run              # print verdicts; don't write
"""

from __future__ import annotations

import argparse
import logging
import os
import sys


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--max-tickets", type=int, default=5)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--force",
        action="store_true",
        help="ignore SIBYL_EXPLAIN_AGENT=1 gate (for manual testing)",
    )
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    logging.basicConfig(
        level=os.environ.get("SIBYL_LOG_LEVEL", "INFO"), format="[%(levelname)s] %(message)s"
    )
    if not args.force and os.environ.get("SIBYL_EXPLAIN_AGENT", "0") != "1":
        print("explain-consumer disabled (set SIBYL_EXPLAIN_AGENT=1 to enable)", file=sys.stderr)
        return 0

    from sibyl.research.explain_consumer import consume_pending_explains

    results = consume_pending_explains(
        max_tickets=args.max_tickets,
        dry_run=args.dry_run,
    )
    if not results:
        print("no pending EXPLAIN tickets")
        return 0

    for r in results:
        if r["status"] == "explained":
            print(r["summary"])
        else:
            print(f"ticket {r['ticket_id']}: {r['status']}")

    explained = sum(1 for r in results if r["status"] == "explained")
    return 0 if explained > 0 else 42


if __name__ == "__main__":
    sys.exit(main())
