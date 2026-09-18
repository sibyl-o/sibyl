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
    venue_result IN ('yes','no')    a finalized, binary verdict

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
Only rows PROVEN unrecoverable: the venue answered ``404`` for that ticker, so the market
is gone and no determination will ever exist. "We hold no capture" is NOT that proof --
it is evidence that nobody asked. An earlier revision made that mistake and quarantined
2,447 rows on it; probing 40 of the 602 affected contracts found 31 still finalized and
fetchable (August 20/20, July 11/20). Roughly 60% of what was excluded from scoring was
recoverable at the time it was excluded.

``--capture-missing`` therefore exists: ask the venue about every uncaptured settled
contract, record what comes back, and let the evidence decide. A row is also
UN-quarantined once a usable determination arrives for it, so a transient failure cannot
become a permanent exclusion.

Usage::

    python scripts/remediate_weather_from_venue.py                   # dry run
    python scripts/remediate_weather_from_venue.py --capture-missing # ask the venue first
    python scripts/remediate_weather_from_venue.py --apply
    python scripts/remediate_weather_from_venue.py --quarantine-proven-gone --apply

Exit codes::

    0  ran; the ledger agrees with every usable determination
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

DOMAIN = "weather"

# The usability predicate, identical to `VenueDetermination.is_usable` and to the
# NOT EXISTS clause in `determination_store._UNCAPTURED_SETTLED`. Kept in one string so
# the three cannot drift apart silently.
_USABLE = """
    d.fetch_error IS NULL
    AND d.attachment = 'confirmed'
    AND d.venue_result IN ('yes','no')
"""

# Tickers whose USABLE captures disagree with each other. Excluded from correction.
_CONTRADICTORY_SQL = f"""
    SELECT d.requested_ticker, count(DISTINCT d.venue_result) AS distinct_results
    FROM venue_determination d
    WHERE d.domain = %s AND {_USABLE}
    GROUP BY d.requested_ticker
    HAVING count(DISTINCT d.venue_result) > 1
"""

# One usable determination per ticker. Safe to take the newest ONLY because
# contradictory tickers are excluded above.
_LEDGER_VS_VENUE_SQL = f"""
    WITH usable AS (
      SELECT DISTINCT ON (d.requested_ticker)
             d.requested_ticker, d.venue_result, d.venue_status
      FROM venue_determination d
      WHERE d.domain = %s AND {_USABLE}
      ORDER BY d.requested_ticker, d.fetched_at DESC
    )
    SELECT l.prediction_id, l.contract_id, l.outcome, l.quarantined,
           u.venue_result, u.venue_status
    FROM alpha_event_ledger l
    LEFT JOIN usable u ON u.requested_ticker = l.contract_id
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
    ORDER BY l.contract_id
"""

# Settled contracts with no usable determination — the set to ASK about.
_UNCAPTURED_SQL = f"""
    SELECT DISTINCT l.contract_id
    FROM alpha_event_ledger l
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND NOT EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND {_USABLE}
      )
    ORDER BY l.contract_id
"""

# PROVEN gone: the venue answered 404. Absence of a capture is not this.
_PROVEN_GONE_SQL = f"""
    SELECT l.prediction_id
    FROM alpha_event_ledger l
    WHERE l.domain = %s
      AND l.settled_at IS NOT NULL
      AND NOT COALESCE(l.is_backtest, FALSE)
      AND NOT COALESCE(l.quarantined, FALSE)
      AND EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.http_status = 404
      )
      AND NOT EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND {_USABLE}
      )
"""

# A transient failure must not become a permanent exclusion.
_UNQUARANTINE_SQL = f"""
    SELECT l.prediction_id
    FROM alpha_event_ledger l
    WHERE l.domain = %s
      AND COALESCE(l.quarantined, FALSE)
      AND l.quarantine_reason LIKE 'weather geometry unverifiable%%'
      AND EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND {_USABLE}
      )
"""

_CORRECT_SQL = """
    UPDATE alpha_event_ledger
    SET outcome = %s, settle_reason = 'venue_determination'
    WHERE prediction_id = %s
"""
_QUARANTINE_REASON = (
    "weather: venue returned HTTP 404 for this ticker — the market is gone and no "
    "determination will ever exist (see #2284)"
)

_QUARANTINE_SQL = """
    UPDATE alpha_event_ledger
    SET quarantined = TRUE, quarantine_reason = %s
    WHERE prediction_id = %s AND NOT COALESCE(quarantined, FALSE)
"""

# Rows quarantined by an EARLIER revision of this script, whose reason asserted the
# market was dropped without having asked. The venue has since answered 404 for them, so
# the claim is now true — but a record that asserts is not a record that cites, and the
# distinction is the whole point of #2284. This restates the reason against its evidence.
_RESTATE_REASON_SQL = """
    UPDATE alpha_event_ledger l
    SET quarantine_reason = %s
    WHERE l.domain = %s
      AND COALESCE(l.quarantined, FALSE)
      AND l.quarantine_reason LIKE 'weather geometry unverifiable%%'
      AND EXISTS (
        SELECT 1 FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id AND d.http_status = 404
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
    """Ask the venue about every settled contract we hold no usable determination for."""
    from sibyl.reality.determination_store import DeterminationStore
    from sibyl.reality.kalshi_determination import fetch_determinations

    tickers = [r[0] for r in db.fetch_all(_UNCAPTURED_SQL, (DOMAIN,))]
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
        help="ask the venue about every settled contract with no usable determination, "
        "BEFORE deciding anything. Absence of a capture is not evidence of absence.",
    )
    ap.add_argument(
        "--quarantine-proven-gone",
        action="store_true",
        help="quarantine only rows whose ticker the venue answered 404 for",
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
            n = len(db.fetch_all(_UNCAPTURED_SQL, (DOMAIN,)))
            print(f"--capture-missing: {n} contract(s) have no usable determination.")
            print("  DRY RUN — re-run with --apply to ask the venue.\n")
        else:
            capture = _capture_missing(db)
            print("--capture-missing:")
            for k, v in capture.items():
                print(f"    {k:<24}: {v}")
            print()

    try:
        contradictory = {r[0] for r in db.fetch_all(_CONTRADICTORY_SQL, (DOMAIN,))}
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

    unquarantine = [r[0] for r in db.fetch_all(_UNQUARANTINE_SQL, (DOMAIN,))]
    proven_gone = (
        [r[0] for r in db.fetch_all(_PROVEN_GONE_SQL, (DOMAIN,))]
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
                        unq += cur.rowcount
                    for pred_id in proven_gone:
                        cur.execute(_QUARANTINE_SQL, (_QUARANTINE_REASON, pred_id))
                        quar += cur.rowcount
                    if args.quarantine_proven_gone:
                        cur.execute(_RESTATE_REASON_SQL, (_QUARANTINE_REASON, DOMAIN))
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
    for k in sorted(counts):
        if k.startswith("not_finalized:"):
            print(f"  {k:<30}: {counts[k]}")
    print(f"\n  un-quarantine (recovered)     : {len(unquarantine)}")
    if args.quarantine_proven_gone:
        print(f"  quarantine (venue said 404)   : {len(proven_gone)}")

    if args.apply:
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
