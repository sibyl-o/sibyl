#!/usr/bin/env python3
"""D0 dry-run: seed a synthetic opener book + read it back (Phase 3 / WS-D).

Writes one of the canonical synthetic scenarios (``btc_call`` / ``eth_call`` /
``spy_put``) into the canonical book via :class:`BookWriter`, then reads it back
through :class:`BookReader` to prove the seed → book round-trip a hedger depends
on. No broker, no pricing, NN off — this is the D0 "seed" leg of
seed → hedge → intent → book-update → Greeks. The hedge legs come later.

    uv run python scripts/seed_book.py --scenario btc_call
    uv run python scripts/seed_book.py --scenario spy_put --base-dir /tmp/sibyl-dx
"""

from __future__ import annotations

import argparse
import logging

logger = logging.getLogger("seed_book")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from sibyl.constants import IPC_BASE_DIR
    from sibyl.ipc.book_seed import CANONICAL_SCENARIOS, seed_book
    from sibyl.ipc.book_state import BookReader, BookWriter

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--scenario",
        choices=sorted(CANONICAL_SCENARIOS),
        default="btc_call",
        help="Which synthetic opener to seed.",
    )
    p.add_argument("--base-dir", default=IPC_BASE_DIR, help="IPC base dir for the canonical book.")
    p.add_argument(
        "--writer-id", default="book-seed", help="Writer id (one-writer guard); keep stable."
    )
    args = p.parse_args(argv)

    scenario = CANONICAL_SCENARIOS[args.scenario]()
    writer = BookWriter(writer_id=args.writer_id, base_dir=args.base_dir)
    written = seed_book(writer, scenario)
    logger.info(
        "seeded %s: sequence=%d, %d position(s), spots=%s — %s",
        scenario.name,
        written.sequence,
        len(written.positions),
        scenario.spot_by_underlying,
        scenario.note,
    )

    # Read it back the way a hedger would, and confirm parity.
    read = BookReader(base_dir=args.base_dir).read()
    if read is None:
        logger.error("read-back FAILED: canonical book is empty after seed")
        return 1
    if read.sequence != written.sequence or len(read.positions) != len(written.positions):
        logger.error(
            "read-back MISMATCH: wrote seq=%d/%d positions, read seq=%d/%d",
            written.sequence,
            len(written.positions),
            read.sequence,
            len(read.positions),
        )
        return 1
    for pos in read.positions:
        logger.info(
            "  leg %s qty=%d @ %d¢ x%d  group=%s  (%s %s strike=%d¢ exp=%s)",
            pos.instrument_id,
            pos.quantity,
            pos.avg_price_cents,
            pos.multiplier,
            pos.group_key,
            pos.kind,
            pos.option_type or "-",
            pos.strike_cents,
            pos.expiry or "-",
        )
    logger.info("D0 seed → book round-trip OK (hedger can now read this book)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
