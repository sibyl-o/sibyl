"""Generate paper trading contract IDs for NHL games.

Unlike crypto/economics generators that create synthetic IDs, NHL
needs real matchup data from Kalshi since the model requires actual
team matchups for feature extraction.

Two modes:
  1. Scanner-based (preferred): queries Kalshi API for active game markets
  2. Fallback: returns empty list (user must supply IDs in config)

Usage:
    from sibyl.domains.nhl.contract_generator import generate_nhl_contracts

    # Async: uses market scanner
    contracts = await generate_nhl_contracts(client)

    # Sync wrapper for factory.py
    contracts = generate_nhl_contracts_sync(client)
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)


async def generate_nhl_contracts(
    client: KalshiClient,
    *,
    include_futures: bool = False,
) -> list[str]:
    """Scan Kalshi for active NHL game contracts.

    Args:
        client: Kalshi API client (live or demo).
        include_futures: If True, also include Stanley Cup / conference
            / division futures.  Default False (game-level only).

    Returns:
        List of contract ID strings the parser can handle.
    """
    from sibyl.domains.nhl.market_scanner import NHLMarketScanner
    from sibyl.domains.shared.binary_event_dedup import dedupe_binary_pairs

    scanner = NHLMarketScanner(client)

    try:
        summary = await scanner.scan(status="open")
    except Exception:
        logger.warning("NHL contract scan failed, returning empty list", exc_info=True)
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
        if ctype == "moneyline":
            contract_ids.append(result.ticker)
        elif include_futures and ctype in (
            "stanley_cup",
            "conference",
            "division",
        ):
            contract_ids.append(result.ticker)

    logger.info(
        "NHL scanner found %d game contracts (%d total parsed, %d->%d after binary-pair dedup)",
        len(contract_ids),
        summary.markets_parsed,
        pre_count,
        len(deduped),
    )
    return contract_ids


def generate_nhl_contracts_sync(
    client: KalshiClient,
    *,
    include_futures: bool = False,
) -> list[str]:
    """Synchronous wrapper for generate_nhl_contracts.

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
                    generate_nhl_contracts(
                        client,
                        include_futures=include_futures,
                    ),
                )
                return future.result(timeout=30)
        return loop.run_until_complete(
            generate_nhl_contracts(client, include_futures=include_futures)
        )
    except Exception:
        logger.warning(
            "NHL sync contract generation failed, returning empty list",
            exc_info=True,
        )
        return []
