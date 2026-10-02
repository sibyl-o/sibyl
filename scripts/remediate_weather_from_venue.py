#!/usr/bin/env python3
"""Make the weather scoring population agree with the venue that settled it.

The weather ledger recorded the OPPOSITE of Kalshi's determination on thousands of
settled rows. The cause is established and measured in #2284 / PR #2289: the ticker
letter never encoded direction. ``B76.5`` is the INTERVAL [76,77], not "below 76.5", and
``T`` is ``greater`` or ``less`` depending on its position in the event's ladder. The old
reading agreed with the venue 48.0% of the time.

WHAT EVIDENCE IS ALLOWED TO CORRECT A ROW
------------------------------------------
Only a determination that is USABLE in the sense ``VenueDetermination.is_usable`` already
defines, replicated here as SQL because this reads the table directly:

    fetch_error IS NULL             the fetch itself succeeded
    attachment = 'confirmed'        the venue echoed back BYTE-IDENTICALLY the ticker we
                                    asked with -- a response about a differently-spelled
                                    market is a genuine record of the WRONG market
    venue_result non-empty          the venue said SOMETHING about this market

Reading that answer as a verdict is a SEPARATE predicate, `_BINARY_VERDICT`, applied only
where a verdict is consumed. Listing `venue_result IN ('yes','no')` here as part of
usability is the exact folding this script already had to undo -- see `_USABLE`.

The attachment condition is not defensive padding. ADR-031 §1.0 names it explicitly:
"Attachment, not just fields -- `get_settlement(contract.ticker)` captures the venue's
genuine record for the wrong market. The join key is part of the claim." An earlier
revision of this script joined on ``requested_ticker`` alone and would have copied a
correctly-fetched answer about a different contract into the ledger and stamped it
``venue_determination``. External review constructed exactly that. It did not fire only
because the captured data happened to be clean (0 misattached, 0 fetch errors, 0 non-200
of 1,885 captures) -- which is luck, not a guarantee, and not something the next run can
rely on.

CONTRADICTORY CAPTURES ARE REFUSED, NOT RESOLVED BY TIMESTAMP
--------------------------------------------------------------
If a ticker has two usable captures disagreeing on the verdict, taking the newest is a
silent resolution of contradictory evidence. Kalshi does correct settlements, so a flip
may be legitimate -- but it may equally be a capture defect, and the two are
indistinguishable from the ledger. Such tickers are EXCLUDED from correction and reported
under their own heading for an operator to resolve.

WHAT MAY BE QUARANTINED
------------------------
Only rows the venue itself has disclaimed: some capture of that ticker came back ``404``
from BOTH the live endpoint and the archive (the capture asks the archive after a live
404; a 404 row at the live URL predates that and proves nothing), and no usable
determination exists now. Not "the latest lookup" -- ``_PROVEN_GONE_SQL``
does not order the captures, so a 404 followed by a timeout matches too. And not a
permanent fact: a 404 can be followed by a finalized answer, which is why the
un-quarantine path exists. It is the venue's own statement rather than our inference.
"We hold no capture" is NOT that proof -- it is evidence that nobody asked. An earlier
revision made that mistake and quarantined 2,447 rows on it; probing 40 of the 602
affected contracts found 31 still finalized and fetchable (August 20/20, July 11/20).
Roughly 60% of what was excluded from scoring was recoverable at the time it was excluded.

``--capture-missing`` therefore exists: ask the venue about the uncaptured settled
contracts — excluding the ones neither endpoint returned (an archive 404) — record what
comes back, and let the evidence decide. A ticker with only a live-only 404 on record is
asked again, and now reaches the archive. Running it is the operator's decision (the
archive/backfill policy, ADR-031 Erratum 2026-09-30, #2420).

A row is also UN-quarantined once the venue's answer is a
usable BINARY verdict, uncontradicted by another capture, over a settled non-backtest row
quarantined under a reason this script owns -- so a transient failure cannot become a
permanent exclusion. A usable but non-binary answer (`void`, `pending`) does not release.

Usage::

    python scripts/remediate_weather_from_venue.py                   # dry run
    python scripts/remediate_weather_from_venue.py --capture-missing # ask the venue first
    python scripts/remediate_weather_from_venue.py --apply
    python scripts/remediate_weather_from_venue.py --quarantine-proven-gone --apply

Exit codes::

    0  ran; nothing left to correct and no contradiction needs a human. NOT "the ledger
       agrees with every usable determination": a usable, binary capture the venue has not
       FINALIZED is counted under `not_finalized:` and skipped, so a real disagreement can
       sit behind an exit 0 until the venue settles it. Re-run after it does. A market
       under the venue's OUTCOME REVIEW (#2394) is held the same way, named in the report
       ("UNDER OUTCOME REVIEW, held"), until a later usable finalized capture.
    2  ran; found rows to correct, or contradictory captures needing resolution
    1  BROKEN -- could not measure
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from sibyl.reality.kalshi_determination import ARCHIVE_URL_PREFIX

DOMAIN = "weather"

# USABLE = the capture can serve as evidence about the requested market. This mirrors
# `VenueDetermination.is_usable` EXACTLY -- `fetch_error is None and attachment ==
# 'confirmed' and bool(venue_result)` -- and the NOT EXISTS in
# `determination_store._UNCAPTURED_SETTLED`.
#
# An earlier revision wrote `venue_result IN ('yes','no')` here and CLAIMED the three
# were identical. They were not: `is_usable` takes any non-empty string, and its docstring
# says so explicitly -- "deliberately does NOT decide whether the result string is
# meaningful; that reading belongs to the check". Folding the verdict reading into the
# usability predicate meant a `'void'` or `'pending'` capture was captured per the store
# and uncaptured per this script: re-fetched forever by `--capture-missing`, and
# simultaneously uncorrectable AND unquarantinable. Silent limbo.
#
# The verdict reading now lives in `_BINARY_VERDICT`, applied only where a verdict is
# actually consumed.
_USABLE = """
    d.fetch_error IS NULL
    AND d.attachment = 'confirmed'
    AND d.venue_result IS NOT NULL
    AND d.venue_result <> ''
