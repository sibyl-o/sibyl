#!/usr/bin/env python3
"""Festina fundamentals value/quality producer (#43.3).

Computes per-ticker value+quality composite from FMP TTM ratios and
writes ``data/festina/fundamentals.json`` for the
:class:`sibyl.domains.equities.festina.fundamentals_source.FundamentalsSource`
adapter to read.

Composite formula:

    score = 0.6 * fcf_yield_ttm + 0.4 * roe_ttm

FCF yield = free cash flow / market cap (value tilt). ROE = net income /
equity (quality tilt). The 0.6/0.4 split slightly favors value over
quality — defensible because the v7 LightGBM ranker already captures a
lot of quality signal via momentum-on-fundamentals features, so this
source is mostly contributing the orthogonal value tilt.

Source data: FMP ``/stable/ratios?period=annual`` (annual TTM via
existing :class:`FMPValueFetcher`). Per the 2026-05-10 forensic
(``data/2026-05-10_deferred_followups.md`` task #2), FMP Premium-gates
``period=quarter`` so we go annual.

Usage::

    uv run python scripts/score_fundamentals.py
    uv run python scripts/score_fundamentals.py --universe-file configs/festina_universe.txt
    uv run python scripts/score_fundamentals.py --stub  # offline dev
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import random
import sys
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"
DEFAULT_OUTPUT = PROJECT_ROOT / "data" / "festina" / "fundamentals.json"


def _load_universe(path: Path) -> list[str]:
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


def _composite_score(features: dict) -> float | None:
    """Compute the value+quality composite from FMPValueFetcher output.

    Returns None when either FCF yield or ROE is NaN/missing — preferring
    coverage gaps over a half-formed score that would bias the adapter's
    cross-sectional normalization.

    Field lookup order documents the 2026-05-21 gmk-deploy discovery
    that FMP moved fcf_yield and ROE from ``ratios-ttm`` to
    ``key-metrics-ttm``:
      1. ``features['fmp_*']`` — FMPValueFetcher.compute_signals path
         (preserves the pre-move artifact format for any caller still
         using compute_signals).
      2. ``features['_raw']['metrics_ttm']`` — direct lookup of the new
         FMP field names. Producer adds this raw dict so the score has
         access to whatever compute_signals dropped on the floor.
    """
    fcf_yield = _resolve_field(features, "fmp_fcf_yield_ttm", "freeCashFlowYieldTTM")
    roe = _resolve_field(features, "fmp_roe_ttm", "returnOnEquityTTM")
    if not isinstance(fcf_yield, (int, float)) or math.isnan(float(fcf_yield)):
        return None
    if not isinstance(roe, (int, float)) or math.isnan(float(roe)):
        return None
    score = 0.6 * float(fcf_yield) + 0.4 * float(roe)
    # Bound extreme outliers — fcf_yield > 1.0 (>100% of mcap as FCF in
    # one year) is virtually always a corner-case data error (post-spinoff
    # cap structures, etc.). Same for roe > 5.0.
    if abs(score) > 5.0 or math.isnan(score) or math.isinf(score):
        return None
    return score


def _resolve_field(features: dict, compute_signals_key: str, raw_key: str):
    """Look up a field across compute_signals output AND raw FMP payload.

    Compute_signals' output is the canonical source when it has the value,
    falling back to the raw metrics_ttm dict for fields that FMP relocated
    to /key-metrics-ttm after the pre-2026-05 ratios-ttm schema.
    """
    primary = features.get(compute_signals_key)
    if isinstance(primary, (int, float)) and not math.isnan(float(primary)):
        return primary
    raw = features.get("_raw_metrics_ttm") or {}
    fallback = raw.get(raw_key)
    if isinstance(fallback, (int, float)) and not math.isnan(float(fallback)):
        return fallback
    return None


async def _score_live(
    tickers: list[str], concurrency: int = 4, min_interval_ms: int = 2000
) -> dict[str, float]:
    """Hit FMPValueFetcher per ticker; tolerate per-ticker failures.

    FMPValueFetcher.fetch() bundles ~5 endpoint calls per ticker (dcf,
    enterprise_values, dividends, ratios_ttm, metrics_ttm, owner_earnings).
    With concurrency=4 and min_interval_ms=1250 the effective rate is
    4 / 1.25s = 3.2 *tickers*/s = 16 *FMP-calls*/s = 960/min — over the
    Starter 300/min cap on its own. The previous (no-throttle)
    implementation tripped 429 on every ticker during the 2026-05-21
    gmk deploy. With this throttle we run at 1.25s/ticker × 5 calls =
    4 calls/s steady-state ≤ 240 FMP calls/min, well under 300/min.
    """
    from sibyl.domains.equities.data.fmp_value_fetcher import FMPValueFetcher

    fetcher = FMPValueFetcher()
    semaphore = asyncio.Semaphore(concurrency)
    interval_s = min_interval_ms / 1000.0
    scores: dict[str, float] = {}
    errors: list[str] = []

    async def _one(ticker: str) -> None:
        async with semaphore:
            try:
                data = await fetcher.fetch(ticker)
                if interval_s > 0:
                    await asyncio.sleep(interval_s)
            except Exception as exc:  # noqa: BLE001 — per-ticker isolation
                logger.debug("FMP value fetch failed for %s: %s", ticker, exc)
                errors.append(ticker)
                return
        if not data:
            return
        features = FMPValueFetcher.compute_signals(data)
        # Pass-through the raw metrics_ttm dict so _composite_score can
        # fall back to FMP's post-2026-05 field names that compute_signals
        # doesn't pick up. Keeps compute_signals unchanged for its other
        # callers (the equities model trainer) — they continue to see
        # NaN until that fetcher is also updated, but the festina source
        # works today.
        features["_raw_metrics_ttm"] = data.get("metrics_ttm") or {}
        score = _composite_score(features)
        if score is not None:
            scores[ticker] = score

    try:
        await asyncio.gather(*(_one(t) for t in tickers))
    finally:
        await fetcher.close()

    if errors:
        logger.info("FMP errors on %d tickers (excluded)", len(errors))
    return scores


def _stub_scores(tickers: list[str]) -> dict[str, float]:
    """Deterministic synthetic scores. Range matches typical FCF-yield-
    weighted composites for S&P 500 names: ~[-0.05, +0.25].
    """
    scores: dict[str, float] = {}
    for ticker in tickers:
        seed = int(hashlib.sha256(f"fundamentals:{ticker}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        scores[ticker] = round(rng.triangular(-0.05, 0.25, 0.08), 4)
    return scores


def _write_artifact(out_path: Path, scores: dict[str, float]) -> None:
    payload = {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "fundamentals",
        "scores": scores,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--universe-file", type=str, default=str(DEFAULT_UNIVERSE_FILE))
    parser.add_argument("--out", type=str, default=str(DEFAULT_OUTPUT))
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Max in-flight FMP requests (Starter 300/min, ~5 calls per ticker)",
    )
    parser.add_argument(
        "--min-interval-ms",
        type=int,
        default=2000,
        help=(
            "Minimum delay per ticker within a semaphore slot (default 1250 ms). "
            "Each ticker triggers ~5 FMP calls; 1.25s gives 4 calls/s steady-state "
            "≤ 240/min, under FMP Starter's 300/min cap."
        ),
    )
    parser.add_argument(
        "--stub",
        action="store_true",
        help="Emit deterministic synthetic scores (no network) for offline dev",
    )
    args = parser.parse_args(argv)

    tickers = _load_universe(Path(args.universe_file))
    if not tickers:
        logger.error("empty universe at %s", args.universe_file)
        return 2
    logger.info("scoring %d tickers (mode=%s)", len(tickers), "stub" if args.stub else "FMP")

    if args.stub:
        scores = _stub_scores(tickers)
    else:
        scores = asyncio.run(_score_live(tickers, args.concurrency, args.min_interval_ms))

    if not scores:
        logger.error("no tickers scored — refusing to write empty artifact")
        return 1

    _write_artifact(Path(args.out), scores)
    logger.info("wrote %d/%d scores to %s", len(scores), len(tickers), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
