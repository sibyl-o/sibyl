#!/usr/bin/env python3
"""Run paper trader for 3 cycles with DEBUG logging to diagnose zero trades."""

import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# Enable DEBUG on key modules
logging.basicConfig(
    level=logging.DEBUG,
    format="%(name)s:%(levelname)s: %(message)s",
    stream=sys.stdout,
)
# Only show DEBUG for the modules we care about
logging.getLogger().setLevel(logging.WARNING)
for mod in [
    "sibyl.trading.directional",
    "sibyl.execution.live_trader",
    "sibyl.execution.price_feed",
    "sibyl.domains.crypto.plugin",
    "sibyl.domains.crypto.model",
]:
    logging.getLogger(mod).setLevel(logging.DEBUG)


async def main() -> None:
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.loader import load_config

    config = load_config("configs/paper_crypto.toml")
    trader = create_live_trader(config, domain="crypto", strategy="directional", paper=True)

    print(f"\n{'=' * 70}")
    print(f"CONTRACT IDs: {len(trader._config.contract_ids)}")
    for c in trader._config.contract_ids[:6]:
        print(f"  {c}")
    if len(trader._config.contract_ids) > 6:
        print(f"  ... and {len(trader._config.contract_ids) - 6} more")
    print(f"{'=' * 70}\n")

    # Run 3 cycles manually
    trader._running = True
    for i in range(3):
        print(f"\n--- CYCLE {i + 1} ---")
        await trader._poll_cycle()
        stats = trader.stats
        print(
            f"  Stats: signals_generated={stats['signals_generated']}, "
            f"signals_approved={stats['signals_approved']}, "
            f"fills={stats['fill_count']}, "
            f"positions={stats['position_count']}"
        )

    trader._running = False
    print(f"\n{'=' * 70}")
    print("DONE — check DIAG lines above for signal kill points")


asyncio.run(main())