"""

# The venue's verdict is final. A copy of `determination_store._FINALIZED_SQL`, pinned
# equal by a test: this script builds its SQL at import, before `sibyl` is importable.
# `main()`'s correction gate already refuses anything not finalized; the backfill below
# must therefore keep asking about a contract until it IS finalized, or the gate strands
# it (#2325: 61 rows behind 18 `determined`-only captures).
_FINALIZED = "lower(d.venue_status) = 'finalized'"

# A usable capture whose result is a verdict we can score. Case-folded: PostgreSQL `IN`
# is case-sensitive, so a venue that ever answered `'YES'` would be invisible.
_BINARY_VERDICT = "lower(d.venue_result) IN ('yes','no')"

# A market under the venue's OUTCOME REVIEW (#2394; Rule 7.1(a): settlement occurs on the
# Outcome Review Committee's determination): a confirmed, error-free capture at `disputed`
# or `amended` that no LATER confirmed, error-free, USABLE `finalized` capture answers. The
# same chronology as `determination_store` (its `_REVIEW_ROW_SQL` / `_FINAL_ROW_SQL`,
# aliased), copied for the reason `_FINALIZED` is and pinned equal by the same test. Such a
# ticker is neither corrected nor released: a review capture with an empty result drops out
# of `_USABLE`, so without this the newest USABLE capture would be the pre-review verdict.
#
# The releasing capture must carry a RESULT (#2394 round 2 H1). A later finalized '' is the
# committee saying nothing a row can be checked against (the store reads it unreadable);
# released by it, `--apply` wrote the pre-review YES and the release freed it. A later
# finalized 'scalar' does release, and `_CONTRADICTORY_EXISTS` then holds a pre-review
# yes/no beside it, so neither is written. Scoped to the ledger row's domain.
_REVIEW_ROW = (
    "(r.fetch_error IS NULL AND r.attachment = 'confirmed' "
    "AND lower(r.venue_status) IN ('disputed', 'amended'))"
)
_FINAL_ROW = (
    "(f.fetch_error IS NULL AND f.attachment = 'confirmed' AND lower(f.venue_status) = 'finalized')"
)
_UNDER_REVIEW_EXISTS = f"""
        SELECT 1 FROM venue_determination r
        WHERE r.requested_ticker = l.contract_id AND r.domain = l.domain AND {_REVIEW_ROW}
          AND NOT EXISTS (
            SELECT 1 FROM venue_determination f
            WHERE f.requested_ticker = r.requested_ticker AND f.domain = r.domain
              AND {_FINAL_ROW}
              AND f.venue_result IS NOT NULL AND f.venue_result <> ''
              AND f.fetched_at > r.fetched_at
          )
