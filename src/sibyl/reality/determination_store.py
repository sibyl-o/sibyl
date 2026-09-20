"""Append-only persistence for the venue's determination (ADR-031 §1.0).

The writer half of the independent realize leg: it takes a
:class:`~sibyl.reality.kalshi_determination.VenueDetermination` and INSERTs it into
``venue_determination`` (migration 069; ``venue_expiration_value`` added by 070). It
does not interpret, normalise, compare or update anything.

WHAT IS DELIBERATELY ABSENT
---------------------------
* No ``AlphaEventLedger`` import. The ledger is the settle path's writer; routing
  the second record through it would put the code under suspicion between the
  venue's bytes and the stored column, which is exactly ADR-031's independence
  test.
* No ``ON CONFLICT DO UPDATE`` and no ``UPDATE``. A second capture of the same
  ticker APPENDS. Two captures that disagree are the interesting case — a venue
  restatement, or a capture path that is not stable — and an upsert would destroy
  precisely that evidence. Migration 069 backs this with a BEFORE UPDATE OR DELETE
  trigger that raises, so it is a property of the table and not of this file.
* No quarantine column and no quarantine filter. Quarantine is a forward read-guard
  applied by an operator to what a check REPORTS; a check that can hide rows from
  itself goes green by erasing its own evidence.

FAIL-SOFT, BUT NOT SILENT
-------------------------
:meth:`DeterminationStore.record` returns ``False`` and logs on any failure rather
than raising into the settlement sweep — a capture must never be able to stop a
settlement. The counterpart is that a dead store is not invisible: ``n_failed`` is
carried on the return of :meth:`record_many` and the caller logs it, and the
agreement check independently fails on any settled ledger row with no usable
determination, so silent attrition surfaces as a check failure rather than as a
shrinking denominator.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sibyl.reality.kalshi_determination import VenueDetermination

logger = logging.getLogger(__name__)

_INSERT = """
INSERT INTO venue_determination (
    determination_id, venue_ticker, venue_result, venue_status,
    venue_expiration_value,
    fetched_at, http_status, fetch_error, source_url,
    venue, requested_ticker, domain, attachment
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


# Which SETTLED contracts still have no usable determination. This is a query for
# the next QUESTION to ask the venue — never for an answer — so nothing it returns
# reaches a stored column; the venue's own bytes still do.
#
# It exists because capture eligibility otherwise comes only from OPEN ledger rows,
# and a contract leaves that set the moment our settler resolves it. Our weather
# settler resolves on an NWS observation, which can be published BEFORE the venue
# finalises; the last capture then shows ``result=''``, the row settles, and nothing
# ever re-asks — a permanent, unhealable ``missing:venue_reported_no_verdict`` for
# every such contract. The same leak covers contracts held as POSITIONS — the sweep
# skips those (`if cid in held: continue`) and they are the ones with real money on
# them; they settle through `_settle_expired` onto the main channel, so a settled
# ledger row does exist for this query to find.
#
# It does NOT reach a DEAD-LETTERED contract. That one never settles, so it has no
# settled row here — and for the same reason it is absent from the agreement check's
# denominator too. A contract our parser refuses is invisible to this instrument;
# that limit is recorded in `src/sibyl/reality/README.md`, not closed.
#
# Deliberately NOT filtered on ``quarantined``: a flagged row still needs its
# determination, and a capture path that cannot see flagged rows is the same
# erasure the agreement check refuses.
#
# Deliberately NOT extended with ``d.venue_expiration_value IS NOT NULL`` when 070
# added that column, and the consequence is stated rather than hidden: a contract
# captured before 070 whose determination is clean, ``confirmed`` and carries a
# non-empty ``venue_result`` is dropped by the ``NOT EXISTS`` below, so it is never
# re-offered and never acquires a scalar (the append-only trigger also refuses to
# UPDATE one in). Adding the clause would not fix those rows either — it would re-ask the venue
# for every market that legitimately settled with an empty ``expiration_value``,
# forever, because a re-capture cannot make the venue produce a field it does not
# publish. Eligibility stays keyed on the VERDICT, which is what this table claims.
# NEWEST FIRST, deliberately. A contract the venue has rotated out answers 404
# forever, and a 404 writes a `fetch_error` row, which does NOT satisfy the
# `NOT EXISTS` below — so an unhealable ticker stays in this result set until it
# ages past the window. Ordering by `contract_id` would let a permanently dead
# alphabetical prefix occupy the whole LIMIT and wall off every newly settled row
# behind it: the healer would never reach the rows it was built to heal. Ordering
# by settlement time DESC puts the contracts the venue can still answer first.
_UNCAPTURED_SETTLED = """
SELECT l.contract_id, MAX(l.settled_at) AS newest_settled_at
  FROM alpha_event_ledger l
 WHERE l.domain = %s
   AND l.settled_at IS NOT NULL
   AND NOT COALESCE(l.is_backtest, FALSE)
   AND l.settled_at >= %s
   AND NOT EXISTS (
       SELECT 1
         FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id
          AND d.fetch_error IS NULL
          AND d.attachment = 'confirmed'
          AND d.venue_result IS NOT NULL
          AND d.venue_result <> ''
   )
 GROUP BY l.contract_id
 ORDER BY newest_settled_at DESC
 LIMIT %s
"""


class _DbLike(Protocol):
    def execute(self, query: str, params: tuple[Any, ...] | None = ...) -> None: ...

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...


@dataclass
class CaptureSummary:
    """One capture pass, for logging and for tests."""

    domain: str
    n_attempted: int = 0
    n_recorded: int = 0
    n_failed: int = 0  # store failures (no DB, insert error) — NOT fetch failures
    n_usable: int = 0  # clean fetch + confirmed attachment + non-empty result
    n_unverifiable: int = 0  # venue echoed a different (or no) ticker
    n_fetch_error: int = 0  # the venue could not be reached or answered unusably
    #: Tickers the venue answered with a non-empty `result` AND a confirmed
    #: attachment — i.e. captures that can never change and need never be
    #: re-asked. A ticker the venue has NOT settled yet is deliberately absent:
    #: treating "no verdict yet" as terminal would leave the contract
    #: permanently uncaptured the moment it did settle.
    terminal_tickers: set[str] = field(default_factory=set)


class DeterminationStore:
    """INSERT-only writer for ``venue_determination``."""

    def __init__(self, db: _DbLike | None = None) -> None:
        self._db_explicit = db

    @property
    def _db(self) -> _DbLike | None:
        if self._db_explicit is not None:
            return self._db_explicit
        try:
            from sibyl.db import get_db

            return get_db()
        except Exception:  # noqa: BLE001 — any DB-init failure means "no DB", and a
            # capture must never be able to raise into the settlement sweep.
            logger.debug("DeterminationStore: no DB available", exc_info=True)
            return None

    def record(self, determination: VenueDetermination, *, domain: str) -> bool:
        """Append one determination. Returns ``True`` iff a row was written.

        ``domain`` is OURS — which ledger sweep fired the capture. It is a
        descriptive label: the agreement check joins on ``requested_ticker``
        alone, so a wrong domain label can never hide a row from the comparison.
        """
        db = self._db
        if db is None:
            logger.warning(
                "DeterminationStore: no DB — determination for %s NOT recorded",
                determination.requested_ticker,
            )
            return False
        try:
            db.execute(
                _INSERT,
                (
                    str(uuid.uuid4()),
                    determination.venue_ticker,
                    determination.venue_result,
                    determination.venue_status,
                    determination.venue_expiration_value,
                    determination.fetched_at,
                    determination.http_status,
                    determination.fetch_error,
                    determination.source_url,
                    determination.venue,
                    determination.requested_ticker,
                    domain,
                    determination.attachment,
                ),
            )
        except Exception:  # noqa: BLE001 — psycopg2 raises a wide family here and a
            # failed capture is reported (False + n_failed), never raised: the
            # agreement check independently fails on the resulting coverage hole.
            logger.warning(
                "DeterminationStore: insert failed for %s",
                determination.requested_ticker,
                exc_info=True,
            )
            return False
        return True

    def record_many(
        self, determinations: Iterable[VenueDetermination], *, domain: str
    ) -> CaptureSummary:
        """Append every determination, counting what happened. Never raises."""
        summary = CaptureSummary(domain=domain)
        for determination in determinations:
            summary.n_attempted += 1
            if determination.fetch_error is not None:
                summary.n_fetch_error += 1
            if determination.attachment != "confirmed":
                summary.n_unverifiable += 1
            if determination.is_usable:
                summary.n_usable += 1
            recorded = self.record(determination, domain=domain)
            if recorded:
                summary.n_recorded += 1
            else:
                summary.n_failed += 1
            # Terminal only once the row is DURABLE. A usable determination whose
            # INSERT failed must be re-fetched, not retired: retiring it would
            # leave the contract with no stored determination forever, which is
            # the silent-attrition failure ADR-031 predicts.
            if recorded and determination.is_usable:
                summary.terminal_tickers.add(determination.requested_ticker)
        return summary


def uncaptured_settled_tickers(
    domain: str,
    *,
    since: datetime,
    limit: int,
    db: _DbLike | None = None,
) -> list[str]:
    """Settled ledger contracts with no usable determination — the BACKFILL set.

    Returns venue identifiers to ASK about, never answers. See ``_UNCAPTURED_SETTLED``
    for why capture cannot be driven from open rows alone. Fail-soft: any error (no
    DB, table absent before the migration runs) returns ``[]``, because a backfill
    that raised would take the settlement sweep with it.
    """
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return []
        rows = handle.fetch_all_dicts(_UNCAPTURED_SETTLED, (domain, since, int(limit)))
    except Exception:  # noqa: BLE001 — a backfill lookup must never break a settle
        logger.warning(
            "uncaptured_settled_tickers: lookup failed (domain=%s)", domain, exc_info=True
        )
        return []
    return [str(r["contract_id"]) for r in rows if r.get("contract_id")]
