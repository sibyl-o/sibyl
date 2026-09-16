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

That last sentence is load-bearing, so it carries its source rather than an
assumption (panel round 1, GLM F5 — the integration fixture proves the column is
client-suppliable, so "it is write time" needed proving, not asserting).
``AlphaEventLedger._INSERT_COLUMNS`` does NOT list ``created_at``, so the writer
never supplies it and the column takes its ``DEFAULT now()``
(``information_schema``, both gmk and the dev DB: ``created_at | timestamp with
time zone | NO | now()``). The record object's OWN ``created_at`` attribute is
mapped onto a different column — ``predicted_at = getattr(signal, "created_at",
None) or datetime.now(UTC)`` (``learning/alpha_event_ledger.py``). If a future
writer ever sets ``created_at`` explicitly, this bound stops being a write-time
bound and this script needs a different signal.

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
correct rows out of measurement. BOTH directions now warn, but they warn on
different evidence, and the difference matters (panel round 1: the original
sentence here claimed "neither is silent" when only the under-inclusive
direction had a warning at all):

* UNDER-inclusive (cutover earlier than the deploy): the script counts the
  non-backtest priced rows sitting at/after the cutover and warns that it is
  leaving them in measurement. Evidence from the data.
* OVER-inclusive (cutover later than the merge): the script warns whenever
  ``--cutover`` is later than ``FIX_MERGED_AT``, naming the
  ``[merge, cutover)`` window whose rows may have been written by the FIXED
  resolver and are being flagged anyway. Evidence from the arguments — the
  script cannot know the deploy instant, so it can only tell the operator which
  rows the choice put at risk.

Both are reversible with ``--restore``.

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

THAT MEASUREMENT DECAYS, so the script RE-TAKES IT rather than restating it.
``_COUNT_SETTLED_IN_POPULATION`` counts the settled rows in the population on
every FLAGGING run — ``--restore`` returns before the scan — and the report
prints the number; a non-zero count WARNs that the no-purge rationale above no
longer holds. This is the panel's highest-agreement
finding (round 1, four legs independently): the earlier version of this file
logged "every row in this population has settled_at IS NULL" unconditionally
after every ``--execute`` — a 2026-09-11 measurement presented as a live
guarantee, in a tool whose entire job is measurement integrity. This script is
hand-run, so the window between the measurement above and the run is open-ended.

``record_only = TRUE`` is NOT an existing exclusion to hide behind. Migration 054
defines it as "forecast-skill readers INCLUDE them; count / PnL / execution views
exclude them", and forecast skill is precisely what a contaminated
``market_price_cents`` corrupts. ``_LEDGER_SELECT`` carries no ``record_only``
clause at all.

OPERATIONAL
-----------
Idempotent. ``_COUNT_TO_FLAG`` and ``_FLAG`` each append ``AND NOT
COALESCE(quarantined, FALSE)`` to ``_POPULATION``, so a second pass flags zero.
The clause is not part of ``_POPULATION`` itself because each derived report
needs its OWN answer to "does an already-quarantined row belong in this
number?", and they do not agree: ``_COUNT_PRESERVED_AFTER_CUTOVER`` carries it
(a row another pass already excluded needs no "assumed correct" assumption),
while ``_COUNT_SETTLED_IN_POPULATION`` deliberately does not (a row flagged
today may still have produced a series point yesterday). Each carries the
reason at its own definition.

TWO mechanisms give idempotency, not one: the ``_FLAG`` guard clause, and the
``if not to_flag: return 0`` early return. Mutating either ALONE leaves the
property standing — the early return absorbs a guard-less ``_FLAG``, and the
guard absorbs a missing early return — so only removing BOTH turns the re-run
assertion in ``test_quarantine_excludes_from_scoreboard_and_restore_readmits``
(per-row ``xmin`` unchanged across a second ``--execute``) red. That is a
property of the hand-run mutation check; no single test in the suite removes
both. (062's note that "a row may legitimately be
quarantined more than once across repeated passes" is about that migration's
quarantine TABLE, which appends a row per reseed. Here the quarantine is a
BOOLEAN on the row itself, so the second pass is a no-op by construction, not by
convention.)