"""

# Standalone form, for the report: the settled tickers the review exclusion holds back.
_UNDER_REVIEW_SQL = f"""
    SELECT DISTINCT l.contract_id
    FROM alpha_event_ledger l
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND EXISTS ({_UNDER_REVIEW_EXISTS})
"""

# Reason strings this script has EVER written. Un-quarantine must recognise all of them,
# and must never touch a quarantine some other process owns (notably
# `weather_settle:iem_delta_gt_3f`, 166 rows).
_OWNED_REASON_PREFIXES = (
    "weather geometry unverifiable",  # written by the first revision, now restated
    "weather: venue returned HTTP 404",  # written by this revision
)

# A ticker whose USABLE captures disagree with each other. Excluded from correction, and
# from release: there is evidence, but no verdict.
#
# Written ONCE and interpolated, because the queries that ask this question must answer it
# identically. The release query declines these rows deliberately; the stuck invariant
# must decline exactly the same ones or it reports BROKEN over a row the script correctly
# refused to touch (the #2291 round-2 defect, from two hand-copies).
#
# The standalone form below asks a STRICTER question than the correlated one -- it adds an
# actionable-ledger-row requirement -- so this is the shared PREDICATE, not a shared query.
#
# `lower()` because the venue has answered both `yes` and `YES`, and two spellings of one
# verdict are not a disagreement -- `_BINARY_VERDICT` case-folds for the same reason. A
# retry that re-captures the same answer is the ORDINARY case, so `count(*) > 1` here
# would make every re-fetched ticker permanently contradictory.
_CONTRADICTORY_HAVING = "HAVING count(DISTINCT lower(d.venue_result)) > 1"

# Correlated form, for a ledger row already in scope.
_CONTRADICTORY_EXISTS = f"""
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s AND {_USABLE}
        GROUP BY d.requested_ticker
        {_CONTRADICTORY_HAVING}
"""

# Standalone form, for the report and the exit code.
#
# Scoped to tickers that HAVE a row this script could act on. `venue_determination` is
# append-only (ADR-031 §1.0), so without this join a contradictory pair whose ledger row
# was later purged pins the exit code at 2 for that database forever -- an un-actionable
# contradiction, since there is nothing left to correct.
_CONTRADICTORY_SQL = f"""
    SELECT d.requested_ticker
    FROM venue_determination d
    WHERE d.domain = %s AND {_USABLE}
      AND EXISTS (
        SELECT 1 FROM alpha_event_ledger l
        WHERE l.contract_id = d.requested_ticker AND l.domain = %s
          AND l.settled_at IS NOT NULL
          AND NOT COALESCE(l.is_backtest, FALSE)
      )
    GROUP BY d.requested_ticker
    {_CONTRADICTORY_HAVING}
"""

# One usable determination per ticker, newest first.
#
# This SQL does NOT exclude contradictory tickers -- `DISTINCT ON` picks a winner for
# every ticker, and `main()` skips the contradictory ones afterwards against
# `_CONTRADICTORY_SQL`. Delete that Python `continue` and taking the newest silently
# resolves disputed evidence. What the exclusion makes safe is the VERDICT: among
# non-contradictory captures every usable binary result is the same, so which row wins
# does not matter. It does NOT make `venue_status` order-insensitive -- the winner's
# status is what the finalized gate in `main()` reads.
_LEDGER_VS_VENUE_SQL = f"""
    WITH usable AS (
      SELECT DISTINCT ON (d.requested_ticker)
             d.requested_ticker, d.venue_result, d.venue_status
      FROM venue_determination d
      WHERE d.domain = %s AND {_USABLE} AND {_BINARY_VERDICT}
      ORDER BY d.requested_ticker, d.fetched_at DESC
    )
    SELECT l.prediction_id, l.contract_id, l.outcome, l.quarantined,
           u.venue_result, u.venue_status
    FROM alpha_event_ledger l
    LEFT JOIN usable u ON u.requested_ticker = l.contract_id
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND NOT EXISTS ({_UNDER_REVIEW_EXISTS})
    ORDER BY l.contract_id
