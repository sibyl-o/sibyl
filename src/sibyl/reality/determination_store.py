"""Append-only persistence for the venue's determination (ADR-031 §1.0).

The writer half of the independent realize leg: it takes a
:class:`~sibyl.reality.kalshi_determination.VenueDetermination` and INSERTs it into
``venue_determination`` (migration 069). It does not interpret, normalise, compare
or update anything.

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
from typing import Any, Protocol

from sibyl.reality.kalshi_determination import VenueDetermination

logger = logging.getLogger(__name__)

_INSERT = """
INSERT INTO venue_determination (
    determination_id, venue_ticker, venue_result, venue_status,
    fetched_at, http_status, fetch_error, source_url,
    venue, requested_ticker, domain, attachment
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


class _DbLike(Protocol):
    def execute(self, query: str, params: tuple[Any, ...] | None = ...) -> None: ...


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


def capture_determinations(
    requested_tickers: Iterable[str],
    *,
    domain: str,
    db: _DbLike | None = None,
    fetcher: Any | None = None,
) -> CaptureSummary:
    """Fetch and append determinations for ``requested_tickers``. Never raises.

    The one call the settlement sweep makes. ``fetcher`` defaults to
    :func:`sibyl.reality.kalshi_determination.fetch_determinations` and is injected
    in tests; it must yield one determination per ticker, including for failures.
    """
    tickers = [t for t in requested_tickers if t]
    if not tickers:
        return CaptureSummary(domain=domain)
    if fetcher is None:
        from sibyl.reality.kalshi_determination import fetch_determinations

        fetcher = fetch_determinations

    store = DeterminationStore(db)
    try:
        return store.record_many(fetcher(tickers), domain=domain)
    except Exception:  # noqa: BLE001 — the fetcher is arbitrary caller-supplied
        # code over the network; a capture pass must never abort a settlement.
        logger.warning(
            "capture_determinations: capture pass failed (domain=%s, n=%d)",
            domain,
            len(tickers),
            exc_info=True,
        )
        return CaptureSummary(domain=domain, n_attempted=len(tickers), n_failed=len(tickers))
