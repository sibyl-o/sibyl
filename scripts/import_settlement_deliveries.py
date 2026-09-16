#!/usr/bin/env python3
"""Explicit offline legacy delivery mapping; preserves source bytes."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sibyl.learning.durable_settlement import DurableSettlementBus
from sibyl.learning.settlement_recovery import import_legacy_deliveries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument(
        "--mapping",
        type=Path,
        required=True,
        help="JSON object: one-based line -> [channel, stable target ID]",
    )
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--domain", action="append", required=True)
    args = parser.parse_args()
    mapping = {int(k): tuple(v) for k, v in json.loads(args.mapping.read_text()).items()}
    bus = DurableSettlementBus(args.journal, scope=args.scope, domains=args.domain)
    try:
        print(json.dumps(import_legacy_deliveries(bus, args.source, mapping)))
    finally:
        bus.stop()


if __name__ == "__main__":
    main()