"""

# A 404 counts as "the venue returns this market nowhere" only when it came from the
# ARCHIVE. Since the capture asks the archive after a live 404, a 404 row at the archive's
# URL means BOTH endpoints answered 404 at capture time. A 404 row at the LIVE URL was
# written before that fallback existed (the live endpoint only: the 143 tickers the
# 2026-09-18 run captured are all such rows) and proves nothing about the archive, which
# may hold the market. Such a ticker is not proven gone, and is still asked about. The
# prefix is the constant that builds the archive URL, never retyped; kalshi_determination
# refuses (a raise at import) a prefix holding a LIKE wildcard or a quote, so it matches
# literally. Once an archive-404 row exists, the ticker is excluded from --capture-missing
# for good: only an operator action (a later usable capture, or a new policy) changes that.
_ANSWERED_404_NOWHERE = f"d.http_status = 404 AND d.source_url LIKE '{ARCHIVE_URL_PREFIX}%%'"

# Settled contracts with no usable FINALIZED determination — the set to ASK about.
_UNCAPTURED_SQL = f"""
    SELECT DISTINCT l.contract_id
    FROM alpha_event_ledger l
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND NOT EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s AND {_USABLE}
          AND {_FINALIZED}
      )
      AND NOT EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s
          AND {_ANSWERED_404_NOWHERE}
      )
    ORDER BY l.contract_id
"""

# PROVEN gone: neither the live endpoint nor the archive returned it. Absence of a
# capture is not this, and neither is a live-only 404.
_PROVEN_GONE_SQL = f"""
    SELECT l.prediction_id
    FROM alpha_event_ledger l
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND NOT COALESCE(l.quarantined, FALSE)
      AND EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s
          AND {_ANSWERED_404_NOWHERE}
      )
      AND NOT EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s AND {_USABLE}
      )
"""

# WHICH ROWS THIS SCRIPT MAY RELEASE. Bind order: (DOMAIN, owned_like_0, owned_like_1,
# DOMAIN, DOMAIN).
#
# A transient failure must not become a permanent exclusion, so the DECIDING evidence is
# DATA (a usable determination exists); the reason TEXT only gates ownership, and never
# decides whether a row is releasable. The previous revision matched `LIKE 'weather
# geometry unverifiable%'` while writing a NEW reason mentioning 404 -- and then restated
# 751 rows TO that new string, making them permanently invisible to their own reverse
# path. That is exactly the defect this script was rewritten to fix, recreated one layer
# down: quarantine keyed on `http_status = 404`, un-quarantine keyed on prose. The 1,696
# rows recovered in the previous run were rescued only because that list was computed
# BEFORE the restate pass ran -- an ordering accident, not a design.
#
# The reason is still consulted, but only to stay out of another process's lane: this
# lifts quarantines THIS script owns and never `weather_settle:iem_delta_gt_3f`.
#
# Contradictory tickers are excluded: a row whose captures disagree has usable evidence
# but no settled verdict, so lifting it would return an UNVERIFIED outcome to scoring
# while the correction loop rightly refuses to touch it.
#
# One fragment, two queries, because "stuck" is DEFINED as "this predicate still selects
# the row after the writes committed". Round 2 shipped these as two hand-copies and they
# drifted: `_STUCK_INVARIANT_SQL` was missing `settled_at IS NOT NULL` and `is_backtest`,
# so an unsettled or backtest row quarantined under an owned reason was counted stuck and
# was structurally unreleasable -- BROKEN (exit 1) on every later run, unclearable.
#
# A comment saying "these must match" is what failed. Sharing the text makes drift INSIDE
# this fragment unwritable -- either query can still add a predicate of its own, so that is
# a narrower guarantee than "they cannot diverge", but it is the part that actually broke.
_RELEASE_WHERE = f"""
      l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND COALESCE(l.quarantined, FALSE)
      AND (l.quarantine_reason LIKE %s OR l.quarantine_reason LIKE %s)
      AND EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s
          AND {_USABLE} AND {_BINARY_VERDICT}
      )
      AND NOT EXISTS ({_CONTRADICTORY_EXISTS})
      AND NOT EXISTS ({_UNDER_REVIEW_EXISTS})
"""

_UNQUARANTINE_SQL = f"""
    SELECT l.prediction_id
    FROM alpha_event_ledger l
    WHERE {_RELEASE_WHERE}
