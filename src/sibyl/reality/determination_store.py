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
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from sibyl.reality.kalshi_determination import VenueDetermination

logger = logging.getLogger(__name__)

# WHICH TABLE (#2676, PM ruling B). ``venue_determination`` is the default and the only
# table every reader, settler, probe and re-ask query below reads. The v4 20-series research
# capture (``sibyl.research.weather_v4.determinations``) writes a schema clone (migration
# 076) so none of those readers sees its rows. The name is an SQL identifier, so it is never
# taken from a caller: a store's table must be one of exactly these literals, and only the
# allowlisted literal itself is ever formatted into a statement.
VENUE_TABLE = "venue_determination"
DETERMINATION_TABLES: frozenset[str] = frozenset({VENUE_TABLE, "weather_research_determination"})


def _checked_table(table: object) -> str:
    """``table`` iff it is exactly one of ``DETERMINATION_TABLES``; ValueError otherwise."""
    if type(table) is not str or table not in DETERMINATION_TABLES:
        raise ValueError(
            f"determination table {table!r} is not one of {sorted(DETERMINATION_TABLES)}"
        )
    return table


def _insert_sql(table: str) -> str:
    return f"""
INSERT INTO {_checked_table(table)} (
    determination_id, venue_ticker, venue_result, venue_status,
    venue_expiration_value,
    fetched_at, http_status, fetch_error, source_url,
    venue, requested_ticker, domain, attachment,
    venue_settlement_value, venue_rules_primary
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


_INSERT = _insert_sql(VENUE_TABLE)


# USABILITY, ONCE, IN SQL — the mirror of ``VenueDetermination.is_usable``.
#
# This predicate was written out inline in three places (the ``NOT EXISTS`` below,
# ``scripts/remediate_weather_from_venue.py::_USABLE`` and
# ``scripts/check_determination_agreement.py::_usable`` in its dict form). Four copies
# of a rule that decides what counts as evidence is four chances for them to drift
# apart, and a settler is now a fourth consumer — so the SQL form lives here and the
# callers import it. Expects the ``venue_determination`` row to be aliased ``d``.
#
# The split between USABLE and BINARY is deliberate and is the one the remediation
# script had to undo once already: usability is a claim about the CAPTURE (the fetch
# worked, the venue answered about the market we named, it said something), while
# reading that answer as a scoreable verdict is a separate question applied only where
# a verdict is consumed. An unsettled market answers ``''`` — a real answer, usable as
# evidence that the venue has no verdict yet, and not itself a verdict.
_USABLE_SQL = """
    d.fetch_error IS NULL
    AND d.attachment = 'confirmed'
    AND d.venue_result IS NOT NULL
    AND d.venue_result <> ''
"""

# FINALITY — the market status at which the venue's verdict is final. Kalshi reports a
# settled market as ``determined`` before ``finalized``; a verdict read in between can in
# principle still move. Measured 2026-09-24 19:02Z over usable weather captures: 1,902
# ``finalized``, 18 ``determined`` — and those 18 were never asked again, because a
# ``determined`` capture carries a result and so satisfied the backfill's "has a usable
# capture" test below. ``scripts/remediate_weather_from_venue.py`` corrects only against
# ``finalized``, so 61 rows behind those 18 stayed wrong for good (#2325). Expects the row
# aliased ``d``. Used by the backfill here; mirrored (and pinned equal by a test) in the
# remediation script. Settlers apply it too, through :func:`settleable` below (operator
# decision 2026-09-24: finalized first, a ``determined`` verdict after a 24h cap).
_FINALIZED_SQL = "lower(d.venue_status) = 'finalized'"

# There is deliberately NO `_BINARY_VERDICT_SQL` beside the usability predicate. The
# readable-verdict test lives in `venue_verdicts`' Python, once, for the reason given on
# `_VERDICTS_FOR_TICKERS` below: applied in SQL it runs before aggregation and deletes
# evidence the caller needs. `scripts/remediate_weather_from_venue.py` keeps its own SQL
# form because it filters rows it is about to UPDATE rather than rows it must weigh.


# Every USABLE verdict the venue has given for a set of tickers — readable or not.
#
# Returns the DISTINCT verdicts per ticker rather than one, because "the captures
# disagree" is a state this must be able to report. Kalshi does restate settlements, so
# a flip may be legitimate; it may equally be a capture defect, and from the table alone
# the two are indistinguishable. Taking the newest would silently resolve contradictory
# evidence, which is the one thing a reader feeding a settler must not do.
#
# `_BINARY_VERDICT_SQL` is deliberately NOT in this WHERE clause, and putting it there
# was a real defect rather than a style choice. The filter runs BEFORE `array_agg`, so a
# ticker holding one usable `yes` and one usable unreadable capture aggregated to
# `{'yes'}` — a unanimous verdict — and settled YES while the sibling evidence was
# deleted on the way out of the database. The split this module draws between "the
# capture is usable" and "the verdict is readable" only survives if the second test runs
# where both answers are still visible, which is Python. Measured 2026-09-22: no
# unreadable value exists in 5,713 captures (the venue writes only '', 'yes', 'no'), so
# this was latent rather than firing — but it was one WHERE clause away from settling a
# contract on half its evidence.
_DETERMINED_SQL = "lower(d.venue_status) = 'determined'"


# The verdict is read from FINALIZED captures where any exist, else from DETERMINED ones,
# else not at all — a usable capture at any other status (``active``, ``closed``, NULL)
# carries a result the venue has not settled on, and is withheld (#2326 round 2: the
# settler aggregated EVERY usable capture here while the agreement check read only the
# determined ones, so a determined ``yes`` beside an open ``no`` was a contradiction to
# one reader and a verdict to the other). ``fetched_at`` is ``NOT NULL`` (migration 069),
# so ``first_unfinalized_at`` is present whenever ``determined_verdicts`` is.
#
# OUTCOME REVIEW (#2394, R4 B6). The venue's Rule 7.1(a): "Settlement will occur on the
# date that the Outcome Review Committee reaches a determination on the Contract's final
# Market Outcome"; 7.1(c): its determinations "are final". Its API reports the review as
# the market statuses ``disputed`` and ``amended`` (``Market.status``, OpenAPI v3.31.0).
# Ruling (tau, 2026-09-27): a capture at a review status BLOCKS labelling, the 24 h
# fallback included, until a LATER ``finalized`` capture. ``last_review_at`` and
# ``last_final_at`` say whether one followed. Both read CONFIRMED, error-free captures of
# this market WHATEVER their ``result`` (the schema allows ``''``; a review is the status,
# and a finalized ``''`` or ``'scalar'`` still releases it, panel round 1 G3), and the
# WHERE admits exactly those rows besides the usable ones. ``final_verdicts`` stays on
# USABLE finalized rows, and ``any_usable`` tells a ticker with no usable row (absent, as
# before) from one whose only rows are the admitted ones. A failed fetch or another
# market's answer is never the venue's word on THIS market: it neither blocks nor releases.
_CONFIRMED_SQL = "d.fetch_error IS NULL AND d.attachment = 'confirmed'"
_REVIEW_SQL = "lower(d.venue_status) IN ('disputed', 'amended')"
_REVIEW_ROW_SQL = f"({_CONFIRMED_SQL} AND {_REVIEW_SQL})"
_FINAL_ROW_SQL = f"({_CONFIRMED_SQL} AND {_FINALIZED_SQL})"


def _verdicts_sql(as_of_clause: str) -> str:
    return f"""
