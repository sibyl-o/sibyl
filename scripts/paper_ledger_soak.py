#!/usr/bin/env python3
"""Shadow paper-ledger soak monitor (ADR-009 phase 2).

For each paper book, reconstructs a :class:`PnLTracker` by folding the
append-only ``paper_ledger_events`` log and asserts it reproduces the LIVE
tracker checkpoint (``data/paper_<domain>_state.json``). A non-zero residual
is the signature of a money store mutated without its counterpart — an
un-instrumented mutation site that MUST be found before any cutover (ADR-009
phase 5). On drift it fires a ``WebhookNotifier`` alert and exits non-zero, so
it can run as a systemd timer / CI guard.

This NEVER switches authority — the live tracker remains canonical; the soak
only compares. It is a no-op unless the shadow producer has been writing the
log (``SIBYL_PAPER_LEDGER_SHADOW=1`` on the trader): with no events for a
domain, ``fold_matches_tracker`` returns ``(True, {skipped})``.

Usage::

    uv run python scripts/paper_ledger_soak.py            # check all books
    uv run python scripts/paper_ledger_soak.py --tolerance 1
    uv run python scripts/paper_ledger_soak.py --json --no-webhook
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _data_dir() -> Path:
    """Resolve the data dir, respecting ``SIBYL_DATA_DIR`` (matches daily_reconcile)."""
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


def _domain_from_state_filename(name: str) -> str:
    """``paper_crypto_state.json`` → ``crypto``; ``paper_equities_250d_state.json``
    → ``equities_250d``. Mirrors the dashboard's stem parsing."""
    return name.removeprefix("paper_").removesuffix("_state.json")


def run_soak(
    data_dir: Path | None = None,
    *,
    tolerance_cents: int = 5,
    db: object | None = None,
) -> list[dict[str, Any]]:
    """Fold the shadow log per book and compare to the live tracker.

    Pure + side-effect-free (no webhook, no exit) so it is unit-testable.
    Returns one result dict per discovered book; ``ok=False`` flags drift,
    ``skipped`` set when the log is empty / PG is unavailable.
    """
    from sibyl.learning.paper_ledger import fold_matches_tracker, fold_realized_matches
    from sibyl.monitoring.pnl_tracker import PnLTracker

    data_dir = data_dir or _data_dir()
    results: list[dict[str, Any]] = []
    for state_path in sorted(data_dir.glob("paper_*_state.json")):
        domain = _domain_from_state_filename(state_path.name)

        # The equities Alpaca book is a residual snapshot, NOT a PnLTracker
        # checkpoint (no cash_cents/fills_fifo). It persists only a realized
        # total, so it gets the realized-only fold compare (ADR-009 phase 3).
        # Detected by schema: has realized_pnl_cents but no fills-bearing
        # positions / cash_cents.
        try:
            raw = json.loads(state_path.read_text())
        except Exception as exc:  # noqa: BLE001 — corrupt file shouldn't abort the sweep
            results.append(
                {"book": state_path.name, "domain": domain, "ok": True, "skipped": f"read: {exc}"}
            )
            continue
        is_tracker_ckpt = (
            isinstance(raw, dict) and "cash_cents" in raw and "day_start_equity_cents" in raw
        )

        if not is_tracker_ckpt and isinstance(raw, dict) and "realized_pnl_cents" in raw:
            ok, detail = fold_realized_matches(
                domain,
                int(raw.get("realized_pnl_cents") or 0),
                tolerance_cents=tolerance_cents,
                db=db,
            )
        else:
            try:
                tracker = PnLTracker.from_checkpoint(state_path)
            except Exception as exc:  # noqa: BLE001 — a corrupt book shouldn't abort the sweep
                results.append(
                    {
                        "book": state_path.name,
                        "domain": domain,
                        "ok": True,
                        "skipped": f"load: {exc}",
                    }
                )
                continue
            ok, detail = fold_matches_tracker(
                domain, tracker, tolerance_cents=tolerance_cents, db=db
            )

        detail = dict(detail)
        detail["book"] = state_path.name
        detail.setdefault("domain", domain)
        detail["ok"] = ok
        results.append(detail)
    return results


def _fire_webhook(drifted: list[dict[str, Any]]) -> None:
    """Alert on drifted books; best-effort (swallow failures)."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        books = ", ".join(
            f"{d.get('domain')}(Δcash={d.get('cash_delta_cents')}c,"
            f"Δreal={d.get('realized_delta_cents')}c)"
            for d in drifted
        )
        notifier.notify_sync(
            "ledger_drift",
            f"paper-ledger shadow fold MISMATCH on {len(drifted)} book(s): {books}",
            {"drifted": drifted},
            severity="warning",
        )
    except Exception as exc:  # noqa: BLE001 — best-effort alerting
        logger.warning("ledger-soak webhook dispatch failed: %s", exc)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--tolerance", type=int, default=5, help="Max |residual| cents per book.")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    p.add_argument("--no-webhook", action="store_true", help="Skip webhook on drift.")
    args = p.parse_args(argv)

    results = run_soak(tolerance_cents=args.tolerance)
    drifted = [r for r in results if not r.get("ok")]

    if args.as_json:
        print(json.dumps({"results": results, "n_drifted": len(drifted)}, indent=2, default=str))
    else:
        for r in results:
            if "skipped" in r:
                logger.info("%s: skipped (%s)", r["book"], r["skipped"])
            elif r["ok"]:
                logger.info(
                    "%s: OK (%d events, Δcash=%dc Δreal=%dc)",
                    r["book"],
                    r.get("n_events", 0),
                    r.get("cash_delta_cents", 0),
                    r.get("realized_delta_cents", 0),
                )
            else:
                logger.warning(
                    "%s: DRIFT Δcash=%dc Δreal=%dc",
                    r["book"],
                    r.get("cash_delta_cents", 0),
                    r.get("realized_delta_cents", 0),
                )

    if drifted:
        if not args.no_webhook:
            _fire_webhook(drifted)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