"""

# After --apply, this MUST return zero: the same predicate, re-read after the commit.
#
# It is NOT the release SELECT run twice. That list is computed before `db.transaction()`
# and this count after it, so the check spans the write and the gap around it: a skipped
# id, an UPDATE that did not land, a trigger that re-quarantined, or a capture that
# arrived mid-run. In a quiescent database it is guaranteed to pass -- that is what a
# tripwire is -- and under a live capture daemon exit 1 is genuinely reachable, cleared
# by a re-run. It is the invariant the reason-string bug violated silently for 756 rows.
_STUCK_INVARIANT_SQL = f"""
    SELECT count(*)
    FROM alpha_event_ledger l
    WHERE {_RELEASE_WHERE}
"""

_CORRECT_SQL = """
    UPDATE alpha_event_ledger
    SET outcome = %s, settle_reason = 'venue_determination'
    WHERE prediction_id = %s
"""
# Neither "never" nor "latest". `_PROVEN_GONE_SQL` proves exactly two things: SOME capture
# returned 404, and no usable determination exists right now. It does not order the captures,
# so a 404 followed by a timeout still matches -- "the latest lookup" would be a claim the
# evidence cannot carry, which is #2284's own complaint one level up. A 404 followed by a
# finalized answer IS a real venue sequence (`test_a_404_with_a_later_usable_answer_is_not_gone`),
# and the release path exists precisely because this can be overturned.
#
# The text starts with the owned prefix "weather: venue returned HTTP 404", so the release
# path recognises it. Rows quarantined under the earlier wording ("... a captured lookup
# found no such market ...") are history: that wording rested on a LIVE-only 404, and
# they carry the same owned prefix, so a usable verdict releases them the same way.
_QUARANTINE_REASON = (
    "weather: venue returned HTTP 404 from both endpoints — neither the live endpoint nor "
    "the archive returned this ticker at capture time, and no usable determination exists "
    "for it (see #2284)"
)

# `NOT COALESCE(quarantined, FALSE)` here is deliberately REDUNDANT: `_PROVEN_GONE_SQL`
# already selects only unquarantined rows, so removing it changes no observable behaviour
# and NO test can pin it (review round 5 named it as a surviving mutation, correctly). It
# stays as belt-and-braces against a future caller that builds `proven_gone` differently,
# and it is what makes `rowcount == 1` below the right assertion rather than `<= 1`.
_QUARANTINE_SQL = """
    UPDATE alpha_event_ledger
    SET quarantined = TRUE, quarantine_reason = %s
    WHERE prediction_id = %s AND NOT COALESCE(quarantined, FALSE)
"""

# Rows quarantined by an EARLIER revision of this script, whose reason asserted the
# market was dropped without having asked. The venue has since answered 404 for them, so
# the claim is now true — but a record that asserts is not a record that cites, and the
# distinction is the whole point of #2284. This restates the reason against its evidence.
_RESTATE_REASON_SQL = f"""
    UPDATE alpha_event_ledger l
    SET quarantine_reason = %s
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND COALESCE(l.quarantined, FALSE)
      AND l.quarantine_reason LIKE 'weather geometry unverifiable%%'
      AND EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s
          AND {_ANSWERED_404_NOWHERE}
      )
      -- The new reason says "no usable determination exists": true only when none does,
      -- the same guard _PROVEN_GONE_SQL carries. A later usable capture (a non-binary
      -- verdict, or contradictory yes/no) keeps the old reason.
      AND NOT EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.domain = %s AND {_USABLE}
      )
"""
_UNQUARANTINE_SQL_APPLY = """
    UPDATE alpha_event_ledger
    SET quarantined = FALSE, quarantine_reason = NULL
    WHERE prediction_id = %s
