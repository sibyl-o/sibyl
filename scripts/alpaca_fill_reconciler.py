#!/usr/bin/env python3
"""Reconcile Festina order ledger entries against Alpaca broker state.

Background: the Festina executor writes a JSONL ledger entry at order
placement time (`data/festina_order_ledger.jsonl`) with status="placed".
That record includes `order_id` from Alpaca but no fill info. Until the
broker actually fills the order and we poll for it, internal P&L / the
shadow portfolio / the festina_shadow_positions table all diverge from
broker truth.

This reconciler is designed to run as a systemd timer (every 5-10 min
during market hours, less often off-hours). For each ledger entry with
status="placed":

  1. Fetch the order from Alpaca by `order_id`.
  2. If status is now "filled" / "expired" / "canceled" / "rejected",
     append a follow-up ledger entry with the new status + fill_price_cents.
  3. Surface a rollup count to Slack (if SLACK_WEBHOOK_URL is set)
     whenever any new fills transitioned since the last run.

Idempotent: re-running after all orders are resolved is a no-op. Uses
the existing OrderLedger infrastructure (fcntl-locked appends) so
parallel invocations are safe.

Usage:
    uv run python scripts/alpaca_fill_reconciler.py [--ledger PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("alpaca_fill_reconciler")

_TERMINAL_STATUSES = frozenset({"filled", "expired", "canceled", "rejected", "done_for_day"})

# Alpaca order IDs are UUIDs. Validating prevents path traversal via a
# malformed oid (e.g. "../../v2/account") on /v2/orders/{oid}.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Fields preserved when carrying forward a placed-order entry into its
# follow-up fill/reject record. Explicit whitelist prevents attacker-
# supplied ledger fields from being propagated.
_PRESERVE_FIELDS = frozenset({"ticker", "side", "run_id", "paper", "order_id", "request_id"})


def _load_ledger_by_order(path: Path) -> dict[str, list[dict]]:
    """Group ledger entries by order_id. Returns {order_id: [entry...]}."""
    by_id: dict[str, list[dict]] = {}
    if not path.exists():
        return by_id
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        oid = entry.get("order_id")
        if oid:
            by_id.setdefault(oid, []).append(entry)
    return by_id


def _is_resolved(entries: list[dict]) -> bool:
    """True if any entry for this order_id is in a terminal status."""
    return any(e.get("status") in _TERMINAL_STATUSES for e in entries)


async def _reconcile(ledger_path: Path) -> dict[str, int]:
    """Poll Alpaca for every unresolved order in the ledger; append updates.

    Returns a status-count rollup for Slack logging.
    """
    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.execution.order_ledger import OrderLedger

    import httpx

    auth = AlpacaAuth.from_env()
    by_order = _load_ledger_by_order(ledger_path)
    unresolved = {oid: entries for oid, entries in by_order.items() if not _is_resolved(entries)}
    logger.info(
        "%d ledger orders total, %d unresolved",
        len(by_order),
        len(unresolved),
    )
    if not unresolved:
        return {"checked": 0}

    ledger = OrderLedger(path=str(ledger_path))
    rollup: dict[str, int] = {"filled": 0, "expired": 0, "canceled": 0, "rejected": 0, "pending": 0}

    async with httpx.AsyncClient(base_url=auth.base_url, headers=auth.headers(), timeout=30.0) as c:
        for oid, entries in unresolved.items():
            # Validate order_id shape BEFORE interpolating into a URL.
            # Alpaca oids are UUIDs; anything else is either a data-quality
            # bug or an attempted path-traversal via the ledger.
            if not _UUID_RE.match(oid):
                logger.error(
                    "rejecting non-UUID order_id from ledger: %s (first 32 chars)",
                    oid[:32],
                )
                rollup["rejected"] += 1
                continue
            # Whitelist fields preserved into the update record so that a
            # malformed ledger entry with unexpected keys can't propagate.
            base = {k: entries[0].get(k) for k in _PRESERVE_FIELDS if k in entries[0]}
            try:
                r = await c.get(f"/v2/orders/{oid}")
                if r.status_code == 404:
                    logger.warning("order %s: 404 — treating as rejected", oid[:12])
                    ledger.record(
                        entries[-1].get("request_id", oid),
                        {**base, "status": "rejected", "reason": "alpaca_404"},
                    )
                    rollup["rejected"] += 1
                    continue
                r.raise_for_status()
                order = r.json()
                status = order.get("status", "unknown")
                if status not in _TERMINAL_STATUSES:
                    rollup["pending"] += 1
                    continue
                fill_price = order.get("filled_avg_price")
                fill_cents = int(round(float(fill_price) * 100)) if fill_price else None
                filled_qty = order.get("filled_qty", "0")
                update = {
                    **base,
                    "status": status,
                    "filled_avg_price_cents": fill_cents,
                    "filled_qty": filled_qty,
                    "filled_at": order.get("filled_at"),
                }
                ledger.record(entries[-1].get("request_id", oid), update)
                rollup[status] = rollup.get(status, 0) + 1
                logger.info(
                    "order %s %s %s qty=%s -> %s%s",
                    oid[:12],
                    entries[0].get("side", "?"),
                    entries[0].get("ticker", "?"),
                    filled_qty,
                    status,
                    f" @ {fill_price}" if fill_price else "",
                )
            except Exception as exc:  # noqa: BLE001 — one bad order shouldn't kill the batch
                logger.warning("order %s probe failed: %s", oid[:12], exc)
                rollup["pending"] += 1

    rollup["checked"] = len(unresolved)
    return rollup


def _notify_slack(rollup: dict[str, int]) -> None:
    """Post a rollup to Slack if meaningful transitions happened."""
    webhook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not webhook:
        return
    transitions = sum(rollup.get(k, 0) for k in ("filled", "expired", "canceled", "rejected"))
    if transitions == 0:
        return
    import urllib.request

    msg = (
        f":receipt: Festina ledger reconcile — "
        f"filled={rollup.get('filled', 0)} "
        f"expired={rollup.get('expired', 0)} "
        f"canceled={rollup.get('canceled', 0)} "
        f"rejected={rollup.get('rejected', 0)} "
        f"pending={rollup.get('pending', 0)}"
    )
    try:
        req = urllib.request.Request(
            webhook,
            data=json.dumps({"text": msg}).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:  # noqa: BLE001
        logger.warning("slack post failed: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile Festina ledger vs Alpaca")
    parser.add_argument(
        "--ledger",
        default="data/festina_order_ledger.jsonl",
        help="Path to the Festina JSONL ledger (default: %(default)s)",
    )
    args = parser.parse_args()
    ledger_path = Path(args.ledger)
    rollup = asyncio.run(_reconcile(ledger_path))
    logger.info("reconcile done: %s", rollup)
    _notify_slack(rollup)
    return 0


if __name__ == "__main__":
    sys.exit(main())
