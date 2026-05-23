#!/usr/bin/env python3
"""Realized-tail writer for the OCaml stress_headroom source (O4, Bates).

Reads last 252 trading days of closing prices from
``data/equities/prices/<TICKER>.parquet`` for every ticker in
``configs/festina_universe.txt``, computes the empirical 2.5th and 5th
percentile of daily log returns, and writes an IPC artifact at
``${IPC_BASE_DIR:-/tmp/sibyl-dx}/realized_tail.json`` that the OCaml
``festina_writer.ml::stress_headroom_score_of_surface`` will read.

The OCaml side runs a Bates jump-diffusion Monte Carlo at the same
1-day horizon and compares the simulated tail to this empirical
baseline. ``tail_headroom`` is then defined as
``baseline_tail - simulated_tail`` (in log-return space), so positive
values = more headroom than the trailing-year baseline.

Schema (mirrors realized_variance.json layout)::

    {
      "as_of":      "<iso8601 UTC>",
      "source":     "realized_tail",
      "window_days": 252,
      "horizon_days": 1,
      "scores": {
        "AAPL": {
          "realized_tail_q025_1d": -0.0421,
          "realized_tail_q050_1d": -0.0287,
          "n_observations": 252
        },
        ...
      }
    }

The OCaml side falls back to the existing SVI left-wing-slope proxy
when this artifact is missing or stale, so this writer is safe to
deploy independently of the OCaml change.

Usage::

    sibyl-realized-tail-writer            # one-shot (systemd-friendly)
    sibyl-realized-tail-writer --once     # alias, explicit
    sibyl-realized-tail-writer --window-days 504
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
OUT_FILE = IPC_DIR / "realized_tail.json"
UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"
PRICES_DIR = PROJECT_ROOT / "data" / "equities" / "prices"

DEFAULT_WINDOW_DAYS = 252
HORIZON_DAYS = 1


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


def _quantile(sorted_xs: list[float], q: float) -> float:
    """Linear-interpolated quantile of a pre-sorted ascending list.

    Matches numpy's default ``linear`` interpolation, so the OCaml MC
    side and any downstream comparison against numpy-derived quantiles
    line up exactly.
    """
    n = len(sorted_xs)
    if n == 0:
        return float("nan")
    if n == 1:
        return sorted_xs[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_xs[lo]
    frac = pos - lo
    return sorted_xs[lo] * (1.0 - frac) + sorted_xs[hi] * frac


def compute_realized_tail(
    closes: list[float], window_days: int = DEFAULT_WINDOW_DAYS
) -> dict[str, float] | None:
    """Empirical left-tail quantiles of daily log returns.

    Returns None when the series is too short to provide ``window_days``
    of returns, since the 2.5th percentile of fewer than ~40 returns is
    not meaningful (the smallest observation IS the empirical quantile
    until n hits the inverse of the quantile).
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
    if n < 40:
        return None
    sorted_rets = sorted(log_rets)
    return {
        "realized_tail_q025_1d": float(_quantile(sorted_rets, 0.025)),
        "realized_tail_q050_1d": float(_quantile(sorted_rets, 0.05)),
        "n_observations": int(n),
    }


def _read_closes(ticker: str) -> list[float] | None:
    path = PRICES_DIR / f"{ticker}.parquet"
    if not path.exists():
        return None
    try:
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
        rt = compute_realized_tail(closes, window_days=window_days)
        if rt is None:
            skipped.append(ticker)
            continue
        scores[ticker] = rt
    if skipped:
        logger.info(
            "skipped %d/%d tickers (missing parquet or insufficient history): %s",
            len(skipped),
            len(tickers),
            ",".join(skipped[:10]) + ("..." if len(skipped) > 10 else ""),
        )
    return {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "realized_tail",
        "window_days": window_days,
        "horizon_days": HORIZON_DAYS,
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
        help="Lookback window for tail percentiles (default 252 trading days).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=OUT_FILE,
        help="Output JSON path (default: $IPC_BASE_DIR/realized_tail.json).",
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
            "computed 0 realized-tail scores from %d tickers; not writing artifact",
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