"""


def _settled_yes(outcome: Any) -> bool:
    return str(outcome).lower() in ("t", "true", "1", "yes")


def _capture_missing(db: Any) -> dict[str, int]:
    """Ask the venue about the settled contracts we hold no usable determination for.

    Not *every* one: `_UNCAPTURED_SQL` also excludes tickers neither endpoint returned
    (a 404 from the archive, which the capture asks after a live 404), and that exclusion
    is deliberate — re-asking about a market the venue says is gone is the loop this
    script exists to break. A live-only 404 (a row from before the archive fallback) is
    NOT excluded: that ticker is asked again, and reaches the archive.
    """
    from sibyl.reality.determination_store import DeterminationStore
    from sibyl.reality.kalshi_determination import fetch_determinations

    tickers = [r[0] for r in db.fetch_all(_UNCAPTURED_SQL, (DOMAIN, DOMAIN, DOMAIN))]
    if not tickers:
        return {"attempted": 0}
    store = DeterminationStore(db)
    summary = store.record_many(fetch_determinations(tickers), domain=DOMAIN)
    return {
        "attempted": summary.n_attempted,
        "usable": summary.n_usable,
        "fetch_error": summary.n_fetch_error,
        "unverifiable_attachment": summary.n_unverifiable,
        "recorded": summary.n_recorded,
        "failed": summary.n_failed,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Correct weather outcomes from the venue")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument(
        "--capture-missing",
        action="store_true",
        help="ask the venue about the settled contracts with no usable determination and "
        "no archive 404 on record, BEFORE deciding anything. Absence of a capture is not "
        "evidence of absence.",
    )
    ap.add_argument(
        "--quarantine-proven-gone",
        action="store_true",
        help="quarantine rows whose ticker neither the live endpoint nor the archive "
        "returned (an archive 404), AND restate older geometry-era quarantine reasons "
        "against that same evidence",
    )
    args = ap.parse_args(argv)

    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
    except Exception as exc:  # noqa: BLE001
        print(f"BROKEN: cannot open the database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    capture: dict[str, int] = {}
    if args.capture_missing:
        if not args.apply:
            n = len(db.fetch_all(_UNCAPTURED_SQL, (DOMAIN, DOMAIN, DOMAIN)))
            print(f"--capture-missing: {n} contract(s) have no usable finalized determination.")
            print("  DRY RUN — re-run with --apply to ask the venue.\n")
        else:
            capture = _capture_missing(db)
            print("--capture-missing:")
            for k, v in capture.items():
                print(f"    {k:<24}: {v}")
            print()

    try:
        contradictory = {r[0] for r in db.fetch_all(_CONTRADICTORY_SQL, (DOMAIN, DOMAIN))}
        under_review = sorted(r[0] for r in db.fetch_all(_UNDER_REVIEW_SQL, (DOMAIN,)))
        rows = db.fetch_all(_LEDGER_VS_VENUE_SQL, (DOMAIN, DOMAIN))
    except Exception as exc:  # noqa: BLE001
        print(f"BROKEN: cannot read the ledger: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print("BROKEN: no settled weather rows matched — refusing a clean report", file=sys.stderr)
        return 1

    counts: dict[str, int] = defaultdict(int)
    pending: list[tuple[bool, Any]] = []
    for pred_id, cid, outcome, _quar, venue_result, venue_status in rows:
        counts["settled"] += 1
        if cid in contradictory:
            counts["contradictory_excluded"] += 1
            continue
        if venue_result is None:
            counts["no_usable_determination"] += 1
            continue
        if str(venue_status or "").lower() != "finalized":
            counts[f"not_finalized:{venue_status}"] += 1
            continue
        venue_outcome = str(venue_result).lower() == "yes"
        if outcome is not None and _settled_yes(outcome) == venue_outcome:
            counts["already_agrees"] += 1
            continue
        counts["correctable"] += 1
        pending.append((venue_outcome, pred_id))

    like = tuple(f"{pre}%" for pre in _OWNED_REASON_PREFIXES)
    unquarantine = [
        r[0] for r in db.fetch_all(_UNQUARANTINE_SQL, (DOMAIN, like[0], like[1], DOMAIN, DOMAIN))
    ]
    proven_gone = (
        [r[0] for r in db.fetch_all(_PROVEN_GONE_SQL, (DOMAIN, DOMAIN, DOMAIN))]
        if args.quarantine_proven_gone
        else []
    )

    written = unq = quar = restated = 0
    if args.apply:
        try:
            with db.transaction() as conn:
                with conn.cursor() as cur:
                    for venue_outcome, pred_id in pending:
                        cur.execute(_CORRECT_SQL, (venue_outcome, pred_id))
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"UPDATE touched {cur.rowcount} rows for {pred_id!r}"
                            )
                        written += 1
                    for pred_id in unquarantine:
                        cur.execute(_UNQUARANTINE_SQL_APPLY, (pred_id,))
                        # Pinned like `_CORRECT_SQL`. `unq += cur.rowcount` accepted any
                        # count, so broadening this UPDATE's WHERE -- `OR TRUE`, a dropped
                        # predicate -- would clear EVERY quarantine in the ledger and
                        # report the total as a success.
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"un-quarantine touched {cur.rowcount} rows for {pred_id!r}"
                            )
                        unq += 1
                    for pred_id in proven_gone:
                        cur.execute(_QUARANTINE_SQL, (_QUARANTINE_REASON, pred_id))
                        # Pinned like the two above. `_PROVEN_GONE_SQL` selects only rows
                        # that are NOT already quarantined, so 0 means something moved
                        # underneath this run and 1 is the only correct count; leaving it
                        # as `+= cur.rowcount` let a broadened WHERE quarantine extra rows
                        # and report the total as a success.
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"quarantine touched {cur.rowcount} rows for {pred_id!r}"
                            )
                        quar += 1
                    if args.quarantine_proven_gone:
                        cur.execute(
                            _RESTATE_REASON_SQL, (_QUARANTINE_REASON, DOMAIN, DOMAIN, DOMAIN)
                        )
                        restated = cur.rowcount
        except Exception as exc:  # noqa: BLE001
            print(
                f"BROKEN: write failed, transaction rolled back — {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return 1

    n = counts["settled"]
    print("weather ledger vs the venue's own determination\n")
    print(f"  settled weather rows          : {n}")
    print(f"  already agrees                : {counts['already_agrees']}")
    print(f"  CORRECTABLE                   : {counts['correctable']}")
    print(f"  no usable determination       : {counts['no_usable_determination']}")
    if counts["contradictory_excluded"]:
        print(
            f"  CONTRADICTORY, excluded       : {counts['contradictory_excluded']} row(s) "
            f"across {len(contradictory)} ticker(s) — usable captures disagree; taking the "
            "newest would silently resolve contradictory evidence. Operator resolution."
        )
        for t in sorted(contradictory)[:10]:
            print(f"      ? {t}")
    if under_review:
        print(
            f"  UNDER OUTCOME REVIEW, held    : {len(under_review)} ticker(s) — the venue has "
            "not finalized a verdict after its review; neither corrected nor released."
        )
        for t in under_review[:10]:
            print(f"      ~ {t}")
    for k in sorted(counts):
        if k.startswith("not_finalized:"):
            print(f"  {k:<30}: {counts[k]}")
    print(f"\n  un-quarantine (recovered)     : {len(unquarantine)}")
    if args.quarantine_proven_gone:
        print(f"  quarantine (404 from both)    : {len(proven_gone)}")

    if args.apply:
        # The invariant the reason-string bug violated silently for 756 rows: a quarantine
        # THIS script owns, over a row holding a usable binary verdict, is a row excluded
        # from scoring for no surviving reason.
        stuck = int(
            db.fetch_all(_STUCK_INVARIANT_SQL, (DOMAIN, like[0], like[1], DOMAIN, DOMAIN))[0][0]
        )
        if stuck:
            print(
                f"BROKEN: {stuck} row(s) remain quarantined under a reason this script owns "
                "while holding a usable binary verdict",
                file=sys.stderr,
            )
            return 1
        # `pending` described the state BEFORE the writes. Reporting it afterwards makes a
        # successful remediation exit 2, which trains an operator to ignore the exit code —
        # including the 2 that flags contradictory captures and genuinely needs a human.
        pending = []
        print(
            f"\nCORRECTED {written}; UN-QUARANTINED {unq}; QUARANTINED {quar}"
            + (
                f"; RESTATED {restated} quarantine reason(s) against their 404 evidence."
                if restated
                else "."
            )
        )
    else:
        print(
            f"\nDRY RUN — would correct {len(pending)}, un-quarantine {len(unquarantine)}"
            f", quarantine {len(proven_gone)}. Re-run with --apply."
        )

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(
                {
                    "counts": dict(counts),
                    "contradictory_tickers": sorted(contradictory),
                    "under_review_tickers": under_review,
                    "capture": capture,
                    "written": written,
                    "unquarantined": unq,
                    "quarantined": quar,
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

    return 2 if (pending or contradictory) else 0


if __name__ == "__main__":
    raise SystemExit(main())
