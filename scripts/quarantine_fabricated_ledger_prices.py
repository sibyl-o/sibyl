#!/usr/bin/env python3
# scripts/quarantine_fabricated_ledger_prices.py
"""Retire the fabricated 50c sentinel from `alpha_event_ledger.market_price_cents`.

WHY
---
Two synthesizers record a row for a bracket the trader never evaluated against a
quote — the ADR-023 P1b full-ladder pass and the Phase-1 ShadowForecaster.
`Signal.price_cents` is a non-optional int, so both had to put *something* there
and both used 50. That 50 reached the ledger, where it is indistinguishable from
a bracket the market genuinely quotes at even money.

`_market_rps_for_event` disqualifies an event when any bracket sits at exactly
50, so the fabricated value silently disqualified real events from market-
relative scoring — and `monitoring/scoreboard.py` treats a NULL price as
market-INELIGIBLE, which is the honest encoding. A fix landed 2026-07-31 that
writes NULL for new rows. This script retires the historical mass that predates
it.

SCOPE — why this is not "NULL every 50"
---------------------------------------
50c is a legitimate market price, so a blanket update would destroy real data.
Measured on production 2026-08-01:

    strategy             rows      at 50c    pct
    crypto_full_ladder   737,248   690,188   93.62%   <- synthesizer
    shadow_forecaster    395,696   348,636   88.11%   <- synthesizer
    signal_ensemble       13,222       371    2.81%   <- real quotes
    directional (crypto)  10,633        82    0.77%   <- real quotes
    directional (weather)  2,603        28    1.08%   <- real quotes

The two synthesizers sit at 88-94% exactly-50: that is a constant, not a market.
Every strategy that actually quoted sits at 0-2.8%, which is a plausible base
rate for even-money contracts. So the quarantine is keyed on STRATEGY, not on the
value alone, and touches ~1,038,824 rows without disturbing a single genuinely-
quoted one.

DIRECTION OF ERROR
------------------
Removing a fabricated market can only *reduce* apparent edge, never inflate it: a
constant-50c "market" is maximally naive, so any calibrated model shows fabricated
skill against it. That is the safe direction for a promotion gate, and mirrors the
settlement reconciler's existing rule that quarantine may only make a model look
worse.

OPERATIONAL
-----------
Writes a snapshot of (prediction_id, market_price_cents) for every affected row
BEFORE touching anything, so the change is reversible. Batches by day partition
rather than one transaction over ~1M rows — a single statement would hold a long
lock and burst WAL on a database other operators may be using.

Idempotent: only rows still holding the sentinel are updated, so a re-run after a
partial failure resumes cleanly.

    python scripts/quarantine_fabricated_ledger_prices.py --dry-run
    python scripts/quarantine_fabricated_ledger_prices.py --apply
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("quarantine")

#: Strategies that synthesize a row for a bracket no quote was fetched for. Both
#: put a 50 in `price_cents` because the field is non-optional. Any OTHER
#: strategy's 50 is a real quote and must not be touched.
SENTINEL_STRATEGIES = ("crypto_full_ladder", "shadow_forecaster")

#: The value both synthesizers used. Defined in
#: `live_trader._CRYPTO_LADDER_UNKNOWN_PRICE_CENTS`.
SENTINEL_VALUE = 50

#: HARD TIME BOUND — this script must never touch a row recorded after the
#: full-ladder quote recovery shipped. Before that change both synthesizers were
#: structurally incapable of holding a real quote (no quote client at all), which
#: is what makes a strategy-keyed predicate exact rather than merely
#: distributional. AFTER it, `crypto_full_ladder` records the REAL two-sided
#: Kalshi touch — so a genuine 50c quote from that strategy is now possible, and
#: re-running this script unbounded would destroy exactly the data the recovery
#: exists to create. A one-time historical cleanup must not silently become a
#: destructive tool for new rows.
QUOTE_RECOVERY_CUTOVER = "2026-08-02"

_SELECT_AFFECTED = """
SELECT prediction_id, market_price_cents, created_at
FROM alpha_event_ledger
WHERE strategy = ANY(%(strategies)s)
  AND market_price_cents = %(sentinel)s
  AND created_at < %(cutover)s::date
ORDER BY created_at
"""

_COUNT_BY_DAY = """
SELECT created_at::date AS day, count(*) AS n
FROM alpha_event_ledger
WHERE strategy = ANY(%(strategies)s)
  AND market_price_cents = %(sentinel)s
  AND created_at < %(cutover)s::date