One statement, no day-partition batching. ``quarantine_fabricated_ledger_prices``
batches by day because it rewrites ~1.03M rows and a single statement would hold
a long lock and burst WAL. 1,816 rows is ~570x smaller — an earlier draft said
"three orders of magnitude", which overstates the ratio (panel round 6, GLM); one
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
#: within one version of this file the two cannot drift.
#:
#: PERMANENT ON-DISK KEY — NEVER EDIT IT. The "cannot drift" property holds per
#: invocation, not across commits: edit this string after a flag run and the
#: stamped rows become invisible to ``--restore``, which then reports "nothing to
#: do" and leaves them excluded (panel round 1, GLM F6 / Kimi Q3 — the one
#: unrecoverable-by-script path the script can create). A ``--reason`` override
#: was DECLINED as the fix: it would let one operator clear another pass's
#: quarantine, which is exactly what reason-scoping exists to prevent. Instead
#: the script LOGS this string verbatim on every run that reaches the database
#: (a refused ``--cutover`` returns at exit 2 before the log line), so the
#: operating record always carries the key a manual recovery would need.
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
    "AND created_at >= %(cutover)s "
    # A post-cutover row that some OTHER pass already quarantined is not being
    # "assumed correct" by this one — it is already out of measurement. Counting
    # it would inflate the under-quarantine warning with rows that need no
    # assumption at all (panel round 1, Kimi F4).
    "AND NOT COALESCE(quarantined, FALSE)"
)