SELECT d.requested_ticker AS ticker,
       array_agg(DISTINCT lower(d.venue_result)) FILTER (WHERE {_FINALIZED_SQL} AND {_USABLE_SQL})
           AS final_verdicts,
       array_agg(DISTINCT lower(d.venue_result)) FILTER (WHERE {_DETERMINED_SQL})
           AS determined_verdicts,
       min(d.fetched_at) FILTER (WHERE {_DETERMINED_SQL}) AS first_unfinalized_at,
       array_agg(DISTINCT d.venue_settlement_value)
           FILTER (WHERE {_FINALIZED_SQL} AND lower(d.venue_result) = 'scalar'
                     AND d.venue_settlement_value IS NOT NULL)
           AS final_scalar_values,
       max(d.fetched_at) FILTER (WHERE {_REVIEW_ROW_SQL}) AS last_review_at,
       max(d.fetched_at) FILTER (WHERE {_FINAL_ROW_SQL}) AS last_final_at,
       max(d.fetched_at) FILTER (WHERE {_FINALIZED_SQL} AND {_USABLE_SQL})
           AS last_usable_final_at,
       bool_or({_USABLE_SQL}) AS any_usable
  FROM venue_determination d
 WHERE d.domain = %s
   AND d.requested_ticker = ANY(%s)
   AND ({_USABLE_SQL}        OR {_REVIEW_ROW_SQL} OR {_FINAL_ROW_SQL})
{as_of_clause}
 GROUP BY d.requested_ticker
"""


#: Every current caller's statement (``as_of`` None): the one before ``as_of`` existed,
#: plus #2393's ``final_scalar_values`` and #2394's review columns. Its sha256 pin moves
#: with each such deliberate change.
_VERDICTS_FOR_TICKERS = _verdicts_sql("")
#: The same verdicts AS OF an instant: only captures fetched at or before it. A reader
#: that must reproduce what the venue had said by a past instant (the weather live gate's
#: look-1) uses this; a capture made later cannot move it.
# The as-of clause is its own line: the WHERE line before it ends in the f-string's own
# newline (since #2394 that line is `... OR {_FINAL_ROW_SQL})`).
_VERDICTS_FOR_TICKERS_AS_OF = _verdicts_sql("   AND d.fetched_at <= %s")


# Which SETTLED contracts still have no usable determination. This is a query for
# the next QUESTION to ask the venue — never for an answer — so nothing it returns
# reaches a stored column; the venue's own bytes still do.
#
# It exists because capture eligibility otherwise comes only from OPEN ledger rows,
# and a contract leaves that set the moment its row settles, which can be BEFORE the
# venue finalises. Since #2326 a row settles on a ``determined`` verdict past the 24h
# cap. Before #2313 the weather settler resolved on an NWS observation, and the last
# capture could show ``result=''`` (``missing:venue_reported_no_verdict``). Either way,
# without this query nothing would ever re-ask: a permanent, unhealable gap.
#
# It does NOT reach contracts HELD as POSITIONS, the ones with real money on them.
# Since #2313 a held weather position settles only on a captured verdict, so until one
# is captured it has no settled row here: waiting on this query was a circular wait
# that left held positions PENDING. The sweep offers its held contracts to the capture
# directly instead (#2345).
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
# LEAST RECENTLY ASKED FIRST, then newest settlement. Every attempt writes a row — a
# 404 writes a `fetch_error` row, a `determined` answer a usable one — and neither
# satisfies the `NOT EXISTS` below, so both kinds stay in this result set until the
# venue finalizes or the row ages past the window. Any FIXED order lets one kind wall
# off the other behind the LIMIT: by `contract_id`, a dead alphabetical prefix;
# "never answered first" (#2326 round 1), 200+ rotated-out 404s ahead of every
# re-ask, and re-asks are the only path that corrects a 24h-fallback verdict (#2326
# round 2, GLM). Ordering on the newest attempt is a queue: a ticker just asked goes to
# the back, whatever it was answered. Measured 2026-09-24 22:28Z: the 45-day weather set
# was 18 `determined`-only tickers, 0 never asked, 0 error-only — the order decides
# nothing today and is here for the day it does. The subquery reads the ledger row's own
# domain, like the `NOT EXISTS` (#2394 round 3): the verdict statement
# (``_VERDICTS_FOR_TICKERS``) reads one domain's captures, so eligibility reads the same
# rows, and another domain's capture neither satisfies nor orders this one's. The ORDER BY
# subquery reads ``l.domain`` after aggregation, so each arm groups by it too: one value
# under ``l.domain = %s``, so the groups are the contracts, as before.
#
# WHO OWNS A REVIEWED TICKER (#2394 round 3, one rule for the three arms). An OUTSTANDING
# outcome review (``_OUTSTANDING_REVIEW_START_SQL``: the episode's first review capture that no
# later finalized capture answers) is asked by the REVIEW arm alone while it is inside
# ``VENUE_SETTLEMENT_BOUND`` of that start. The uncaptured arm never holds it (inside or past
# the bound): past the bound nobody asks a never-finalized market again, and holding it kept
# a frozen head on that arm's ORDER BY / LIMIT that walled the arm off. The finalized re-ask
# arm (#2396) owns it again PAST the bound (its 7-day cadence, 45 days from the first
# finalized capture), so a review the venue never answered within the bound is still asked,
# never left ``under_review`` with nobody asking. Every correlated capture read is scoped to
# the ledger row's domain.
#
# An OUTSTANDING outcome review is asked about AGAIN on its own cadence (#2394 panel G4).
# The venue's Rule 7.1(b): the committee determines "a final Market Outcome within a 24
# hour period after the Outcome Review Process is initiated", and settlement follows. A
# review captured late in a finalized market's re-ask window (#2396) would otherwise get no
# follow-up and stay ``under_review`` for good. So a settled row whose ticker has a review
# no later finalized capture answers is due once its LAST capture of any kind is older
# than ``asked_before`` (24 h), while the episode's FIRST outstanding review is at or after
# ``review_since`` (``VENUE_SETTLEMENT_BOUND`` back): bounded from the start of the
# review, so a venue that keeps answering ``disputed`` cannot extend it. The predicates are
# the verdict statement's own, aliased (``_REVIEW_ROW_SQL`` / ``_FINAL_ROW_SQL``).
_OUTSTANDING_REVIEW_START_SQL = f"""(
       SELECT min(r.fetched_at)
         FROM venue_determination r
        WHERE r.requested_ticker = l.contract_id
          AND r.domain = l.domain
          AND {_REVIEW_ROW_SQL.replace("d.", "r.")}
          AND NOT EXISTS (
              SELECT 1
                FROM venue_determination f
               WHERE f.requested_ticker = r.requested_ticker
                 AND f.domain = r.domain
                 AND {_FINAL_ROW_SQL.replace("d.", "f.")}
                 AND f.fetched_at > r.fetched_at
          )
   )"""
_UNCAPTURED_SETTLED = f"""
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
          AND d.domain = l.domain
          AND {_USABLE_SQL}
          AND {_FINALIZED_SQL}
   )
   AND {_OUTSTANDING_REVIEW_START_SQL} IS NULL
 GROUP BY l.contract_id, l.domain
 ORDER BY
       (SELECT max(d.fetched_at)
          FROM venue_determination d
         WHERE d.requested_ticker = l.contract_id
           AND d.domain = l.domain) ASC NULLS FIRST,
       newest_settled_at DESC
 LIMIT %s
