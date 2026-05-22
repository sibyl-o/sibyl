#!/usr/bin/env python3
"""Realized-variance writer for the OCaml VRP source (O3, task #32).

Reads last 30 trading days of closing prices from
``data/equities/prices/<TICKER>.parquet`` for every ticker in
``configs/festina_universe.txt``, computes annualized realized variance
of log returns, and writes an IPC artifact at
``${IPC_BASE_DIR:-/tmp/sibyl-dx}/realized_variance.json`` that the OCaml
``festina_writer.ml::vrp_score_of_surface`` will read.

Schema (mirrors vol_term.json / vrp.json layout)::

    {
      "as_of":  "<iso8601 UTC>",
      "source": "realized_variance",
      "window_days": 30,
      "scores": {
        "AAPL": {
          "realized_variance_30d_ann": 0.045,
          "realized_vol_30d_ann": 0.213,
          "n_observations": 30
        },
        ...
      }
    }

The OCaml side falls back to the existing fit-residual proxy when this
artifact is missing or stale, so this writer is safe to deploy
independently of the OCaml change.

Usage::

    sibyl-realized-variance-writer            # one-shot (systemd-friendly)
    sibyl-realized-variance-writer --once     # alias, explicit
    sibyl-realized-variance-writer --window-days 60
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
IPC_DIR = Path(os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx"))
OUT_FILE = IPC_DIR / "realized_variance.json"
UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"
PRICES_DIR = PROJECT_ROOT / "data" / "equities" / "prices"

DEFAULT_WINDOW_DAYS = 30
TRADING_DAYS_PER_YEAR = 252


def _load_universe(path: Path = UNIVERSE_FILE) -> list[str]:
    if not path.exists():
        logger.warning("universe file missing at %s; nothing to compute", path)
        return []
    return sorted(
        {
            line.strip()
            for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        }
    )


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)


def compute_realized_variance(
    closes: list[float], window_days: int = DEFAULT_WINDOW_DAYS
) -> dict[str, float] | None:
    """Annualized realized variance + vol from a closing-price series.

    Returns None when the series is too short to provide ``window_days``
    of returns. The variance uses the unbiased sample estimator
    (divide by n-1) so the magnitude is comparable to standard
    quant-finance realized-variance definitions.
    """
    if len(closes) < window_days + 1:
        return None
    tail = closes[-(window_days + 1) :]
    log_rets: list[float] = []
    for prev, curr in zip(tail[:-1], tail[1:]):
        if prev <= 0 or curr <= 0:
            return None
        log_rets.append(math.log(curr / prev))
    n = len(log_rets)
    if n < 2:
        return None
    mean = sum(log_rets) / n
    var = sum((r - mean) ** 2 for r in log_rets) / (n - 1)
    ann_var = var * TRADING_DAYS_PER_YEAR
    return {
        "realized_variance_30d_ann": float(ann_var),
        "realized_vol_30d_ann": float(math.sqrt(ann_var)),
        "n_observations": int(n),
    }


def _read_closes(ticker: str) -> list[float] | None:
    path = PRICES_DIR / f"{ticker}.parquet"
    if not path.exists():
        return None
    try:
        # Lazy-import so the script's import cost is dominated by the
        # universe load when no tickers need processing.
        import pandas as pd

        df = pd.read_parquet(path)
    except Exception as exc:  # noqa: BLE001 — corrupted parquet shouldn't kill the run
        logger.warning("parquet read failed for %s: %s", ticker, exc)
        return None
    if "close" not in df.columns or len(df) == 0:
        return None
    closes_raw = df["close"].dropna().tolist()
    if not closes_raw:
        return None
    return [float(c) for c in closes_raw]


def build_payload(tickers: list[str], window_days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
    scores: dict[str, dict[str, float]] = {}
    skipped: list[str] = []
    for ticker in tickers:
        closes = _read_closes(ticker)
        if closes is None:
            skipped.append(ticker)
            continue
        rv = compute_realized_variance(closes, window_days=window_days)
        if rv is None:
            skipped.append(ticker)
            continue
        scores[ticker] = rv
    if skipped:
        logger.info(
            "skipped %d/%d tickers (missing parquet or insufficient history): %s",
            len(skipped),
            len(tickers),
            ",".join(skipped[:10]) + ("..." if len(skipped) > 10 else ""),
        )
    return {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "realized_variance",
        "window_days": window_days,
        "scores": scores,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run once and exit. Default behavior (kept for systemd unit symmetry).",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help="Lookback window for variance (default 30 trading days).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=OUT_FILE,
        help="Output JSON path (default: $IPC_BASE_DIR/realized_variance.json).",
    )
    args = parser.parse_args(argv)
    _ = args.once  # explicit-noop: keeps the flag in --help for operator clarity

    tickers = _load_universe()
    if not tickers:
        logger.error("no tickers in universe; nothing to write")
        return 1

    payload = build_payload(tickers, window_days=args.window_days)
    if not payload["scores"]:
        logger.error(
            "computed 0 realized-variance scores from %d tickers; not writing artifact",
            len(tickers),
        )
        return 1

    _atomic_write(args.out, payload)
    logger.info(
        "wrote %s: %d/%d tickers, window=%dd",
        args.out,
        len(payload["scores"]),
        len(tickers),
        args.window_days,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
