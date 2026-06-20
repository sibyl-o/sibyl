#!/usr/bin/env python3
"""Write the analytical equity-index beta-hedge snapshot for /portal/futures.

Observability-only (never routes a trade). Computes the MES beta-hedge target
for the live equity book and persists ``data/equity_index_beta_hedge.json`` via
the hedger's own atomic writer. Mirrors the festina-writer family: a one-shot,
timer-driven IPC artifact. Logic + provenance live in
``sibyl.trading.futures.beta_snapshot``.

Run on a timer (``sibyl-beta-hedge-writer.timer``) or ad-hoc:

    uv run python scripts/write_beta_hedge_snapshot.py --once
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.positions.ledger import PositionsLedger
from sibyl.trading.futures.beta_snapshot import compute_and_write

logger = logging.getLogger("beta_hedge_snapshot")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def run_once(*, hedge_root: str, window: int) -> int:
    """Compute + persist one snapshot. Returns a process exit code."""
    # Absolute state_dir (NOT a cwd-relative "data" — the #679 footgun the
    # config docstring warns about): the artifact must land in the repo's data/.
    state_dir = str(PROJECT_ROOT / "data")
    store = EquityDataStore(str(PROJECT_ROOT / "data" / "equities"))
    ledger = PositionsLedger()

    result = compute_and_write(
        ledger=ledger,
        store=store,
        state_dir=state_dir,
        hedge_root=hedge_root,
        window=window,
    )
    print(json.dumps(result.__dict__, indent=2))
    if result.status == "written":
        logger.info(
            "beta-hedge snapshot written: %s β-legs, target %s %s, dollar_beta=%s¢ (%s)",
            result.n_equity_positions,
            result.target_hedge_quantity,
            result.hedge_root,
            result.dollar_beta_cents,
            result.detail,
        )
    else:
        # Not an error — an honest empty state (no live book / no SPY price).
        logger.info("beta-hedge snapshot not written (%s): %s", result.status, result.detail)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="write_beta_hedge_snapshot", description=__doc__)
    p.add_argument("--once", action="store_true", help="Run a single snapshot and exit.")
    p.add_argument("--hedge-root", default="MES", help="Futures family to size the hedge in.")
    p.add_argument(
        "--window", type=int, default=252, help="Trailing trading days for the beta regression."
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    # --once is the only mode today; accepted for parity with the writer family.
    return run_once(hedge_root=args.hedge_root, window=args.window)


if __name__ == "__main__":
    raise SystemExit(main())