"""

# A FINALIZED market is asked AGAIN (#2396, R4 B8). The venue's rulebook provides for a
# post-settlement "expiration value adjustment" (Rule 5.17(g)(3)) and names no time limit,
# and whether the API's ``result`` then changes is unverified, so a finalized verdict is
# not treated as fixed forever: the same capture path re-asks it, at most once per
# ``asked_before`` interval, while its settled row is inside the backfill's window. A
# later finalized answer that DIFFERS is then two disagreeing finalized captures, which
# ``venue_verdicts`` reports ``contradictory`` (and the agreement check
# ``captures_contradict``): visible, never resolved by recency. Rows are the ones
# ``_UNCAPTURED_SETTLED`` excludes (a usable finalized capture exists), least recently
# asked first.
#
# ONE DURABLE CLOCK (panel round 1): the window runs from the contract's FIRST usable
# finalized capture in this table (``_FIRST_FINALIZED_SQL``), the same anchor the
# in-process check reads (``first_finalized_at``). Never the ledger's ``settled_at``: a
# row settled on a ``determined`` verdict whose first finalized capture lands 40 days
# later would otherwise get no re-ask at all. A NULL anchor (never finalized) never
# matches the ``>=``.
_FIRST_FINALIZED_SQL = f"""(
       SELECT min(d.fetched_at)
         FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id
          AND d.domain = l.domain
          AND {_USABLE_SQL}
          AND {_FINALIZED_SQL}
   )"""
_FINALIZED_DUE_FOR_REASK = f"""
SELECT l.contract_id, MAX(l.settled_at) AS newest_settled_at
  FROM alpha_event_ledger l
 WHERE l.domain = %s
   AND l.settled_at IS NOT NULL
   AND NOT COALESCE(l.is_backtest, FALSE)
   AND {_FIRST_FINALIZED_SQL} >= %s
   AND COALESCE({_OUTSTANDING_REVIEW_START_SQL} < %s, TRUE)
   AND NOT EXISTS (
       SELECT 1
         FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id
          AND d.domain = l.domain
          AND d.fetched_at > %s
   )
 GROUP BY l.contract_id, l.domain
 ORDER BY
       (SELECT max(d.fetched_at)
          FROM venue_determination d
         WHERE d.requested_ticker = l.contract_id
           AND d.domain = l.domain) ASC,
       newest_settled_at DESC
 LIMIT %s
"""


_REVIEW_DUE_FOR_REASK = f"""
SELECT l.contract_id, MAX(l.settled_at) AS newest_settled_at
  FROM alpha_event_ledger l
 WHERE l.domain = %s
   AND l.settled_at IS NOT NULL
   AND NOT COALESCE(l.is_backtest, FALSE)
   AND {_OUTSTANDING_REVIEW_START_SQL} >= %s
   AND NOT EXISTS (
       SELECT 1
         FROM venue_determination d
        WHERE d.requested_ticker = l.contract_id
          AND d.domain = l.domain
          AND d.fetched_at > %s
   )
 GROUP BY l.contract_id, l.domain
 ORDER BY
       (SELECT max(d.fetched_at)
          FROM venue_determination d
         WHERE d.requested_ticker = l.contract_id
           AND d.domain = l.domain) ASC,
       newest_settled_at DESC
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
    #: Tickers the venue answered with a non-empty `result`, a confirmed attachment
    #: AND a ``finalized`` status — captures that can never change and need never be
    #: re-asked. A ticker the venue has NOT settled yet is deliberately absent:
    #: treating "no verdict yet" as terminal would leave the contract
    #: permanently uncaptured the moment it did settle. So is a ``determined`` one
    #: (#2326 round 2): its result can still move, and retiring it in-process meant
    #: the backfill's "ask until finalized" happened only after a restart, while the
    #: 24h fallback settled on the one answer we had stopped re-reading.
    terminal_tickers: set[str] = field(default_factory=set)


