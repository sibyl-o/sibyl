#!/usr/bin/env python3
"""Excise a cross-domain contamination lot from PnLTracker checkpoints (ADR-013).

Background
----------
A futures contract ``MESM26`` (CME Micro E-mini S&P, Jun-2026) was placed-and-
filled inside non-futures paper traders and persisted as a stuck open position in
several PnLTracker checkpoints (``data/paper_*_state.json``). The paper-ledger
soak (``scripts/paper_ledger_soak.py``) correctly flags it: the per-domain
``paper_ledger_events`` fold can't reproduce a lot tagged ``futures``/``unknown``
that sits in a non-futures checkpoint, so the book drifts and blocks the ADR-013
canonical cutover.

This script removes the spurious lot while preserving the tracker's accounting
invariant ``cash_cents + open_cost_basis - realized == initial``. The lot was
never a real trade, so the cash that was "spent" to open it is returned: removing
a position of cost basis ``C`` and adding ``C`` back to ``cash_cents`` leaves the
identity unchanged (basis → cash, no realized booked).

It is **idempotent** (a checkpoint with no matching lot is left untouched),
**backs up** every file it mutates (``.bak-mesm26-YYYYMMDD``), writes atomically,
and **verifies** the result reloads with a clean invariant before committing.

Run the code fix FIRST (the foreign-contract guard) so the injector can't
re-inject, then stop the affected paper services, then run this — see
``docs/runbooks/mesm26_contamination_cleanup.md``.

Usage::

    uv run python scripts/repair_mesm26_contamination.py --dry-run        # preview
    uv run python scripts/repair_mesm26_contamination.py                   # apply
    uv run python scripts/repair_mesm26_contamination.py --contract MESM26 \
        --data-dir data --glob 'paper_*_state.json'
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _cost_basis_cents(pos: dict[str, Any]) -> int:
    """Σ(price × qty) over the position's FIFO fills."""
    return int(sum(int(price) * int(qty) for price, qty in pos.get("fills_fifo", [])))


def repair_one(
    path: Path,
    contract_id: str,
    *,
    dry_run: bool,
    backup_suffix: str,
) -> dict[str, Any]:
    """Excise ``contract_id`` from one checkpoint, restoring the invariant.

    Returns a result dict (never raises on a single bad file).
    """
    result: dict[str, Any] = {"book": path.name, "action": "skipped"}
    try:
        state = json.loads(path.read_text())
    except Exception as exc:  # noqa: BLE001 — a bad file shouldn't abort the sweep
        result.update(action="error", reason=f"read: {exc}")
        return result

    positions = state.get("positions")
    if not isinstance(positions, dict) or contract_id not in positions:
        result["reason"] = f"no {contract_id} lot"
        return result

    pos = positions[contract_id]
    basis = _cost_basis_cents(pos)
    before_cash = int(state.get("cash_cents", 0))

    # Return the (never-real) lot's cash and drop the position. basis → cash
    # leaves cash + open_cost - realized == initial unchanged.
    state["cash_cents"] = before_cash + basis
    del positions[contract_id]

    result.update(
        action="dry-run" if dry_run else "repaired",
        cost_basis_cents=basis,
        cash_before=before_cash,
        cash_after=state["cash_cents"],
    )

    if dry_run:
        return result

    # Back up the original, then write atomically.
    backup = path.with_suffix(path.suffix + f".{backup_suffix}")
    if not backup.exists():
        backup.write_text(path.read_text())
        result["backup"] = backup.name
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)

    # Verify the rewritten checkpoint reloads with a clean invariant.
    try:
        from sibyl.monitoring.pnl_tracker import PnLTracker

        tracker = PnLTracker.from_checkpoint(path)
        ok, residual = tracker.check_accounting_consistency(tolerance_cents=0)
        result["invariant_ok"] = bool(ok)
        result["residual_cents"] = int(residual)
        if not ok:
            result["action"] = "error"
            result["reason"] = f"invariant residual {residual}c after repair"
    except Exception as exc:  # noqa: BLE001
        result["action"] = "error"
        result["reason"] = f"verify: {exc}"
    return result


def run(
    data_dir: Path,
    contract_id: str,
    glob: str,
    *,
    dry_run: bool,
) -> list[dict[str, Any]]:
    backup_suffix = f"bak-mesm26-{datetime.now(UTC):%Y%m%d}"
    results: list[dict[str, Any]] = []
    for path in sorted(data_dir.glob(glob)):
        results.append(repair_one(path, contract_id, dry_run=dry_run, backup_suffix=backup_suffix))
    return results


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--data-dir", default="data", help="Checkpoint directory (default: data).")
    p.add_argument("--contract", default="MESM26", help="Contract id to excise.")
    p.add_argument(
        "--glob",
        default="paper_*_state.json",
        help="Glob for PnLTracker checkpoints (default: paper_*_state.json).",
    )
    p.add_argument("--dry-run", action="store_true", help="Preview; write nothing.")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    args = p.parse_args(argv)

    results = run(Path(args.data_dir), args.contract, args.glob, dry_run=args.dry_run)
    n_repaired = sum(1 for r in results if r["action"] in ("repaired", "dry-run"))
    n_errors = sum(1 for r in results if r["action"] == "error")

    if args.as_json:
        print(
            json.dumps(
                {"results": results, "n_repaired": n_repaired, "n_errors": n_errors},
                indent=2,
            )
        )
    else:
        for r in results:
            if r["action"] == "error":
                logger.warning("%s: ERROR (%s)", r["book"], r.get("reason"))
            elif r["action"] in ("repaired", "dry-run"):
                logger.info(
                    "%s: %s %s (cost_basis=%dc, cash %d→%d, invariant_ok=%s)",
                    r["book"],
                    r["action"],
                    args.contract,
                    r.get("cost_basis_cents", 0),
                    r.get("cash_before", 0),
                    r.get("cash_after", 0),
                    r.get("invariant_ok", "—"),
                )
            else:
                logger.info("%s: skipped (%s)", r["book"], r.get("reason"))
        logger.info(
            "repair summary: %d book(s) %s, %d error(s)",
            n_repaired,
            "to repair" if args.dry_run else "repaired",
            n_errors,
        )
    return 1 if n_errors else 0


if __name__ == "__main__":
    sys.exit(main())
