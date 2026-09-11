#!/usr/bin/env python3
# scripts/quarantine_festina_decision_prices.py
"""Flag the equities slate rows whose decision price is the PREVIOUS session's close.

WHY
---
``_DecisionPriceResolver`` (``cli/festina_cli.py``) records "the market price at
decision time" onto every equities slate row in ``alpha_event_ledger``. It was
recording the close from one session earlier: the slate anchor is UTC-midnight-of
-session and a vendor price bar is ET-midnight-of-session, so ``if bar_date >
anchor: continue`` read a session's own bar as belonging to the future and walked
back one session. PR #2164 (``c5b190df0``, merged 2026-09-11) fixed the resolver.

It deliberately did NOT touch the rows already written. ``alpha_event_ledger`` is
append-only and repairing a measurement column is an operator decision. This is
that decision, executed with the house mechanism: migration 052's ``quarantined``
flag, which excludes a row from every scoreboard read
(``AND NOT COALESCE(quarantined, FALSE)``) WITHOUT deleting it.

WHY FLAG RATHER THAN REWRITE — this is not a stylistic preference
----------------------------------------------------------------
A rewrite is not even well defined here. PR #2164's own measurement, sampling
1,200 of the 1,816 non-backtest rows against the price store:

    matches the decision session's close        26
    matches one or two sessions earlier      1,012
    matches none of the last six sessions      162

Two percent are already correct, and 26 + 1,012 != 1,200, so there is no uniform
"+1 session" patch to apply. The 162 are tickers whose parquets have since been
re-fetched or adjusted, so an exact per-row attribution is not recoverable at all.
A column that cannot be corrected row-by-row can still be honestly EXCLUDED.

SCOPE — what this touches, and what it deliberately does not
------------------------------------------------------------
Keyed on (domain, strategy, is_backtest, a decision price present, written before
the fix), measured on gmk 2026-09-11:

    strategy         domain     is_backtest   rows   with a price
    equities_slate   equities   false         1816           1816   <- THIS SCRIPT
    equities_slate   equities   true          6058           6046   <- left alone

The 6,058 backtest rows carry the SAME defect — the same resolver wrote them —
but every measurement read already filters ``COALESCE(is_backtest, FALSE) =
FALSE``, so they are outside measurement by construction and flagging them would
add no exclusion while destroying the is_backtest partition's own meaning.

``created_at``, not ``predicted_at``, is the clock. Contamination is a property of
the CODE THAT WROTE the row, and ``predicted_at`` on a backfilled slate can sit
years before the write. The bound is a write-time bound.

THE CUTOVER IS A DEPLOY FACT, NOT A MERGE FACT
----------------------------------------------
``FIX_MERGED_AT`` is the merge instant of ``c5b190df0``. That is the EARLIEST
instant a corrected row can exist, not the instant corrected rows started being
written — gmk deploys separately, and a festina run between the merge and the
deploy still writes a contaminated row. The script therefore reports, loudly, how
many non-backtest priced rows sit at/after the cutover and are being left alone.
If gmk deployed the fix later than the default, pass the DEPLOY instant:

    python scripts/quarantine_festina_decision_prices.py --cutover 2026-09-12T14:00:00Z

Getting this wrong in the other direction — a cutover AFTER the deploy — flags
correct rows out of measurement. Both directions are visible in the report and
both are reversible; neither is silent.

WHAT IT DOES NOT DO: no ``model_performance_series`` purge
----------------------------------------------------------
``scripts/quarantine_mlb_lookahead_rows.py`` purges the domain's series points
after flagging, because the MLB scoreboard had already built points out of the
contaminated rows. Measured on gmk 2026-09-11, all 1,816 rows in this population
have ``settled_at IS NULL`` (and ``record_only = TRUE``), and every scoreboard
read requires ``settled_at IS NOT NULL`` — so not one of them has ever entered a
scoreboard point. There is nothing to purge, and purging equities' 68 series rows
would destroy points this population did not produce. This quarantine is a
FORWARD guard: it stops these rows entering measurement if and when equities
settlements arrive.

``record_only = TRUE`` is NOT an existing exclusion to hide behind. Migration 054
defines it as "forecast-skill readers INCLUDE them; count / PnL / execution views
exclude them", and forecast skill is precisely what a contaminated
``market_price_cents`` corrupts. ``_LEDGER_SELECT`` carries no ``record_only``
clause at all.

OPERATIONAL
-----------
Idempotent. The predicate carries ``AND NOT COALESCE(quarantined, FALSE)``, so a
second pass flags zero. (062's note that "a row may legitimately be quarantined
more than once across repeated passes" is about that migration's quarantine
TABLE, which appends a row per reseed. Here the quarantine is a BOOLEAN on the
row itself, so the second pass is a no-op by construction, not by convention.)

One statement, no day-partition batching. ``quarantine_fabricated_ledger_prices``
batches by day because it rewrites ~1.03M rows and a single statement would hold
a long lock and burst WAL. 1,816 rows is three orders of magnitude smaller; one
transaction is both faster and atomic, which is the better property when the
alternative is a half-flagged population.

Reversible, and the rows stay readable throughout: nothing is deleted or moved,
``--restore`` clears exactly the rows THIS script flagged (matched on
``quarantine_reason``), and a row already quarantined for a different reason is
never re-stamped — its provenance belongs to the pass that wrote it.

Run on gmk (needs /etc/sibyl/env for PG):
    set -a; . /etc/sibyl/env; set +a
    .venv/bin/python scripts/quarantine_festina_decision_prices.py                # dry-run
    .venv/bin/python scripts/quarantine_festina_decision_prices.py --execute      # apply
    .venv/bin/python scripts/quarantine_festina_decision_prices.py --restore --execute
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from typing import Any

from sibyl.execution.equities_slate_ledger import (
    EQUITIES_SLATE_DOMAIN,
    EQUITIES_SLATE_STRATEGY,
)

logger = logging.getLogger("quarantine_festina_prices")

#: The (domain, strategy) pair the equities slate ledger writes. IMPORTED, never
#: re-spelled: a rename of either constant must break this predicate loudly at
#: import rather than silently selecting zero rows and reporting "nothing to do".
DOMAIN = EQUITIES_SLATE_DOMAIN
STRATEGY = EQUITIES_SLATE_STRATEGY

#: Stamped into ``quarantine_reason`` on every row this script flags, and the
#: ONLY key ``--restore`` matches on. Flag and restore read this same object, so
#: the two can never drift into an unreversible quarantine.
REASON = "decision_price=prior_session_close (festina resolver basis, PR #2164, migration 052)"

#: Merge instant of ``c5b190df0`` ("fix(festina): the decision price is the
#: PREVIOUS session's close on almost every row", 2026-09-11 08:41:56 -0400).
#: The EARLIEST instant a corrected row can exist — see the module docstring on
#: why the operator may need to pass a later, deploy-time ``--cutover``.
FIX_MERGED_AT = "2026-09-11T12:41:56+00:00"

# ── SQL ───────────────────────────────────────────────────────────────────────
# The population: a non-backtest equities slate row that carries a decision price
# and was written before the fix. A NULL price has no contaminated measurement to
# quarantine, so it is not in the population (and is reported separately).
_POPULATION = (
    "domain = %(domain)s "
    "AND strategy = %(strategy)s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND market_price_cents IS NOT NULL "
    "AND created_at < %(cutover)s"
)

_COUNT_TO_FLAG = (
    "SELECT count(*) AS n, min(created_at) AS first_row, max(created_at) AS last_row "
    f"FROM alpha_event_ledger WHERE {_POPULATION} "
    "AND NOT COALESCE(quarantined, FALSE)"
)

_COUNT_ALREADY_MINE = (
    f"SELECT count(*) AS n FROM alpha_event_ledger WHERE {_POPULATION} "
    "AND quarantine_reason = %(reason)s"
)

_COUNT_ALREADY_OTHER = (
    f"SELECT count(*) AS n FROM alpha_event_ledger WHERE {_POPULATION} "
    "AND COALESCE(quarantined, FALSE) "
    "AND quarantine_reason IS DISTINCT FROM %(reason)s"
)

#: Rows we are deliberately NOT flagging, each with its own reason. Reported so
#: an under-quarantine is visible rather than inferred from a silence.
_COUNT_PRESERVED_BACKTEST = (
    "SELECT count(*) AS n FROM alpha_event_ledger "
    "WHERE domain = %(domain)s AND strategy = %(strategy)s "
    "AND COALESCE(is_backtest, FALSE) = TRUE"
)

_COUNT_PRESERVED_AFTER_CUTOVER = (
    "SELECT count(*) AS n, max(created_at) AS last_row FROM alpha_event_ledger "
    "WHERE domain = %(domain)s AND strategy = %(strategy)s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND market_price_cents IS NOT NULL "
    "AND created_at >= %(cutover)s"
)

_COUNT_PRESERVED_NULL_PRICE = (
    "SELECT count(*) AS n FROM alpha_event_ledger "
    "WHERE domain = %(domain)s AND strategy = %(strategy)s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND market_price_cents IS NULL"
)

_FLAG = (
    "UPDATE alpha_event_ledger "
    "SET quarantined = TRUE, quarantine_reason = %(reason)s "
    f"WHERE {_POPULATION} "
    # Idempotency AND provenance safety in one clause: a second pass matches
    # nothing, and a row another pass already quarantined keeps ITS reason.
    "AND NOT COALESCE(quarantined, FALSE)"
)

_RESTORE = (
    "UPDATE alpha_event_ledger "
    "SET quarantined = FALSE, quarantine_reason = NULL "
    # Deliberately NOT scoped by the population predicate: restore must be able
    # to undo a pass run under a DIFFERENT --cutover, and the reason stamp is the
    # exact record of what this script flagged.
    "WHERE quarantine_reason = %(reason)s"
)

_COUNT_RESTORABLE = (
    "SELECT count(*) AS n FROM alpha_event_ledger WHERE quarantine_reason = %(reason)s"
)


def parse_cutover(text: str) -> datetime:
    """Parse an ISO-8601 cutover, REFUSING a naive one.

    A naive timestamp is the exact failure this whole quarantine exists to clean
    up: a wall-clock reading with no basis attached, silently resolved against
    whatever clock the reader happens to hold. ``created_at`` is ``timestamptz``,
    so a naive bound would be interpreted in the SERVER's TimeZone GUC — a value
    neither the operator nor this file states. Refuse, and say what to type.
    """
    raw = text.strip()
    # ``fromisoformat`` before 3.11 rejects a trailing Z; normalise it either way
    # so the documented `...Z` form in the docstring is actually accepted.
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(
            f"cutover {text!r} has no timezone offset. A naive instant has no basis — "
            "it would be read against the database's own TimeZone setting. "
            "Write it as e.g. '2026-09-11T12:41:56+00:00' or '2026-09-11T12:41:56Z'."
        )
    return parsed


def _params(cutover: datetime) -> dict[str, Any]:
    return {
        "domain": DOMAIN,
        "strategy": STRATEGY,
        "cutover": cutover,
        "reason": REASON,
    }


def _scalar(cur: Any, sql: str, params: dict[str, Any]) -> tuple[Any, ...]:
    cur.execute(sql, params)
    return tuple(cur.fetchone() or ())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--execute", action="store_true", help="apply (default: dry-run)")
    ap.add_argument(
        "--restore",
        action="store_true",
        help="UNFLAG the rows this script previously flagged (matched on quarantine_reason)",
    )
    ap.add_argument(
        "--cutover",
        default=FIX_MERGED_AT,
        help=(
            "ISO-8601 instant WITH an offset. Rows written before it are contaminated. "
            f"Default {FIX_MERGED_AT} = the merge of c5b190df0; pass the gmk DEPLOY "
            "instant if the fix went live later."
        ),
    )
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    try:
        cutover = parse_cutover(args.cutover)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2

    from sibyl.db import SibylDatabase

    # `SibylDatabase()` builds a config from dataclass DEFAULTS — including an
    # empty password — and fails only at connect time. `from_env()` is the
    # env-aware constructor.
    db = SibylDatabase.from_env()
    params = _params(cutover)

    if args.restore:
        with db.get_connection() as conn, conn.cursor() as cur:
            (n,) = _scalar(cur, _COUNT_RESTORABLE, params)
        logger.info("restore: %d row(s) carry this script's quarantine_reason", n)
        if not args.execute:
            logger.info("restore: DRY-RUN — pass --execute to apply")
            return 0
        if not n:
            logger.info("restore: nothing to do")
            return 0
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute(_RESTORE, params)
            restored = cur.rowcount or 0
        logger.info("restore: un-flagged %d row(s); they re-enter every scoreboard read", restored)
        return 0

    with db.get_connection() as conn, conn.cursor() as cur:
        to_flag, first_row, last_row = _scalar(cur, _COUNT_TO_FLAG, params)
        (already_mine,) = _scalar(cur, _COUNT_ALREADY_MINE, params)
        (already_other,) = _scalar(cur, _COUNT_ALREADY_OTHER, params)
        (n_backtest,) = _scalar(cur, _COUNT_PRESERVED_BACKTEST, params)
        after_cutover, after_last = _scalar(cur, _COUNT_PRESERVED_AFTER_CUTOVER, params)
        (n_null_price,) = _scalar(cur, _COUNT_PRESERVED_NULL_PRICE, params)

    logger.info("quarantine scan — domain=%s strategy=%s", DOMAIN, STRATEGY)
    logger.info("  cutover (created_at <): %s", cutover.isoformat())
    logger.info("  TO FLAG: %d  [%s .. %s]", to_flag, first_row, last_row)
    logger.info("  already flagged by this script (re-run no-op): %d", already_mine)
    logger.info("  already flagged for ANOTHER reason (left as-is): %d", already_other)
    logger.info("  DELIBERATELY PRESERVED:")
    logger.info("    is_backtest rows (already outside every measurement read): %d", n_backtest)
    logger.info("    non-backtest rows with NULL price (no measurement to void): %d", n_null_price)
    logger.info("    non-backtest priced rows at/after the cutover: %d", after_cutover)
    if after_cutover:
        # The one way this pass can silently under-quarantine: gmk deployed the
        # fix LATER than the cutover, so rows written in that gap are
        # contaminated and are being left in measurement. Say so out loud.
        logger.warning(
            "    ^ %d row(s) up to %s are assumed CORRECT because they were written "
            "at/after the cutover. If gmk deployed c5b190df0 after %s, they are NOT — "
            "re-run with --cutover set to the deploy instant.",
            after_cutover,
            after_last,
            cutover.isoformat(),
        )

    if not args.execute:
        logger.info("DRY-RUN — pass --execute to flag them")
        return 0

    if not to_flag:
        logger.info("nothing to do")
        return 0

    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_FLAG, params)
        flagged = cur.rowcount or 0
    logger.info("flagged %d row(s) quarantined (expected %d)", flagged, to_flag)
    logger.info(
        "No model_performance_series purge: every row in this population has "
        "settled_at IS NULL, and every scoreboard read requires settled_at IS NOT NULL, "
        "so none of them has ever produced a series point. This is a forward guard."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
