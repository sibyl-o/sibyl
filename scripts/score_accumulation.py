#!/usr/bin/env python3
"""Festina accumulation A/D producer.

Computes a per-ticker accumulation/distribution score from OHLCV history
and writes the result to ``data/festina/accumulation.json`` for the
:class:`sibyl.domains.equities.festina.accumulation_source.AccumulationSource`
adapter to read.

A/D line — per Marc Chaikin's original formulation:

    Money Flow Multiplier = ((Close - Low) - (High - Close)) / (High - Low)
    Money Flow Volume     = Multiplier × Volume
    A/D line              = cumulative sum of MFV over the window

The producer emits the 90-day cumulative A/D *value* (volume-scaled, raw)
per ticker. The adapter's ``_normalize`` does cross-sectional min-max to
[-1, +1], so the absolute scale is irrelevant — only the relative ranking
across the universe matters. Tickers with rising A/D (accumulation) land
near +1; tickers with falling A/D (distribution) near -1.

Usage::

    uv run python scripts/score_accumulation.py
    uv run python scripts/score_accumulation.py --universe-file configs/festina_universe.txt
    uv run python scripts/score_accumulation.py --out data/festina/accumulation.json
    uv run python scripts/score_accumulation.py --window-days 60 --stub
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"
DEFAULT_OUTPUT = PROJECT_ROOT / "data" / "festina" / "accumulation.json"

# yfinance accepts a list of tickers and returns all of them in ONE HTTP
# round-trip — so we batch instead of calling yf.download() per ticker (which,
# over the ~300-470-ticker universe in a tight daily burst, is exactly the
# shape that trips Yahoo's IP throttle/temp-ban and silently zeroes the signal).
_CHUNK_SIZE = 100
_INTER_CHUNK_SLEEP_S = 1.0


def _load_universe(path: Path) -> list[str]:
    """Read newline-separated tickers from ``path``, ignoring blanks + comments.

    Mirrors ``scripts/options_chain_service.py::_load_universe_file`` so
    the two producers stay in sync on canonical universe parsing.
    """
    if not path.exists():
        logger.warning("universe file %s not found", path)
        return []
    tickers: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tickers.append(line.upper())
    return tickers


def _compute_ad_from_frame(df: pd.DataFrame | None, window_days: int = 90) -> float | None:
    """Cumulative A/D line value at the most recent close, from an OHLCV frame.

    Pure function (no network) so it's unit-testable. Returns None when the
    frame is empty, a required column is missing, or fewer than 5 valid rows
    remain (delisted ticker / universe typo) — skip rather than emit garbage.
    """
    if df is None or df.empty:
        return None
    required = {"High", "Low", "Close", "Volume"}
    if not required.issubset(df.columns):
        logger.debug("missing OHLCV columns: %s", set(df.columns))
        return None

    # Batched downloads align all tickers on a shared index, so a ticker that
    # didn't trade on some dates carries NaN rows — drop them before counting.
    df = df.dropna(subset=["High", "Low", "Close", "Volume"]).tail(window_days)
    if len(df) < 5:
        return None

    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    close = df["Close"].astype(float)
    volume = df["Volume"].astype(float)

    span = high - low
    # Avoid division-by-zero on degenerate days (e.g. limit-locked sessions).
    # Per Chaikin, MFM is undefined when High == Low; map to 0.
    mfm = ((close - low) - (high - close)) / span.where(span != 0, 1.0)
    mfm = mfm.where(span != 0, 0.0)
    mfv = mfm * volume
    return float(mfv.sum())


def _extract_frame(raw: pd.DataFrame | None, ticker: str) -> pd.DataFrame | None:
    """Pull one ticker's OHLCV sub-frame out of a batched yf.download result.

    With ``group_by="ticker"`` the columns are a MultiIndex keyed by ticker;
    a single-ticker download can come back flat — handle both.
    """
    import pandas as pd

    if raw is None or raw.empty:
        return None
    cols = raw.columns
    if isinstance(cols, pd.MultiIndex):
        if ticker not in cols.get_level_values(0):
            return None
        return raw[ticker]
    return raw  # flat (single-ticker) frame


def _download_batch(tickers: list[str], window_days: int = 90) -> dict[str, pd.DataFrame]:
    """Fetch OHLCV for ALL tickers in a few batched calls (not one per ticker).

    Chunked at ``_CHUNK_SIZE`` with a polite inter-chunk sleep and a single
    retry per chunk. ~300-470 per-ticker HTTP calls collapse to a handful.
    """
    try:
        import yfinance as yf
    except ImportError:
        logger.error("yfinance not installed; pip install yfinance")
        return {}

    end = datetime.now(UTC)
    start = end - timedelta(days=window_days * 2)  # 2x buffer for weekends/holidays
    chunks = [tickers[i : i + _CHUNK_SIZE] for i in range(0, len(tickers), _CHUNK_SIZE)]
    frames: dict[str, pd.DataFrame] = {}

    for ci, chunk in enumerate(chunks, 1):
        raw = None
        for attempt in (1, 2):
            try:
                raw = yf.download(
                    chunk,
                    start=start.date(),
                    end=end.date(),
                    progress=False,
                    auto_adjust=False,
                    group_by="ticker",
                    threads=True,
                )
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "yfinance batch %d/%d (attempt %d, %d tickers) failed: %s",
                    ci,
                    len(chunks),
                    attempt,
                    len(chunk),
                    exc,
                )
                if attempt == 1:
                    time.sleep(2.0)
        if raw is not None and not raw.empty:
            for t in chunk:
                sub = _extract_frame(raw, t)
                if sub is not None:
                    frames[t] = sub
        if ci < len(chunks):
            time.sleep(_INTER_CHUNK_SLEEP_S)
    return frames


def _compute_ad_line(ticker: str, window_days: int = 90) -> float | None:
    """Single-ticker A/D (back-compat wrapper around the batched path)."""
    frames = _download_batch([ticker], window_days)
    return _compute_ad_from_frame(frames.get(ticker), window_days)


def _stub_scores(tickers: list[str]) -> dict[str, float]:
    """Deterministic synthetic scores seeded by ticker — matches the
    stub-mode pattern from ``score_uw_cli._stub_scores`` so offline dev
    runs are stable + reproducible.
    """
    import hashlib
    import random

    scores: dict[str, float] = {}
    for ticker in tickers:
        seed = int(hashlib.sha256(f"accumulation:{ticker}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        # A/D values are volume-scaled — pick a magnitude that matches
        # roughly what real S&P 500 mid-caps produce (~1e9-1e10).
        scores[ticker] = round(rng.triangular(-5e9, 5e9, 0.5e9), 2)
    return scores


def _write_artifact(out_path: Path, scores: dict[str, float]) -> None:
    """Same payload shape as AccumulationSource expects (see _file_backed.py)."""
    payload = {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "accumulation",
        "scores": scores,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--universe-file",
        type=str,
        default=str(DEFAULT_UNIVERSE_FILE),
        help=f"Newline-separated ticker file (default: {DEFAULT_UNIVERSE_FILE.name})",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=str(DEFAULT_OUTPUT),
        help=f"Output artifact path (default: {DEFAULT_OUTPUT.relative_to(PROJECT_ROOT)})",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=90,
        help="Trading-day lookback window for the A/D sum (default: 90)",
    )
    parser.add_argument(
        "--stub",
        action="store_true",
        help="Emit deterministic synthetic scores (no network fetch) for offline dev",
    )
    args = parser.parse_args(argv)

    universe_path = Path(args.universe_file)
    out_path = Path(args.out)

    tickers = _load_universe(universe_path)
    if not tickers:
        logger.error("empty universe at %s", universe_path)
        return 2
    logger.info(
        "scoring %d tickers (window=%dd, mode=%s)",
        len(tickers),
        args.window_days,
        "stub" if args.stub else "yfinance",
    )

    if args.stub:
        scores = _stub_scores(tickers)
    else:
        # One batched download for the whole universe, then pure per-ticker math.
        frames = _download_batch(tickers, args.window_days)
        scores = {}
        for ticker in tickers:
            value = _compute_ad_from_frame(frames.get(ticker), args.window_days)
            if value is not None and math.isfinite(value):
                scores[ticker] = value
        logger.info("computed A/D for %d/%d tickers", len(scores), len(tickers))

    if not scores:
        logger.error("no tickers scored — refusing to write empty artifact")
        return 1

    _write_artifact(out_path, scores)
    logger.info("wrote %d/%d scores to %s", len(scores), len(tickers), out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