#: The no-purge rationale, re-taken as a live fact instead of quoted from a
#: 2026-09-11 measurement. Deliberately NOT gated on ``quarantined``: a row this
#: or another pass already flagged could still have produced a series point
#: BEFORE it was flagged, which is precisely the case the operator must see.
_COUNT_SETTLED_IN_POPULATION = (
    f"SELECT count(*) AS n FROM alpha_event_ledger WHERE {_POPULATION} AND settled_at IS NOT NULL"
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


#: ``FIX_MERGED_AT`` as an instant, for the over-inclusive warning. Parsed
#: through the same function the operator's input goes through, so the default
#: can never be a form ``parse_cutover`` would refuse.
_MERGE_INSTANT = parse_cutover(FIX_MERGED_AT)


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

    # The reason stamp is a permanent on-disk key and the ONLY thing --restore
    # matches on. Log it verbatim on every run so the operating record carries
    # what a manual recovery would need even if this constant is later edited.
    logger.info("reason stamp: %s", REASON)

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
        if restored != n:
            logger.warning(
                "restore: scan counted %d row(s) but %d were un-flagged — the set changed "
                "between the scan and the write (another pass, or a manual edit?).",
                n,
                restored,
            )
        logger.info(
            "restore: un-flagged %d row(s); they re-enter every scoreboard read "
            "for which they are otherwise eligible (`_LEDGER_SELECT` still requires "
            "settled_at IS NOT NULL).",
            restored,
        )
        return 0

    with db.get_connection() as conn, conn.cursor() as cur:
        to_flag, first_row, last_row = _scalar(cur, _COUNT_TO_FLAG, params)
        (already_mine,) = _scalar(cur, _COUNT_ALREADY_MINE, params)
        (already_other,) = _scalar(cur, _COUNT_ALREADY_OTHER, params)
        (n_backtest,) = _scalar(cur, _COUNT_PRESERVED_BACKTEST, params)
        after_cutover, after_last = _scalar(cur, _COUNT_PRESERVED_AFTER_CUTOVER, params)
        (n_null_price,) = _scalar(cur, _COUNT_PRESERVED_NULL_PRICE, params)
        (n_settled,) = _scalar(cur, _COUNT_SETTLED_IN_POPULATION, params)

    logger.info("quarantine scan — domain=%s strategy=%s", DOMAIN, STRATEGY)
    logger.info("  cutover (created_at <): %s", cutover.isoformat())
    logger.info("  TO FLAG: %d  [%s .. %s]", to_flag, first_row, last_row)
    logger.info("  already flagged by this script (re-run no-op): %d", already_mine)
    logger.info("  already flagged for ANOTHER reason (left as-is): %d", already_other)
    logger.info("  DELIBERATELY PRESERVED:")
    logger.info("    is_backtest rows (already outside every measurement read): %d", n_backtest)
    logger.info("    non-backtest rows with NULL price (no measurement to void): %d", n_null_price)
    logger.info("    non-backtest priced rows at/after the cutover: %d", after_cutover)
    logger.info("  settled rows in this population (series points may exist): %d", n_settled)
    if after_cutover:
        # UNDER-inclusive direction: gmk deployed the fix LATER than the cutover,
        # so rows written in that gap are contaminated and are being left in
        # measurement. Say so out loud.
        logger.warning(
            "    ^ %d row(s) up to %s are assumed CORRECT because they were written "
            "at/after the cutover. If gmk deployed c5b190df0 after %s, they are NOT — "
            "re-run with --cutover set to the deploy instant.",
            after_cutover,
            after_last,
            cutover.isoformat(),
        )
    if cutover > _MERGE_INSTANT:
        # OVER-inclusive direction, which had NO signal at all before panel round
        # 1. The script cannot know the deploy instant, so it cannot say these
        # rows are wrong — only which rows the operator's choice put at risk.
        logger.warning(
            "    cutover %s is LATER than the merge of c5b190df0 (%s). Any row written "
            "in that window by the FIXED resolver is being flagged anyway. Confirm the "
            "gmk deploy instant; --restore --execute undoes the whole pass.",
            cutover.isoformat(),
            _MERGE_INSTANT.isoformat(),
        )
    if n_settled:
        # The no-purge rationale in the module docstring rests on this being 0.
        # Re-measured every run precisely because it is a decaying fact.
        logger.warning(
            "    %d row(s) in this population are SETTLED. The module docstring's "
            "no-purge rationale (nothing here ever produced a scoreboard point) no "
            "longer holds: flagging removes them from future reads but leaves any "
            "model_performance_series point already built from them. Decide on a purge "
            "— see scripts/quarantine_mlb_lookahead_rows.py, which does one.",
            n_settled,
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
    if flagged != to_flag:
        # The entire approval model is "the operator reads a count, then runs the
        # write". Before panel round 1 a divergence was printed at INFO and
        # checked by nobody — the operator approved one set and a different one
        # was written, silently. The scan and the write are deliberately NOT one
        # transaction: the real flow is two invocations minutes apart, so no
        # transaction can span the gap that matters. Detection is the honest fix.
        logger.warning(
            "MISMATCH: the scan counted %d row(s) but %d were flagged. The population "
            "changed between the scan and the write. Re-run the dry-run and reconcile "
            "before treating this pass as the approved one.",
            to_flag,
            flagged,
        )
    if n_settled:
        # `n_settled` counts SETTLED ROWS IN THE POPULATION as of the pre-write
        # scan — it is not gated on `quarantined` and not restricted to the rows
        # THIS pass flagged, so it can include rows another pass already
        # excluded. Calling them "flagged row(s)" overstated what was measured
        # (panel round 2: Grok, GLM F2, DeepSeek — three legs).
        logger.warning(
            "model_performance_series: %d settled row(s) in this population (as counted by "
            "the pre-write scan, whoever flagged them) — points built from them BEFORE this "
            "pass survive it. Quarantine is a forward guard on the reads, not a retraction "
            "of what they already produced.",
            n_settled,
        )
    else:
        logger.info(
            "No model_performance_series purge: this run measured %d settled row(s) in "
            "the population, and every scoreboard read requires settled_at IS NOT NULL, "
            "so none of them has produced a series point. This is a forward guard.",
            n_settled,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