GROUP BY 1 ORDER BY 1
"""

_UPDATE_DAY = """
UPDATE alpha_event_ledger
SET market_price_cents = NULL
WHERE strategy = ANY(%(strategies)s)
  AND market_price_cents = %(sentinel)s
  AND created_at < %(cutover)s::date
  AND created_at::date = %(day)s
"""

#: Rows whose 50 we are deliberately NOT touching, for the report.
_COUNT_PRESERVED = """
SELECT strategy, domain, count(*) AS n
FROM alpha_event_ledger
WHERE strategy <> ALL(%(strategies)s)
  AND market_price_cents = %(sentinel)s
  AND created_at < %(cutover)s::date
GROUP BY 1, 2 ORDER BY 3 DESC
"""


def _params() -> dict:
    return {
        "strategies": list(SENTINEL_STRATEGIES),
        "sentinel": SENTINEL_VALUE,
        "cutover": QUOTE_RECOVERY_CUTOVER,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    mode.add_argument("--apply", action="store_true", help="perform the quarantine")
    ap.add_argument(
        "--snapshot",
        default="data/ledger_price_quarantine_snapshot.jsonl",
        help="where to write the pre-change snapshot (required for --apply)",
    )
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from sibyl.db import SibylDatabase

    # `SibylDatabase()` builds a config from dataclass DEFAULTS — including an
    # empty password — and fails only at connect time with "no password
    # supplied". `from_env()` is the env-aware constructor.
    db = SibylDatabase.from_env()

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(_COUNT_BY_DAY, _params())
        by_day = cur.fetchall()
        total = sum(int(r[1]) for r in by_day)

        cur.execute(_COUNT_PRESERVED, _params())
        preserved = cur.fetchall()

    logger.info(
        "Affected rows (strategy in %s, price = %d): %d",
        SENTINEL_STRATEGIES,
        SENTINEL_VALUE,
        total,
    )
    logger.info("Spread over %d day partitions", len(by_day))
    for day, n in by_day:
        logger.info("    %s  %8d", day, n)

    preserved_total = sum(int(r[2]) for r in preserved)
    logger.info(
        "DELIBERATELY PRESERVED — genuine 50c quotes from other strategies: %d",
        preserved_total,
    )
    for strat, domain, n in preserved:
        logger.info("    %-20s %-10s %6d", strat, domain, n)

    if args.dry_run:
        logger.info("dry-run: nothing written")
        return 0

    if total == 0:
        logger.info("nothing to do")
        return 0

    snap = Path(args.snapshot)
    snap.parent.mkdir(parents=True, exist_ok=True)
    if snap.exists():
        logger.error(
            "snapshot %s already exists — refusing to overwrite a prior reversal record",
            snap,
        )
        return 2

    # Snapshot BEFORE mutating. Written and flushed to disk before the first
    # UPDATE so a crash mid-run still leaves the change reversible.
    written = 0
    with db.get_connection() as conn, conn.cursor() as cur, snap.open("w") as fh:
        cur.execute(_SELECT_AFFECTED, _params())
        for pid, price, created in cur:
            fh.write(
                json.dumps(
                    {
                        "prediction_id": str(pid),
                        "market_price_cents": price,
                        "created_at": created.isoformat(),
                    }
                )
                + "\n"
            )
            written += 1
        fh.flush()
    logger.info("snapshot written: %d rows -> %s", written, snap)
    if written != total:
        logger.error("snapshot count %d != expected %d — aborting before any write", written, total)
        return 3

    # One transaction PER DAY PARTITION, not one over ~1M rows: a single
    # statement would hold a long lock and burst WAL on a database other
    # operators may be using. `transaction()` commits on success, rolls back on
    # error, so a mid-run failure leaves earlier days done and the rest
    # untouched — and the re-run resumes cleanly because the predicate only
    # matches rows still holding the sentinel.
    updated = 0
    for day, expected in by_day:
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute(_UPDATE_DAY, {**_params(), "day": day})
            n = cur.rowcount
        updated += n
        logger.info("  %s  quarantined %d (expected %d)", day, n, expected)

    logger.info("DONE — quarantined %d rows at %s", updated, datetime.now(UTC).isoformat())
    logger.info(
        "M2/M4 denominators change: market-relative metrics recomputed after this "
        "will cover fewer events. This is pre-registration-sensitive and should be "
        "recorded as a metric-version bump, not treated as a silent correction."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
