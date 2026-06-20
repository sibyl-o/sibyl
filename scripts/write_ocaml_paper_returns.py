#!/usr/bin/env python3
"""Oneshot writer: OCaml paper-book equity snapshot → daily returns for the tournament.

Samples the OCaml paper checkpoint, folds it into a persistent equity history, and
writes the derived daily fractional-return series to the StrategyTournament
returns_path. The OCaml checkpoint is a snapshot (no equity curve), so the history
is accumulated across daily runs; see ``sibyl.trading.ocaml_paper_returns`` for the
reset-aware accumulator design. Fail-soft: always exits 0.
"""

from __future__ import annotations

import argparse
import logging

from sibyl.trading.ocaml_paper_returns import (
    DEFAULT_CHECKPOINT_PATH,
    DEFAULT_HISTORY_PATH,
    DEFAULT_RETURNS_PATH,
    write_ocaml_paper_returns,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--checkpoint", default=DEFAULT_CHECKPOINT_PATH, help="OCaml paper checkpoint path"
    )
    parser.add_argument(
        "--history", default=DEFAULT_HISTORY_PATH, help="Accumulated equity-history path"
    )
    parser.add_argument(
        "--out", default=DEFAULT_RETURNS_PATH, help="Tournament returns_path to write"
    )
    parser.add_argument(
        "--once", action="store_true", help="Single pass (the only mode; for unit-file parity)"
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    n = write_ocaml_paper_returns(args.checkpoint, args.history, args.out)
    logging.getLogger("ocaml_paper_returns").info("wrote %d daily returns to %s", n, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
