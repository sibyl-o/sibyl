#!/usr/bin/env python3
"""Festina analyst revision-momentum producer (#43.2).

Computes per-ticker analyst revision-momentum from FMP's price-target
consensus summary and writes ``data/festina/analyst.json`` for the
:class:`sibyl.domains.equities.festina.analyst_source.AnalystSource`
adapter to read.

Revision-momentum formula:

    score = (lastMonthAvgPriceTarget - lastQuarterAvgPriceTarget)
            / lastQuarterAvgPriceTarget

If analysts have been raising their targets over the last month versus
the trailing quarter, the score is positive (bullish revision). The
adapter cross-sectional-normalizes to signed [-1, +1], so the top
decile lands near +1 and the bottom near -1.

Usage::

    uv run python scripts/score_analyst.py
    uv run python scripts/score_analyst.py --universe-file configs/festina_universe.txt
    uv run python scripts/score_analyst.py --stub  # offline dev
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import random
import sys
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"
DEFAULT_OUTPUT = PROJECT_ROOT / "data" / "festina" / "analyst.json"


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


def _revision_score(summary: dict) -> float | None:
    """Compute revision momentum from a price-target-summary dict.

    Returns None when either the last-month or last-quarter target is
    missing, zero, or non-numeric (FMP returns nulls for thinly-covered
    names). The adapter then drops the ticker rather than emit garbage.
    """
    month = summary.get("lastMonthAvgPriceTarget")
    quarter = summary.get("lastQuarterAvgPriceTarget")
    if not isinstance(month, (int, float)) or not isinstance(quarter, (int, float)):
        return None
    if quarter == 0:
        return None
    delta = (month - quarter) / quarter
    # Bound extreme outliers — analyst revision >50% within a quarter is
    # virtually always a data error (split-adjustment issue, M&A, etc.).
    # Clip to keep min-max normalization across the universe stable.
    if delta != delta or abs(delta) > 1.0:  # NaN or wild outlier
        return None
    return float(delta)


async def _score_live(
    tickers: list[str], concurrency: int = 4, min_interval_ms: int = 1000
) -> dict[str, float]:
    """Hit FMP price-target-summary for each ticker; tolerate per-ticker failures.

    Rate budget: FMP Starter is 300 req/min. The previous (no-throttle)
    implementation burst at ~4800 req/min and tripped 429 on every
    ticker during the 2026-05-21 gmk deploy. With concurrency=4 and
    min_interval_ms=250 the steady-state rate is 4/0.25 = 16 req/s =
    960/min — but the in-flight cap is what FMP actually measures, so
    we add a sleep INSIDE the semaphore slot to keep slot turnover ≤
    300/min and stay under the 60-second sliding-window cap.

    Matches the throttle pattern in `score_uw_cli._score_live` which
    has been stable in production for weeks.
    """
    from sibyl.domains.equities.data.price_target_fetcher import PriceTargetFetcher

    fetcher = PriceTargetFetcher()
    semaphore = asyncio.Semaphore(concurrency)
    interval_s = min_interval_ms / 1000.0
    scores: dict[str, float] = {}
    errors: list[str] = []

    async def _one(ticker: str) -> None:
        async with semaphore:
            try:
                summary = await fetcher.fetch_price_target_summary(ticker)
                # Throttle: sleep inside the semaphore slot so the slot
                # isn't released until the interval has elapsed. Effective
                # rate cap = concurrency / interval_s req/s.
                if interval_s > 0:
                    await asyncio.sleep(interval_s)
            except Exception as exc:  # noqa: BLE001 — per-ticker isolation
                logger.debug("FMP price-target fetch failed for %s: %s", ticker, exc)
                errors.append(ticker)
                return
        if not summary:
            return
        score = _revision_score(summary)
        if score is not None:
            scores[ticker] = score

    try:
        await asyncio.gather(*(_one(t) for t in tickers))
    finally:
        await fetcher.close()

    if errors:
        logger.info("FMP errors on %d tickers (excluded from artifact)", len(errors))
    return scores


def _stub_scores(tickers: list[str]) -> dict[str, float]:
    """Deterministic synthetic scores seeded by ticker — mirrors
    ``score_uw_cli._stub_scores`` so offline dev runs are reproducible.

    Range matches typical revision-momentum magnitudes for S&P 500
    names — analyst targets move ~5-15% over a quarter in normal regimes,
    so triangular(-0.20, 0.20, 0.0) covers the distribution.
    """
    scores: dict[str, float] = {}
    for ticker in tickers:
        seed = int(hashlib.sha256(f"analyst:{ticker}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        scores[ticker] = round(rng.triangular(-0.20, 0.20, 0.0), 4)
    return scores


def _write_artifact(out_path: Path, scores: dict[str, float]) -> None:
    payload = {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "analyst",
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
    )
    parser.add_argument("--out", type=str, default=str(DEFAULT_OUTPUT))
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Max in-flight FMP requests (Starter tier: 300/min)",
    )
    parser.add_argument(
        "--min-interval-ms",
        type=int,
        default=1000,
        help=(
            "Minimum delay per request within a semaphore slot (default 250 ms). "
            "Keeps the effective rate under FMP Starter's 300/min cap."
        ),
    )
    parser.add_argument(
        "--stub",
        action="store_true",
        help="Emit deterministic synthetic scores (no network fetch) for offline dev",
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