class DeterminationStore:
    """INSERT-only writer for ``venue_determination`` (or, with ``table=``, the other
    allowlisted determination table; #2676)."""

    def __init__(self, db: _DbLike | None = None, *, table: str = VENUE_TABLE) -> None:
        self._table = _checked_table(table)
        self._insert = _INSERT_BY_TABLE[self._table]
        self._db_explicit = db

    @property
    def table(self) -> str:
        """The determination table this store appends to."""
        return self._table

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
                self._insert,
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
                    determination.venue_settlement_value,
                    determination.venue_rules_primary,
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
            # And only once the venue has FINALIZED it: the Python mirror of
            # `_FINALIZED_SQL` (``lower()``, no trim — the SQL does not trim either).
            if (
                recorded
                and determination.is_usable
                and (determination.venue_status or "").lower() == "finalized"
            ):
                summary.terminal_tickers.add(determination.requested_ticker)
        return summary


def uncaptured_settled_tickers(
    domain: str,
    *,
    since: datetime,
    limit: int,
    db: _DbLike | None = None,
) -> list[str]:
    """Settled ledger contracts with no usable FINALIZED determination — the BACKFILL set.

    A ``determined`` capture has a result but is not final, so its contract is asked
    about again until the venue finalizes it (#2325); see ``_FINALIZED_SQL``.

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


def finalized_due_for_reask(
    domain: str,
    *,
    finalized_since: datetime,
    review_since: datetime,
    asked_before: datetime,
    limit: int,
    db: _DbLike | None = None,
) -> list[str]:
    """Settled contracts the venue has FINALIZED, first at or after ``finalized_since`` and
    last asked before ``asked_before``: the re-ask set (#2396; see
    ``_FINALIZED_DUE_FOR_REASK``), in its persisted least-recently-asked order. A ticker
    under an outstanding review that started at or after ``review_since`` is the review
    arm's, so it is left out; past that bound the re-ask arm owns it again (the ownership
    rule above ``_UNCAPTURED_SETTLED``). Venue identifiers to ASK about, never answers.
    Fail-soft like :func:`uncaptured_settled_tickers`: any error returns ``[]``."""
    if limit <= 0:
        return []
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return []
        rows = handle.fetch_all_dicts(
            _FINALIZED_DUE_FOR_REASK,
            (domain, finalized_since, review_since, asked_before, int(limit)),
        )
    except Exception:  # noqa: BLE001 — a backfill lookup must never break a settle
        logger.warning("finalized_due_for_reask: lookup failed (domain=%s)", domain, exc_info=True)
        return []
    return [str(r["contract_id"]) for r in rows if r.get("contract_id")]


def review_due_for_reask(
    domain: str,
    *,
    review_since: datetime,
    asked_before: datetime,
    limit: int,
    db: _DbLike | None = None,
) -> list[str]:
    """Settled contracts under an OUTSTANDING outcome review that are due a re-ask
    (#2394 panel G4; see ``_REVIEW_DUE_FOR_REASK``), least recently asked first. Venue
    identifiers to ASK about, never answers. Fail-soft: any error returns ``[]``."""
    if limit <= 0:
        return []
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return []
        rows = handle.fetch_all_dicts(
            _REVIEW_DUE_FOR_REASK, (domain, review_since, asked_before, int(limit))
        )
    except Exception:  # noqa: BLE001 — a backfill lookup must never break a settle
        logger.warning("review_due_for_reask: lookup failed (domain=%s)", domain, exc_info=True)
        return []
    return [str(r["contract_id"]) for r in rows if r.get("contract_id")]


# The TIMING of each OUTSTANDING outcome review among ``tickers`` (#2394 round 2 H3): its
# first outstanding review capture (the episode's start, from which
# ``VENUE_SETTLEMENT_BOUND`` runs) and the ticker's last capture of any kind (the 24 h
# cadence runs from it). The same chronology, and the same domain scope, as
# ``_REVIEW_DUE_FOR_REASK`` (grouped by ``r.domain`` too, which its last-capture subquery
# reads: one value under ``r.domain = %s``). It is read for EVERY capture candidate, so the
# review's rule holds whichever arm offers the ticker: an open contract, the review arm, or
# the re-ask arm past the bound (the ownership rule above ``_UNCAPTURED_SETTLED``).
_OUTSTANDING_REVIEW_TIMING = f"""
SELECT r.requested_ticker AS ticker,
       min(r.fetched_at) AS first_review_at,
       (SELECT max(x.fetched_at)
          FROM venue_determination x
         WHERE x.requested_ticker = r.requested_ticker
           AND x.domain = r.domain) AS last_capture_at
  FROM venue_determination r
 WHERE r.requested_ticker = ANY(%s)
   AND r.domain = %s
   AND {_REVIEW_ROW_SQL.replace("d.", "r.")}
   AND NOT EXISTS (
       SELECT 1
         FROM venue_determination f
        WHERE f.requested_ticker = r.requested_ticker
          AND f.domain = r.domain
          AND {_FINAL_ROW_SQL.replace("d.", "f.")}
          AND f.fetched_at > r.fetched_at
   )
 GROUP BY r.requested_ticker, r.domain
"""


def outstanding_review_timing(
    tickers: Iterable[str], *, domain: str, db: _DbLike | None = None
) -> dict[str, tuple[datetime, datetime]] | None:
    """``{ticker: (first outstanding review capture, last capture of any kind)}`` for the
    tickers under an OUTSTANDING outcome review (see ``_OUTSTANDING_REVIEW_TIMING``). A
    ticker with none is absent. None when the read FAILS: unknown, never "none"."""
    keys = sorted({str(t) for t in tickers if t})
    if not keys:
        return {}
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return None
        rows = handle.fetch_all_dicts(_OUTSTANDING_REVIEW_TIMING, (keys, domain))
        return {
            str(r["ticker"]): (r["first_review_at"], r["last_capture_at"])
            for r in rows
            if r.get("ticker")
            and isinstance(r.get("first_review_at"), datetime)
            and isinstance(r.get("last_capture_at"), datetime)
        }
    except Exception:  # noqa: BLE001 — a lookup must never break a settle
        logger.warning("outstanding_review_timing: lookup failed", exc_info=True)
        return None


_FIRST_FINALIZED_AT = f"""
SELECT d.requested_ticker AS ticker, min(d.fetched_at) AS first_finalized_at
  FROM venue_determination d
 WHERE d.requested_ticker = ANY(%s)
   AND {_USABLE_SQL}
   AND {_FINALIZED_SQL}
 GROUP BY d.requested_ticker
"""


def first_finalized_at(
    tickers: Iterable[str], *, db: _DbLike | None = None
) -> dict[str, datetime] | None:
    """Each ticker's FIRST usable finalized capture time, the durable anchor of its
    re-ask window (#2396; the same as ``_FIRST_FINALIZED_SQL``). A ticker with none is
    absent. None when the read FAILS: unknown, never "none"."""
    keys = sorted({str(t) for t in tickers if t})
    if not keys:
        return {}
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return None
        rows = handle.fetch_all_dicts(_FIRST_FINALIZED_AT, (keys,))
        return {
            str(r["ticker"]): r["first_finalized_at"]
            for r in rows
            if r.get("ticker") and isinstance(r.get("first_finalized_at"), datetime)
        }
    except Exception:  # noqa: BLE001 — a lookup must never break a settle
        logger.warning("first_finalized_at: lookup failed", exc_info=True)
        return None


# Each FINALIZED ticker's first usable finalized capture and its last capture of any
# kind, in ``domain``: the durable clock of a ticker that no ledger arm's SQL offers
# (the live trader's configured arm, 2026-10-18). Same anchor as ``_FIRST_FINALIZED_SQL``
# and the same "last capture of any kind" as ``_FINALIZED_DUE_FOR_REASK``'s NOT EXISTS,
# so a restart resumes the #2396 weekly clock instead of re-asking at once. A ticker
# never finalized is absent (HAVING).
def _finalized_capture_timing_sql(table: str) -> str:
    return f"""
SELECT d.requested_ticker AS ticker,
       min(d.fetched_at) FILTER (WHERE {_USABLE_SQL} AND {_FINALIZED_SQL})
           AS first_finalized_at,
       max(d.fetched_at) AS last_capture_at
  FROM {_checked_table(table)} d
 WHERE d.requested_ticker = ANY(%s)
   AND d.domain = %s
 GROUP BY d.requested_ticker
HAVING min(d.fetched_at) FILTER (WHERE {_USABLE_SQL} AND {_FINALIZED_SQL}) IS NOT NULL
"""


_FINALIZED_CAPTURE_TIMING = _finalized_capture_timing_sql(VENUE_TABLE)
#: The two statements a capture reaches, per allowlisted table. The default's entries ARE
#: the module constants above (the same objects), so its SQL is byte-identical to the text
#: every existing caller and pin knows.
_INSERT_BY_TABLE: dict[str, str] = {
    t: (_INSERT if t == VENUE_TABLE else _insert_sql(t)) for t in DETERMINATION_TABLES
}
_FINALIZED_CAPTURE_TIMING_BY_TABLE: dict[str, str] = {
    t: (_FINALIZED_CAPTURE_TIMING if t == VENUE_TABLE else _finalized_capture_timing_sql(t))
    for t in DETERMINATION_TABLES
}


def finalized_capture_timing(
    tickers: Iterable[str],
    *,
    domain: str,
    db: _DbLike | None = None,
    table: str = VENUE_TABLE,
) -> dict[str, tuple[datetime, datetime]] | None:
    """``{ticker: (first usable finalized capture, last capture of any kind)}`` for the
    tickers the store holds FINALIZED in ``domain`` (``_FINALIZED_CAPTURE_TIMING``). A
    ticker with no finalized capture is absent. None when the read FAILS: unknown,
    never "not finalized".

    ``table`` (#2676) picks which allowlisted determination table is read; anything else
    raises ValueError before any read. Default ``venue_determination``, byte-identical
    SQL."""
    sql = _FINALIZED_CAPTURE_TIMING_BY_TABLE[_checked_table(table)]
    keys = sorted({str(t) for t in tickers if t})
    if not keys:
        return {}
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return None
        rows = handle.fetch_all_dicts(sql, (keys, domain))
        return {
            str(r["ticker"]): (r["first_finalized_at"], r["last_capture_at"])
            for r in rows
            if r.get("ticker")
            and isinstance(r.get("first_finalized_at"), datetime)
            and isinstance(r.get("last_capture_at"), datetime)
        }
    except Exception:  # noqa: BLE001 — a lookup must never break a settle
        logger.warning("finalized_capture_timing: lookup failed", exc_info=True)
        return None


@dataclass(frozen=True)
class VenueVerdicts:
    """What the venue has said about a set of tickers — and every way it failed to.

    Four outcomes per ticker, kept apart on purpose, because collapsing any two of
    them is how a scoring population fills with verdicts nobody checked:

    * in ``decided`` — usable captures that agree on one readable ``yes``/``no``.
      Where any capture is ``finalized``, only the finalized captures count (#2325);
      a verdict resting only on ``determined`` captures is ALSO listed in
      ``unfinalized``;
    * in ``contradictory`` — the counted captures disagree. Never resolved by
      recency, and resolved by finality only in the one direction the venue itself
      defines: a ``determined`` capture that differs from a later ``finalized`` one is
      the venue's restatement. Finalized captures that disagree with each other are a
      contradiction, because a capture defect is indistinguishable from a restatement
      there, so the caller is told, not guessed at;
    * in ``unreadable`` — usable captures the venue gave a value we cannot score
      (anything that is not ``yes``/``no``). Separate from ``contradictory`` because
      one unreadable answer is not a disagreement, and separate from absence because
      the venue DID answer. Measured 2026-09-22: zero such rows exist in 5,713
      captures — the venue only ever writes ``''``, ``yes`` or ``no`` — so this is a
      guard against a venue that changes, not a path anything travels today;
    * in ``under_review`` — the venue put the market under OUTCOME REVIEW (a capture at
      ``disputed`` or ``amended``, Rule 7.1) and no LATER ``finalized`` capture has
      followed (#2394). A named block: never decided, never on the 24 h fallback, and
      never a contradiction or unreadable, whatever the pre-review captures say.
      RELEASED IS NOT SCOREABLE: once a later finalized capture follows, the ticker is
      classified from ALL its usable finalized captures, so finalized ``yes`` → review
      → finalized ``no`` is ``contradictory``, and a release with no usable finalized
      capture after the review (a finalized ``''``) is ``unreadable``;
    * in none of these — the venue has not ruled yet.

    ``lookup_failed`` is orthogonal to all four and is the one that bites. Without
    it, "the database did not answer" and "the venue has not ruled" are the same
    empty result, and a caller that eventually gives up waiting would give up on a
    verdict that exists and was merely unread. It is a fact about US, not the venue.
    """

    decided: dict[str, bool]
    contradictory: frozenset[str]
    unreadable: frozenset[str] = frozenset()
    lookup_failed: bool = False
    #: Decided tickers whose verdict rests ONLY on captures the venue reported as
    #: ``determined`` (not yet finalized), mapped to when the first of them was fetched.
    #: A verdict whose captures are neither ``finalized`` nor ``determined`` — a NULL or
    #: unexpected status — is withheld as unreadable instead: the cap is for a market
    #: the venue has DETERMINED, never for one whose state we cannot read. A
    #: ticker with any finalized capture is judged on its finalized captures alone and
    #: never appears here. See :func:`settleable` for what a settler may do with these.
    unfinalized: dict[str, datetime] = field(default_factory=dict)
    #: Tickers the venue FINALIZED at a price rather than yes/no: a "last fair price"
    #: settle (``result='scalar'``, #2393), mapped to what it paid a YES contract, in
    #: whole cents (``'0.9900'`` -> 99). Never in ``decided``: a 0.99 is not a yes, and
    #: the event Brier's one-YES partition cannot take it (tau's ruling, 2026-09-27).
    fractional: dict[str, int] = field(default_factory=dict)
    #: Tickers under the venue's outcome review with no later finalized capture
    #: (#2394): BLOCKED, and in none of the other sets.
    #:
    #: CLASSIFICATION ORDER, one outcome per ticker, the first match wins:
    #: ``under_review``; absent (only admitted rows and no review); a released review
    #: with no usable finalized capture after it -> ``unreadable``; ``contradictory``;
    #: ``fractional`` (#2393); ``unreadable``; ``decided`` (and ``unfinalized`` when the
    #: verdict is determined-only). So a market the venue settled at a price and then put
    #: under review is ``under_review``, never ``fractional``; once a later finalized
    #: capture releases it, its finalized captures decide again (a price -> ``fractional``).
    under_review: frozenset[str] = frozenset()


def settlement_value_cents(value: object) -> int | None:
    """The venue's ``settlement_value_dollars`` as WHOLE cents, or ``None`` (#2393).

    Exact or nothing, never a float. Accepted: a string that is a Decimal of a whole
    number of cents in [0, 1], trailing zeros fine (``'0.9900'`` -> 99, ``'1.0000'`` ->
    100, ``'0'`` -> 0). Refused: more precision than a cent (``'0.995'``), out of range
    (``'1.01'``, ``'-0.01'``), empty, padded, non-numeric, not finite, or not a string.
    A refused value leaves its capture unreadable, never rounded into a payout.

    EXACT, not merely Decimal (#2393 round 1, F4): ``Decimal(value)`` is exact, but
    ``dollars * 100`` rounds to the context's 28 digits, which made
    ``'0.99000000000000000000000000000001'`` read as 99. So whole-cent-ness is decided in
    integers, from the Decimal's own coefficient and exponent. Exponent notation is
    accepted when exact (``'9.9E-1'`` -> 99).
    """
    # An empty string needs no test of its own: Decimal("") raises InvalidOperation below.
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        dollars = Decimal(value)
    except InvalidOperation:
        return None
    # Decimal comparison is exact, so the range check needs no context either.
    if not dollars.is_finite() or not Decimal(0) <= dollars <= Decimal(1):
        return None
    _sign, digits, exponent = dollars.as_tuple()
    if not any(digits):
        return 0  # any spelling of zero ('0', '0.0000', '0E+5')
    shift = int(exponent) + 2  # cents = coefficient * 10**shift; <= 2, since 0 < dollars <= 1
    if shift >= 0:
        # At most 3 digits here (a coefficient times 10**exponent, exponent >= -2, is <= 1).
        scale: int = 10**shift  # shift >= 0, so an int (typed: int ** int is Any to mypy)
        return int("".join(map(str, digits))) * scale
    if -shift > len(digits):
        return None  # finer than a cent, and never a 10**huge for an extreme exponent
    # The digits past the cent must all be zero, checked BEFORE any int(): a coefficient
    # of thousands of digits ('0.99' then 5,000 zeros) is still 99, and int() of a string
    # past 4,300 digits raises (round 2). Only the cent digits (at most 3) are converted.
    kept, dropped = digits[:shift], digits[shift:]
    if any(dropped):
        return None
    return int("".join(map(str, kept)))


def venue_verdicts(
    tickers: Iterable[str],
    *,
    domain: str,
    db: _DbLike | None = None,
    as_of: datetime | None = None,
) -> VenueVerdicts:
    """The venue's own YES/NO for ``tickers`` — an ANSWER, unlike the query above.

    ``as_of`` (tz-aware) reads only the captures fetched at or before it, so the answer is
    what the venue had said BY that instant, and a later capture cannot move it (the
    weather live gate's look-1: a late leg captured days after the look must not change
    the look's event set). ``None``, every other caller, issues the statement unchanged.

    This is the read half of ADR-031 for a consumer that wants to SETTLE on the venue's
    word rather than check its own against it. It is the only reader here that returns a
    verdict, so the honesty rules it keeps are worth stating:

    * **Attachment is part of the claim.** ``_USABLE_SQL`` requires the venue to have
      echoed back byte-identically the identifier we asked with. A correctly fetched
      answer about a differently-spelled market is a genuine record of the WRONG market,
      and copying it into a ledger stamped as the venue's word is the failure ADR-031
      §1.0 names. Joining on ``requested_ticker`` alone would admit exactly that.
    * **Contradictions are reported, not resolved — except by finality.** Captures that
      disagree land in ``contradictory``; nothing here picks the newer one. The one
      resolution is the venue's own: once it has FINALIZED a market, its finalized
      captures are the verdict and an earlier ``determined`` capture is superseded
      (#2325).
    * **Unreadable is not absent and not a disagreement.** A usable capture the venue
      filled with something other than ``yes``/``no`` lands in ``unreadable``. The test
      is applied HERE and not in the WHERE clause, because in SQL it would run before
      ``array_agg`` and delete the row from a ticker that also holds a readable one —
      which read as unanimous and settled.
    * **Absence is absence.** A ticker the venue has not yet ruled on is missing from
      all three sets. It is never defaulted to NO — "we could not decide" and "it
      settled NO" are different facts, and collapsing them is how a scoring population
      fills with fabricated verdicts.

    **Failure is not absence either, and this is the one that bit.** An earlier revision
    of this docstring said: "any error returns empty sets, so every caller sees 'no
    verdict yet' and settles nothing. A dead lookup can only withhold settlements, never
    invent one." The first sentence was accurate and the second did not follow from it.
    A caller that treats absence as "not yet" eventually stops waiting — and then a
    database error reads as the venue having no verdict, for a verdict that exists and
    was merely unread. Three external reviewers found this independently. So an error
    sets ``lookup_failed`` and leaves every set empty, and callers are expected to branch
    on it BEFORE any timeout logic: it is a fact about us, not about the venue.
    """
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError(f"venue_verdicts: as_of must be tz-aware, got {as_of!r}")
    keys = [str(t) for t in dict.fromkeys(tickers) if t]
    if not keys:
        return VenueVerdicts(decided={}, contradictory=frozenset())

    decided: dict[str, bool] = {}
    conflicted: set[str] = set()
    illegible: set[str] = set()
    unfinalized: dict[str, datetime] = {}
    fractional: dict[str, int] = {}
    reviewed: set[str] = set()
    try:
        handle = db if db is not None else DeterminationStore()._db
        if handle is None:
            return VenueVerdicts(decided={}, contradictory=frozenset(), lookup_failed=True)
        if as_of is None:
            rows = handle.fetch_all_dicts(_VERDICTS_FOR_TICKERS, (domain, keys))
        else:
            rows = handle.fetch_all_dicts(_VERDICTS_FOR_TICKERS_AS_OF, (domain, keys, as_of))
        # The row loop is INSIDE the try on purpose. It was outside, and the contract
        # this function advertises — "a verdict lookup must never break a settle" — was
        # then only true of the query, not of reading its result. A driver that hands
        # back a shape this does not expect would have unwound through the settler and
        # taken the whole sweep with it.
        for row in rows:
            # PER ROW, so that one unreadable row cannot impersonate a dead database.
            # The outer handler below reports `lookup_failed`, which makes the settler
            # pend its entire batch and skip the give-up window — correct for a query
            # or cursor failure, and catastrophic for a single bad row, because row
            # data is persistent: the same row raises on every sweep and the whole
            # weather book stalls until someone restarts the process AND changes code.
            # Four reviewers raised this independently; two others judged the loop body
            # total and the risk acceptable. Both are right about different things, so
            # the split keeps the outer handler for iteration failures (a lazy cursor
            # dying mid-loop IS a lookup failure) and confines a row to itself.
            ticker = ""
            try:
                ticker = str(row.get("ticker") or "")
                if not ticker:
                    continue
                # OUTCOME REVIEW FIRST (#2394): a review with no LATER finalized capture
                # blocks whatever the captures before it said (a determined verdict, a
                # finalized one, a contradiction). Equal instants are not "later".
                review_at, final_at = row.get("last_review_at"), row.get("last_final_at")
                if review_at is not None and (final_at is None or not final_at > review_at):
                    reviewed.add(ticker)
                    continue
                # Only ADMITTED rows (a finalized capture with no result, say) and no
                # review: no usable capture, so absent, exactly as before they were
                # admitted (the R4 B11 shape). A fake's row without the key is usable.
                if review_at is None and not row.get("any_usable", True):
                    continue
                # `strip()` is the call doing real work here, not `lower()`: `DISTINCT`
                # is byte-exact, so `'yes'` and `' yes '` aggregate as TWO elements and
                # would read as a contradiction without it. SQL's `lower()` normalises
                # before `DISTINCT` and decides nothing about which rows come back —
                # the WHERE clause does no case comparison at all. Python's `lower()`
                # is therefore redundant against today's query and kept as insurance
                # against a future one; an earlier comment here had this backwards and
                # would have led a reader to delete `strip()` as the redundant one.
                # FINALIZED CAPTURES ARE AUTHORITATIVE (#2325). Where the venue has
                # finalized a market, only those captures are its verdict: an earlier
                # `determined` capture that differs is a restatement the venue has
                # since made, not a contradiction to refuse. Where it has not, the
                # verdict rests on `determined` captures and is reported as such in
                # `unfinalized` — decided, but not yet final.
                final = {str(v).strip().lower() for v in (row.get("final_verdicts") or [])}
                # Read BEFORE the `pop()` below, which empties whichever set `verdicts`
                # names — `final` itself when the verdict is final. The first run of the
                # finality tests caught `if not final:` read after the pop: every
                # finalized verdict then looked unfinalized.
                is_final = bool(final)
                # A RELEASED review needs a USABLE finalized capture after it: the
                # committee's word. Released only by a later finalized '' (or one with
                # no usable result), the venue finalized but said nothing we can score,
                # so never the pre-review verdict (a determined one, or a finalized one
                # from before the review).
                usable_final_at = row.get("last_usable_final_at")
                if review_at is not None and not (
                    usable_final_at is not None and usable_final_at > review_at
                ):
                    illegible.add(ticker)
                    continue
                verdicts = final or {
                    str(v).strip().lower() for v in (row.get("determined_verdicts") or [])
                }
                if len(verdicts) > 1:
                    conflicted.add(ticker)
                    continue
                # A "last fair price" settle (#2393): the venue FINALIZED the market at a
                # price, not yes/no. It is fractional only when the finalized scalar
                # captures' recorded values all parse EXACTLY to one whole-cent price in
                # [0, 100]. The query drops NULLs, so a pre-073 NULL beside a value is "not
                # recorded" and the value stands (99); NULLs only (no value at all), two
                # distinct parsed cent values, a value that does not parse (excess
                # precision included) or a determined-only scalar stay unreadable, named,
                # below. Finality is the query's: `final_scalar_values` aggregates FINALIZED
                # captures only, so a determined-only scalar carries none.
                if verdicts == {"scalar"}:
                    # Unanimity is over the PARSED cents (round 1, F5): '0.99' and '0.9900'
                    # are one price. A member that does not parse keeps None in the set, so
                    # the capture stays unreadable (fail closed).
                    parsed = {
                        settlement_value_cents(v) for v in row.get("final_scalar_values") or []
                    }
                    cents = next(iter(parsed)) if len(parsed) == 1 else None
                    if cents is not None:
                        fractional[ticker] = cents
                        continue
                # Empty when every usable capture is at some OTHER status (NULL,
                # `active`, `closed`): the venue answered, but not with a settled
                # verdict. Withheld as illegible, never ignored — the agreement check
                # reads the same captures as unreadable.
                if not verdicts or not verdicts <= {"yes", "no"}:
                    illegible.add(ticker)
                    continue
                decided[ticker] = verdicts.pop() == "yes"
                if not is_final:
                    first_seen = row.get("first_unfinalized_at")
                    if not isinstance(first_seen, datetime):
                        # Determined captures with no readable capture time — not
                        # reachable through the query (`fetched_at` is NOT NULL), so a
                        # guard against a driver or schema change. The cap cannot
                        # apply without it, so the verdict is withheld rather than
                        # treated as final or as already overdue.
                        del decided[ticker]
                        illegible.add(ticker)
                        continue
                    unfinalized[ticker] = first_seen
            except Exception:  # noqa: BLE001 — one bad row is not a dead database
                logger.warning(
                    "venue_verdicts: could not read a determination row (domain=%s, "
                    "ticker=%r) — withholding that ticker and continuing",
                    domain,
                    ticker,
                    exc_info=True,
                )
                if ticker:
                    illegible.add(ticker)
    except Exception:  # noqa: BLE001 — a verdict lookup must never break a settle
        logger.warning("venue_verdicts: lookup failed (domain=%s)", domain, exc_info=True)
        return VenueVerdicts(decided={}, contradictory=frozenset(), lookup_failed=True)

    return VenueVerdicts(
        decided=decided,
        contradictory=frozenset(conflicted),
        unreadable=frozenset(illegible),
        unfinalized=unfinalized,
        fractional=fractional,
        under_review=frozenset(reviewed),
    )


#: How long a verdict the venue has DETERMINED but not yet FINALIZED waits for finality
#: before a settler takes it anyway. Operator decision 2026-09-24 (#2325): safety first,
#: with a cap. Measured the same day, 1,902 of 1,920 usable weather captures were already
#: finalized at the first capture that carried a result — waiting costs nothing for
#: ~99% of markets — and how often a result changes between the two states was
#: unmeasured (no market had ever been captured in both). The cap exists so a market
#: that never shows `finalized` cannot hold a position open forever.
UNFINALIZED_MAX_WAIT = timedelta(hours=24)

#: The latest a weather market's venue verdict may still become FINAL, measured from the END
#: (UTC) of the market's TARGET DAY, the day the ticker names. tau's ruling 2026-09-27, one
#: constant shared by R3's NOT_FINAL cut (``scripts/check_r3.py``) and sibyl-26's B4
#: re-capture (the venue may hold an expiration for a revision). Why 10 days, not the
#: venue's "one week" plus a day: the archive walk pinned in
#: ``tests/unit/reality/fixtures/kxhigh_settlement_lag.csv`` (fetched 2026-09-27T17:56Z)
#: has 17 of 3,415 KX-era daily-high events settled more than 24 h after the target day's
#: end, the longest 211.11 h (~8.8 days, KXHIGHMIA-26APR11), so a 192 h bound would fail
#: real venue behaviour. (The R4 research's walk ~3.5 h earlier counted 3,414: one event
#: settled in between, and the tail is the same.) The 211.11 h is measured from the SAME
#: anchor this bound uses, the target day's UTC end: the CSV header defines ``lag_hours``
#: as ``latest_settlement_ts - (target_date + 1 day, 00:00 UTC)``. So the ~1.2 days of
#: margin are real, not an artefact of two anchors. REVISIT: re-measure and restate this
#: if any finalization lands later than 9 days after the target day's end.
VENUE_SETTLEMENT_BOUND = timedelta(days=10)


def past_venue_settlement_bound(day_end: datetime | None, at: datetime) -> bool | None:
    """Has the venue's time to finalize a market run out at ``at``, given the END (UTC) of
    its target day? None: no day end (the ticker names no day), so no bound can be placed.
    The ONE comparison against the bound, shared by the weather settler and
    ``scripts/check_r3.py`` (#2395). The day end comes from
    ``sibyl.domains.weather.parser.target_day_end``: this package may not import the
    ticker parser (ADR-031 §1.0, ``tests/unit/reality/test_independence.py``)."""
    return None if day_end is None else at > day_end + VENUE_SETTLEMENT_BOUND


#: The settle reasons a settler writes for a verdict copied from the venue. Both mean
#: "inherited"; the second says the copy was taken before the venue finalized it.
SETTLE_REASON_FINAL = "venue_determination"
SETTLE_REASON_UNFINALIZED = "venue_determined_unfinalized"
INHERITED_SETTLE_REASONS = frozenset({SETTLE_REASON_FINAL, SETTLE_REASON_UNFINALIZED})
#: The venue's "last fair price" settle (#2393), a price in ``VenueVerdicts.fractional``.
#: NOT an inherited yes/no and not in the set above: it books a HELD position at the
#: venue's price and labels nothing. A record-only row on such a cell is excluded under
#: this name, never settled with a fabricated or NULL outcome; the scorer excludes its
#: event under the same name.
SETTLE_REASON_FRACTIONAL = "venue_fractional_settle"


def settleable(verdicts: VenueVerdicts, ticker: str, *, now: datetime) -> tuple[bool, str] | None:
    """``(outcome, settle_reason)`` if a settler may act on ``ticker``'s verdict at
    ``now``, else ``None`` — the ONE place the finality policy lives (#2325).

    A finalized verdict settles at once as ``venue_determination``. A verdict resting
    only on ``determined`` captures waits until ``UNFINALIZED_MAX_WAIT`` after its
    first capture, then settles as ``venue_determined_unfinalized`` — visible, never
    silent, and corrected by ``scripts/remediate_weather_from_venue.py`` if the venue
    finalizes differently. No verdict at all is ``None``, as it always was; the wait
    for THAT is the caller's. A ticker under the venue's outcome review is never
    settleable (#2394): checked first, whatever else a caller put in ``decided``.
    """
    if ticker in verdicts.under_review:
        return None
    outcome = verdicts.decided.get(ticker)
    if outcome is None:
        return None
    first_seen = verdicts.unfinalized.get(ticker)
    if first_seen is None:
        return outcome, SETTLE_REASON_FINAL
    if now - first_seen >= UNFINALIZED_MAX_WAIT:
        return outcome, SETTLE_REASON_UNFINALIZED
    return None
