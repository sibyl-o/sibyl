"""Generate paper trading contract IDs for NFL games.

Like NHL/MLB, NFL needs real matchup data from Kalshi since the model
requires actual team matchups for feature extraction.

Two modes:
  1. Scanner-based (preferred): queries Kalshi API for active game markets
  2. Fallback: returns empty list (off-season or API failure)

Usage:
    from sibyl.domains.nfl.contract_generator import generate_nfl_contracts

    # Async: uses market scanner
    contracts = await generate_nfl_contracts(client)

    # Sync wrapper for factory.py
    contracts = generate_nfl_contracts_sync(client)
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)


async def generate_nfl_contracts(
    client: KalshiClient,
    *,
    include_futures: bool = False,
) -> list[str]:
    """Scan Kalshi for active NFL game contracts.

    Args:
        client: Kalshi API client (live or demo).
        include_futures: If True, also include Super Bowl / AFC / NFC /
            division / MVP / win-total futures.  Default False
            (game-level only).

    Returns:
        List of contract ID strings the parser can handle.
    """
    from sibyl.domains.nfl.market_scanner import NFLMarketScanner
    from sibyl.domains.shared.binary_event_dedup import dedupe_binary_pairs

    scanner = NFLMarketScanner(client)

    try:
        summary = await scanner.scan(status="open")
    except Exception:
        logger.warning("NFL contract scan failed, returning empty list", exc_info=True)
        return []

    # Dedup binary-pair contracts (both teams per game) so the paper/live
    # trader cannot accidentally take correlated bets on the same event.
    deduped = dedupe_binary_pairs(summary.markets)
    pre_count = len(summary.markets)

    contract_ids: list[str] = []
    for result in deduped:
        if result.parsed is None:
            continue

        ctype = result.parsed.contract_type
        if ctype in ("win", "spread", "total"):
            contract_ids.append(result.ticker)
        elif include_futures and ctype in (
            "win_total",
            "super_bowl",
            "afc_championship",
            "nfc_championship",
            "division",
            "mvp",
        ):
            contract_ids.append(result.ticker)

    logger.info(
        "NFL scanner: %d game contracts, %d futures (%d parsed, %d->%d after dedup)",
        sum(
            1 for r in deduped if r.parsed and r.parsed.contract_type in ("win", "spread", "total")
        ),
        sum(
            1
            for r in deduped
            if r.parsed
            and r.parsed.contract_type
            in (
                "win_total",
                "super_bowl",
                "afc_championship",
                "nfc_championship",
                "division",
                "mvp",
            )
        ),
        summary.markets_parsed,
        pre_count,
        len(deduped),
    )
    return contract_ids


def generate_nfl_contracts_sync(
    client: KalshiClient,
    *,
    include_futures: bool = False,
) -> list[str]:
    """Synchronous wrapper for generate_nfl_contracts.

    Used by factory.py which runs in a sync context before
    the async event loop starts.
    """
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(
                    asyncio.run,
                    generate_nfl_contracts(
                        client,
                        include_futures=include_futures,
                    ),
                )
                return future.result(timeout=30)
        return loop.run_until_complete(
            generate_nfl_contracts(client, include_futures=include_futures)
        )
    except Exception:
        logger.warning(
            "NFL sync contract generation failed, returning empty list",
            exc_info=True,
        )
        return []
