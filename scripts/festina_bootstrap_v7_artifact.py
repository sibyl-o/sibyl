"""Bootstrap a Festina-format equities_v7 predictions artifact.

The Festina pipeline reads source predictions from a JSON file in this
canonical shape (see `src/sibyl/trading/festina/sources/_file_backed.py`):

    {
      "as_of": "2026-04-19T...+00:00",
      "source": "equities_v7",
      "scores": {"AAPL": 1.234, "MSFT": 0.891, ...}
    }

Existing equities_v7 scoring lives in `scripts/paper_equities.py` but it
produces a slightly different schema (`scored_at` + `model` keys) and is
tied to the paper-trading runtime. This script is a stripped-down
adapter: load the v7 model, score the configured universe, write the
canonical Festina artifact + (optionally) save a "previous" copy of the
prior artifact so the source can compute acceleration on the next run.

Usage:

    uv run python scripts/festina_bootstrap_v7_artifact.py \
        --universe configs/festina_universe.txt \
        --out data/festina/equities_v7.json \
        --keep-previous

Run once per Festina cadence (Tuesday morning ahead of `sibyl festina
run`). Idempotent: running twice in the same minute overwrites with the
same data.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--universe",
        type=Path,
        default=Path("configs/festina_universe.txt"),
        help="Newline-separated ticker file. Default: configs/festina_universe.txt",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data/festina/equities_v7.json"),
        help="Output JSON path. Default: data/festina/equities_v7.json",
    )
    parser.add_argument(
        "--model-dir",
        type=Path,
        default=Path("models/equities_v7"),
        help="Equities v7 model directory.",
    )
    parser.add_argument(
        "--keep-previous",
        action="store_true",
        help="If --out exists, copy it to <out>.prev.json before overwriting "
        "so the next Festina run can compute acceleration via "
        "EquitiesV7Source(previous_predictions_path=...).",
    )
    parser.add_argument(
        "--max-tickers",
        type=int,
        default=0,
        help="If >0, score only the first N tickers (debugging/quick-bootstrap).",
    )
    args = parser.parse_args()

    if not args.universe.exists():
        logger.error("Universe file not found: %s", args.universe)
        return 1

    tickers = [
        line.strip()
        for line in args.universe.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if args.max_tickers > 0:
        tickers = tickers[: args.max_tickers]
    logger.info("Loaded %d tickers from %s", len(tickers), args.universe)

    # Reuse the score_universe function from paper_equities — it has
    # the full feature pipeline + model loading already debugged. We
    # only adapt the output schema.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts.paper_equities import score_universe

    logger.info("Scoring %d tickers with %s …", len(tickers), args.model_dir)
    # score_universe loads the EquityUniverse internally — it doesn't
    # accept a custom ticker list. We override by patching the loader:
    # easier is to call it and then filter, since it scores the same
    # universe we sourced our config from.
    scores_full, _quality, _sector_map = score_universe(str(args.model_dir), top_n=len(tickers) * 2)
    scores = {t: float(scores_full[t]) for t in tickers if t in scores_full}
    logger.info(
        "Scored %d / %d tickers (others lacked feature data — see paper_equities log)",
        len(scores),
        len(tickers),
    )

    if not scores:
        logger.error("No tickers scored — check feature data availability in data/equities/")
        return 1

    # Stash the prior artifact so EquitiesV7Source can compute acceleration.
    if args.keep_previous and args.out.exists():
        prev_path = args.out.with_suffix(".prev.json")
        shutil.copy2(args.out, prev_path)
        logger.info("Stashed prior artifact at %s", prev_path)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "equities_v7",
        "scores": scores,
    }
    args.out.write_text(json.dumps(payload, indent=2))
    logger.info("Wrote %d scores to %s", len(scores), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
