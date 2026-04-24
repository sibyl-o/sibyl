#!/usr/bin/env python3
"""Convenience wrapper around ``sibyl rl-train eval``.

Canonical path is the CLI command — this script exists so operators
can wire the evaluation into ad-hoc shell pipelines (``watch``, cron,
etc.) without the Typer startup overhead of the full ``sibyl`` entry.

Usage::

    uv run python scripts/rl_execution_eval.py \\
        --weights models/rl_execution/v1/weights.bin \\
        --corpus-dir data/lob \\
        --holdout-days 7
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, default=Path("models/rl_execution/v1/weights.bin"))
    parser.add_argument("--corpus-dir", type=Path, default=Path("data/lob"))
    parser.add_argument("--holdout-days", type=int, default=7)
    parser.add_argument("--symbols", type=str, default="BTC,ETH")
    args = parser.parse_args(argv)

    # Import lazily so --help renders even if heavy deps would otherwise
    # fail at import time (e.g. pyarrow missing in a minimal env).
    from sibyl.cli.rl_train_cli import eval_cmd

    try:
        eval_cmd(
            weights=args.weights,
            corpus_dir=args.corpus_dir,
            holdout_days=args.holdout_days,
            symbols=args.symbols,
        )
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
