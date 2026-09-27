#!/usr/bin/env python3
"""Seed the shadow paper-ledger from the live tracker checkpoints (ADR-013).

The shadow producers (``SIBYL_PAPER_LEDGER_SHADOW=1``) only append events on
*new* fills / settlements, so a book that is dormant, quality-gated, or simply
hadn't traded since shadow was enabled has an EMPTY log — and the cutover gate
(``paper_ledger_soak.py --require-all``) treats an empty log as a FAILURE. This
one-shot backfills each empty book so its fold reproduces the live tracker:

* PnLTracker books (crypto, economics, futures, …) — the open FIFO lots as
  ``fill`` events plus one ``adjustment`` baselining accumulated realized
  (``seed_events_from_tracker``).
* residual books (equities Alpaca, copy) — one ``adjustment`` baselining the
  persisted realized total (``seed_realized_baseline``).

**Only books with an EMPTY log are seeded.** A book that already has events is
either already matching (its live producer is current) or would be
double-counted by re-seeding its open positions — so it is skipped. Seeding is
idempotent regardless (seed-scoped idempotency keys), and discovery is shared
with ``paper_ledger_soak`` so the seed covers EXACTLY the books the cutover gate
checks.

Usage::

    uv run python scripts/paper_ledger_seed.py --dry-run --json   # preview, no writes
    uv run python scripts/paper_ledger_seed.py                     # seed all empty books
    uv run python scripts/paper_ledger_seed.py --domain crypto     # one book
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Share book discovery with the soak so the seed covers EXACTLY the books the
# --require-all cutover gate checks (both scripts live in scripts/, so this is
# a sibling import resolved via sys.path[0]).
from paper_ledger_soak import (
    _DEFAULT_EXCLUDED,
    _copy_state_path,
    _data_dir,
    _domain_from_state_filename,
    _equities_value_ledgers,
    _live_books,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def build_seed_events(
    state_path: Path,
    domain: str,
    occurred_at: datetime,
    *,
    account: str = "paper",
    log: Sequence[Any],
) -> tuple[list[Any], dict[str, Any]]:
    """Build the events that reproduce a book's checkpoint — PURE (reads the
    state file only; no DB, no writes). Shared by the empty-log seed
    (:func:`seed_one_book`) and the drifted-log reseed
    (``paper_ledger_reseed.py``) so both emit IDENTICAL events.

    ``log`` is the book's current live log, which the seed would replace (#2358
    round 4): ``seed_events_from_tracker`` carries its booked bankroll re-seed rows
    forward and refuses to seed over an operator action in flight.

    Returns ``(events, meta)``. ``meta['action']`` is ``build`` (success),
    ``error`` (unreadable/corrupt), ``skip`` (unrecognised shape) or ``refused``
    (an operator action is in flight: the log holds checkpoint-keyed rows the
    checkpoint has not booked; ``meta['reason']`` names them). On a
    tracker checkpoint ``meta['tracker']`` is the loaded :class:`PnLTracker`
    (for the caller's fold-verify); on a realized residual ``meta['realized_cents']``
    is set; ``meta['genesis']`` is True for a zero-state book.
    """
    from sibyl.learning.paper_ledger import (
        InFlightAction,
        seed_events_from_tracker,
        seed_genesis_marker,
        seed_realized_baseline,
    )
    from sibyl.monitoring.pnl_tracker import PnLTracker

    meta: dict[str, Any] = {"action": "build"}
    try:
        raw = json.loads(state_path.read_text())
    except Exception as exc:  # noqa: BLE001 — a corrupt file shouldn't abort the sweep
        return [], {"action": "error", "reason": f"read: {exc}"}

    # Residual snapshot (equities Alpaca, copy) persists only a realized total —
    # NO cash_cents/fills — so seed just the realized baseline. Detection mirrors
    # paper_ledger_soak._soak_one_book.
    is_tracker_ckpt = (
        isinstance(raw, dict) and "cash_cents" in raw and "day_start_equity_cents" in raw
    )
    if not is_tracker_ckpt and isinstance(raw, dict) and "realized_pnl_cents" in raw:
        realized = int(raw.get("realized_pnl_cents") or 0)
        events: list[Any] = seed_realized_baseline(domain, realized, occurred_at, account=account)
        meta["kind"] = "residual"
        meta["realized_cents"] = realized
    elif is_tracker_ckpt:
        try:
            tracker = PnLTracker.from_checkpoint(state_path)
        except Exception as exc:  # noqa: BLE001 — a corrupt book shouldn't abort the sweep
            return [], {"action": "error", "reason": f"load: {exc}"}
        try:
            events = seed_events_from_tracker(
                domain, tracker, occurred_at, account=account, log=log
            )
        except InFlightAction as exc:
            return [], {"action": "refused", "reason": str(exc)}
        meta["kind"] = "tracker"
        meta["tracker"] = tracker
    else:
        return [], {
            "action": "skip",
            "reason": "neither a tracker checkpoint nor a realized residual",
        }

    # A real book at zero-state (no open positions, no realized) seeds nothing —
    # its log would stay empty and fail the --require-all gate. Emit one genesis
    # marker so the log is non-empty and folds to the zero-state exactly.
    if not events:
        events = seed_genesis_marker(domain, occurred_at, account=account)
        meta["genesis"] = True
    return events, meta


def seed_one_book(
    state_path: Path,
    domain: str,
    *,
    occurred_at: datetime,
    account: str = "paper",
    dry_run: bool = False,
    db: object | None = None,
) -> dict[str, Any]:
    """Seed a single book's empty log to reproduce its live checkpoint.

    Returns a result dict (never raises). ``action`` is one of ``seeded`` /
    ``skipped`` / ``error``. A non-empty log is skipped (already current or
    would double-count); a 0-realized empty book seeds 0 events (clean no-op).
    """
    from sibyl.learning.paper_ledger import append_event, load_events

    result: dict[str, Any] = {
        "book": state_path.name,
        "domain": domain,
        "account": account,
        "action": "skipped",
        "n_events": 0,
    }

    # Guard: only seed an EMPTY log. A book with events is either already
    # matching (live producer current) or re-seeding its open positions would
    # double-count them.
    existing = load_events(domain, account=account, db=db)
    if existing:
        result["reason"] = f"log already has {len(existing)} events"
        return result

    events, meta = build_seed_events(state_path, domain, occurred_at, account=account, log=existing)
    if meta["action"] != "build":
        result["action"] = "error" if meta["action"] == "error" else "skipped"
        result["reason"] = meta.get("reason", "")
        return result
    if meta.get("genesis"):
        result["genesis"] = True

    result["action"] = "seeded" if not dry_run else "dry-run"
    result["n_events"] = len(events)
    if not dry_run:
        inserted = 0
        for ev in events:
            if append_event(ev, db=db):
                inserted += 1
        result["n_inserted"] = inserted
    return result


def run_seed(
    data_dir: Path | None = None,
    *,
    only_domain: str | None = None,
    dry_run: bool = False,
    db: object | None = None,
    include_copy_book: bool = True,
    include_live_books: bool = True,
    include_equities_value: bool = True,
) -> list[dict[str, Any]]:
    """Seed every empty book discovered the same way the soak discovers them."""
    data_dir = data_dir or _data_dir()
    occurred_at = datetime.now(UTC)
    results: list[dict[str, Any]] = []

    def _maybe(state_path: Path, domain: str, account: str = "paper") -> None:
        if only_domain and domain != only_domain:
            return
        # Bulk sweep skips books excluded from the cutover gate (no money to
        # reconcile); an explicit --domain on one of them overrides (operator opt-in).
        if not only_domain and domain in _DEFAULT_EXCLUDED:
            results.append(
                {
                    "book": state_path.name,
                    "domain": domain,
                    "account": account,
                    "action": "skipped",
                    "reason": f"excluded ({_DEFAULT_EXCLUDED[domain]})",
                    "n_events": 0,
                }
            )
            return
        results.append(
            seed_one_book(
                state_path,
                domain,
                occurred_at=occurred_at,
                account=account,
                dry_run=dry_run,
                db=db,
            )
        )

    for state_path in sorted(data_dir.glob("paper_*_state.json")):
        # Copy book handled once below via its explicit path + domain="copy".
        if state_path.name == "paper_copy_trader_state.json":
            continue
        _maybe(state_path, _domain_from_state_filename(state_path.name))

    if include_equities_value:
        for ev_path, ev_domain in _equities_value_ledgers(data_dir):
            _maybe(ev_path, ev_domain)

    if include_copy_book:
        copy_path = _copy_state_path()
        if copy_path.is_file():
            _maybe(copy_path, "copy")

    if include_live_books:
        for live_path, live_domain in _live_books(data_dir):
            if live_path.is_file():
                _maybe(live_path, live_domain, account="live")

    return results


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument(
        "--dry-run", action="store_true", help="Count what would be seeded; write nothing."
    )
    p.add_argument(
        "--domain", default=None, help="Seed only this domain (e.g. crypto, equities_250d)."
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    args = p.parse_args(argv)

    results = run_seed(only_domain=args.domain, dry_run=args.dry_run)
    n_seeded = sum(1 for r in results if r["action"] in ("seeded", "dry-run") and r["n_events"])
    n_events = sum(r["n_events"] for r in results)
    n_errors = sum(1 for r in results if r["action"] == "error")

    if args.as_json:
        print(
            json.dumps(
                {
                    "results": results,
                    "n_seeded": n_seeded,
                    "n_events": n_events,
                    "n_errors": n_errors,
                    "dry_run": args.dry_run,
                },
                indent=2,
                default=str,
            )
        )
    else:
        for r in results:
            if r["action"] == "error":
                logger.warning("%s [%s]: ERROR (%s)", r["book"], r["domain"], r.get("reason"))
            elif r["action"] in ("seeded", "dry-run") and r["n_events"]:
                logger.info(
                    "%s [%s]: %s %d events (inserted=%s)",
                    r["book"],
                    r["domain"],
                    r["action"],
                    r["n_events"],
                    r.get("n_inserted", "—"),
                )
            else:
                logger.info(
                    "%s [%s]: skipped (%s)",
                    r["book"],
                    r["domain"],
                    r.get("reason", "0 events to seed"),
                )
        logger.info(
            "seed summary: %d book(s) seeded, %d event(s), %d error(s)%s",
            n_seeded,
            n_events,
            n_errors,
            " [dry-run]" if args.dry_run else "",
        )

    return 1 if n_errors else 0


if __name__ == "__main__":
    sys.exit(main())
