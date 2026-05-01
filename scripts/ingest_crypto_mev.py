#!/usr/bin/env python3
"""Pillar 5 daily ingest: crypto MEV + DEX flow → parquet.

Designed for the ``sibyl-ingest-crypto-mev`` systemd timer (daily).
Runs MEVDexFetcher.fetch() and persists the DataFrame to
``data/crypto/mev_dex.parquet``. Soft-fails on any fetcher error —
empty result writes nothing, daily run completes successfully.

Usage::

    python scripts/ingest_crypto_mev.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

logger = logging.getLogger("ingest_crypto_mev")

OUT_DIR = Path("data/crypto")
OUT_PATH = OUT_DIR / "mev_dex.parquet"


async def _run() -> int:
    from sibyl.domains.crypto.data.mev_dex_fetcher import MEVDexFetcher

    fetcher = MEVDexFetcher()
    try:
        df = await fetcher.fetch()
    finally:
        await fetcher.close()

    if df.empty:
        logger.warning("MEV/DEX fetch returned empty — skipping write")
        return 0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUT_PATH, index=False)
    logger.info("wrote %d MEV/DEX rows to %s", len(df), OUT_PATH)
    return len(df)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    n = asyncio.run(_run())
    print(f"mev_dex_rows={n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
