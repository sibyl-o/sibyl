"""Append-only paper-trading ledger event log (ADR-013 phase 2, SHADOW).

The 2026-05-30 P&L audit found no canonical source of truth for paper money.
ADR-013's cure is one append-only event log (`paper_ledger_events`, migration
028) from which all money figures are derived. This module is **phase 2**: it
provides the producer (`append_*`), the fold (`fold_to_tracker`), and the
shadow assert (`fold_matches_tracker`) — but **switches no authority**. The
live system keeps writing `PnLTracker` JSON checkpoints exactly as before; the
log runs alongside so we can validate that a fold of the log reproduces the
live tracker's cash / realized / positions before any cutover.

Design:
- **Idempotency** — every append carries an ``idempotency_key`` and the table
  has ``UNIQUE(domain, account, idempotency_key)``. Writes use
  ``ON CONFLICT DO NOTHING``: settlement replays, mirror calls, and crash
  double-fires are no-ops. This is the single guard whose absence is the
  audit's root cause.
- **Fail-soft** — PG unavailable ⇒ ``append_*`` is a no-op and ``load_events``
  returns ``[]``. The shadow path must never break the trader.
- **Fold** — replays all four event types into a fresh :class:`PnLTracker`
  using the SAME methods the live path uses — ``fill`` → ``record_fill``,
  ``settlement`` → ``settle_contract``, ``adjustment`` → ``record_adjustment``
  (equities notional book), ``mtm`` → ``record_mtm`` (futures daily variation)
  — so the fold and the live tracker can only diverge if an event is missing
  or mis-recorded (exactly what the shadow assert surfaces).
- **Seed** — ``seed_events_from_tracker`` backfills an empty log to reproduce a
  book's CURRENT state at soak start: the open FIFO lots as ``fill`` events
  plus ONE ``adjustment`` carrying the tracker's accumulated realized. Because
  the tracker invariant ``cash + open_cost - realized == initial`` is
  fee-independent, that single realized baseline makes the fold reproduce the
  tracker's cash AND realized exactly — without it a seeded fold reports
  ``-realized`` on both deltas and fails the soak's cutover gate.
"""

from __future__ import annotations

import enum
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

logger = logging.getLogger(__name__)

__all__ = [
    "domain_from_checkpoint_path",
    "AppendOutcome",
    "LedgerEvent",
    "idempotency_key",
    "append_event",
    "reseed_events",
    "reseed_count_for_book",
    "list_quarantine_batches",
    "restore_quarantined_batch",
    "RESEED_REASON_OPERATOR",
    "load_events",
    "load_events_strict",
    "fold_to_tracker",
    "fold_matches_tracker",
    "fold_realized_matches",
    "reconcile_on_boot",
    "seed_events_from_tracker",
    "BANKROLL_CONTRACT_ID",
    "RESTATEMENT_KEY_SUFFIX",
    "InFlightAction",
    "is_checkpoint_keyed",
    "in_flight_keys",
    "checkpoint_in_flight",
    "checkpoint_keyed_keys",
    "BANKROLL_RESEED_KEY_MARK",
    "seed_realized_baseline",
    "seed_genesis_marker",
    "fold_with_synthetic_fees",
]


@dataclass(frozen=True)
class LedgerEvent:
    """One row of ``paper_ledger_events`` (ADR-013 §1)."""

    domain: str
    event_type: str  # fill | settlement | mtm | adjustment
    contract_id: str
    side: str
    quantity: int
    price_cents: int
    occurred_at: datetime
    idempotency_key: str
    account: str = "paper"
    fee_cents: int = 0
    multiplier: int = 1
    realized_pnl_cents: int | None = None
    trace_id: str | None = None


#: The contract id of a bankroll re-seed's audit row (#2358). Not a market.
BANKROLL_CONTRACT_ID = "_BANKROLL_"
#: Suffix that turns a settlement's idempotency key into its restatement's key (#2358).
RESTATEMENT_KEY_SUFFIX = ":venue_restatement"
#: The mark every bankroll re-seed key carries: ``<book>:bankroll_reseed:<action>`` (#2358).
BANKROLL_RESEED_KEY_MARK = ":bankroll_reseed:"


class InFlightAction(RuntimeError):
    """The log holds an operator action's rows that the checkpoint has not booked.

    Raised instead of building a seed that would quarantine them: a re-seed from a
    checkpoint that never took an action's rows UNDOES the action (#2358 round 3,
    F1: the boot healer rebuilt a restated ledger from the unrestated checkpoint,
    and the re-plan then found nothing to restate).
    """

    def __init__(self, keys: Sequence[str]) -> None:
        self.keys = tuple(keys)
        super().__init__(
            f"{len(self.keys)} checkpoint-keyed row(s) in the log are not booked in the "
            f"checkpoint (an operator action is in flight): {', '.join(self.keys)}"
        )


def is_checkpoint_keyed(ev: LedgerEvent) -> bool:
    """A row the checkpoint books BY KEY (``PnLTracker.applied_adjustment_keys``).

    Two kinds, both written by the #2358 restatement: a settle's restatement (an
    ``adjustment`` keyed ``<settle key>:venue_restatement``) and a bankroll re-seed's
    audit row (an ``adjustment`` on ``_BANKROLL_``). No other producer keys an
    adjustment into the checkpoint.
    """
    return ev.event_type == "adjustment" and (
        ev.contract_id == BANKROLL_CONTRACT_ID
        or ev.idempotency_key.endswith(RESTATEMENT_KEY_SUFFIX)
    )


def in_flight_keys(log: Sequence[LedgerEvent], tracker: PnLTracker) -> list[str]:
    """The checkpoint-keyed rows of ``log`` that ``tracker`` has NOT booked, sorted.

    Empty means no operator action is in flight. Non-empty means the ledger is ahead
    of the checkpoint by an action's rows (a kill or a refusal between the ledger
    write and the checkpoint write): nothing may re-seed over them and no book may
    run on that checkpoint until the action is resumed or finished.
    """
    booked = tracker.applied_adjustment_keys
    return sorted({ev.idempotency_key for ev in log if is_checkpoint_keyed(ev)} - set(booked))


def checkpoint_in_flight(tracker: PnLTracker) -> list[str]:
    """The CHECKPOINT side of an action in flight: the booked restatement keys, when the
    checkpoint has booked restatements (the action's first checkpoint write) and no bankroll
    re-seed yet. Empty otherwise. No database read.

    The ledger side (:func:`in_flight_keys`) sees an action whose LEDGER is ahead of the
    checkpoint (S1, S4). Once the checkpoint has caught up (S2, after CAS#1) or the ledger
    was re-baselined (S3, paper-weather after P1), every keyed row is booked and the
    ledger side is blind, but the checkpoint still says so: restatements, no deposit.
    The action's re-seed row is always booked at completion (a 0c one when no deposit is
    needed), so it is the completion marker.

    Per BOOK, not per action: once this action's re-seed is booked, a LATER restatement
    action's first checkpoint write would not be seen here (no worse than without it; a
    per-action marker would need a key written before the action's first write).
    """
    booked = tracker.applied_adjustment_keys
    restated = sorted(k for k in booked if k.endswith(RESTATEMENT_KEY_SUFFIX))
    if restated and not any(BANKROLL_RESEED_KEY_MARK in k for k in booked):
        return restated
    return []


def checkpoint_keyed_keys(
    domain: str, *, account: str = "paper", db: object | None = None
) -> set[str]:
    """The keys of a book's checkpoint-keyed rows (:func:`is_checkpoint_keyed`), read by a
    targeted query rather than the whole log. RAISES on a database error: the boot's
    in-flight-action check must tell an unreadable ledger from an empty one.

    The suffix is matched with ``right()``, never ``LIKE``: ``_`` is a LIKE wildcard and
    the suffix contains one.
    """
    if db is None:
        from sibyl.db import get_db

        db = get_db()
    with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            "SELECT idempotency_key FROM paper_ledger_events "
            "WHERE domain = %s AND account = %s AND event_type = 'adjustment' "
            "AND (contract_id = %s OR right(idempotency_key, %s) = %s)",
            (
                domain,
                account,
                BANKROLL_CONTRACT_ID,
                len(RESTATEMENT_KEY_SUFFIX),
                RESTATEMENT_KEY_SUFFIX,
            ),
        )
        return {row[0] for row in cur.fetchall()}


def domain_from_checkpoint_path(checkpoint_path: str | None) -> str | None:
    """``data/paper_crypto_state.json`` -> ``"crypto"``; anything ambiguous -> None.

    THE ONE implementation of this rule. It existed in four places
    (``live_trader._process_ledger_domain``, ``cli.factory``,
    ``scripts/paper_ledger_soak``, ``monitoring.portal_routes``), all spelled
    ``name.removeprefix("paper_").removesuffix("_state.json")``, and all wrong the
    same way — which is worse than one wrong copy, because producer and consumer
    AGREED on the wrong answer and nothing looked inconsistent.

    THE BUG: for ``paper_state.json`` the two affixes OVERLAP. ``removeprefix``
    leaves ``state.json``; ``removesuffix`` then finds no ``_state.json`` to strip
    and returns it unchanged. The literal string ``"state.json"`` became a DOMAIN.
    Measured on live gmk 2026-08-04: 257 crypto fills (136 KXETH + 121 KXBTC) filed
    under ``domain='state.json'``, invisible to every per-domain reader. A
    ``if book:`` truthiness guard does not catch it — ``"state.json"`` is truthy.

    So the check is on the MIDDLE SEGMENT, not on the affixes independently: a
    domain is what sits BETWEEN ``paper_`` and ``_state.json``, and if there is
    nothing between them there is no domain to infer. Returning None makes the
    caller fall back to per-contract resolution, which is a real answer; returning
    a plausible-looking string does not.

    Deliberately conservative about what it will infer. ``paper_state_weather_v2
    .json`` (the LIVE weather book) is ``paper_state_<X>``, not ``paper_<X>_state``,
    so it returns None rather than guessing ``weather_v2``. VERIFIED rather than
    assumed: the ledger holds 1,732 rows under ``weather`` and zero under any
    ``weather_v2``, so that book is already resolving per-contract and this returning
    None changes nothing for it.

    INFERENCE IS A FALLBACK, NOT THE CONTRACT. A domain is an identity and should be
    DECLARED — set ``ledger_domain`` in the book's config and this function is never
    consulted. Every name-based rule of this shape is a guess that happens to be
    right, and the failure mode is silent: the wrong guess is a plausible string, not
    an error. Deleting inference outright is the correct end state; it is left here
    only because not every book declares one yet, and a book that silently stops
    tagging is worse than one tagged by a rule that now refuses to guess.
    """
    if not checkpoint_path:
        return None
    name = Path(checkpoint_path).name
    prefix, suffix = "paper_", "_state.json"
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    # The affixes must not overlap: `len(prefix) + len(suffix)` characters have to
    # fit BEFORE there can be a middle. `paper_state.json` is 16 chars against a
    # 6+11=17 minimum, which is exactly how it slipped through two independent
    # affix checks.
    if len(name) <= len(prefix) + len(suffix):
        return None
    domain = name[len(prefix) : -len(suffix)]
    return domain or None


def idempotency_key(
    event_type: str,
    contract_id: str,
    occurred_at: datetime | str,
    discriminator: str = "",
) -> str:
    """Stable per-event identity = ``type|cid|occurred_at_iso|discriminator``.

    ``occurred_at`` accepts a ``datetime`` (isoformatted) OR a pre-formatted
    ``str`` — the latter lets a caller choose a coarser dedup granularity than
    the raw wall-clock (e.g. the equities residual book keys on the cycle DATE so
    overlapping same-day cycle invocations dedup; see #41).

    ``discriminator`` is the order_id for fills and the settle_id (or empty)
    for settlements — it disambiguates two events that share a contract +
    timestamp (e.g. two partial fills in the same poll cycle).
    """
    ts = occurred_at.isoformat() if isinstance(occurred_at, datetime) else str(occurred_at)
    return f"{event_type}|{contract_id}|{ts}|{discriminator}"


class AmbientDbWriteUnderTest(BaseException):
    """A test tried to write the ledger without injecting ``db=``.

    Deliberately a ``BaseException``, not an ``Exception``. Every caller of
    ``append_event`` wraps it in a bare ``except Exception`` ("shadow path must
    never break trading") — verified at all six call sites — and ``append_event``
    has one of its own. An ``Exception`` subclass would therefore be swallowed
    somewhere in that chain and the guard would be *silently inert*: exactly the
    failure mode it exists to prevent. ``BaseException`` passes through
    ``except Exception`` untouched and fails the test loudly.

    Why the guard is needed at all: ``append_event`` falls back to the ambient
    ``get_db()`` when no ``db=`` is passed. Under pytest that resolves to
    whatever the shell points at — on the production host, the production
    database. Because the write path is fail-soft, a misdirected write leaves no
    error; it surfaces weeks later as unexplained drift in a reconciliation gate.
    That is not hypothetical: a fabricated ``GOOG`` row carrying a test mock's
    ``close-goog`` order id reached production this way and was mistaken for a
    real accounting discrepancy.

    SCOPE — this blocks the *ambient fallback only*. It is not a database
    sandbox. ``append_event(event, db=get_db())`` still writes wherever that
    pool points, raw SQL against ``paper_ledger_events`` is untouched, and other
    helpers with their own ``get_db()`` fallback are unaffected. Nothing here
    protects a non-pytest process — a hand-run ``python scripts/…`` on the
    production host still uses the ambient pool, by design.
    """


def _forbid_ambient_db_under_test(db: object | None) -> None:
    """Refuse an ambient-pool ledger write while pytest is running in-process.

    Both conditions are load-bearing. ``PYTEST_CURRENT_TEST`` alone would let a
    stray exported variable arm a ``BaseException`` inside the live trading
    loop — the one thing the shadow path must never do. A production daemon
    never imports pytest, so requiring the module too makes an env-var leak
    inert. It also keeps the guard out of subprocesses, which inherit the
    variable but not the interpreter state.
    """
    if db is None and os.environ.get("PYTEST_CURRENT_TEST") and "pytest" in sys.modules:
        raise AmbientDbWriteUnderTest(
            "append_event() requires an explicit db= under pytest; the ambient "
            "get_db() fallback resolves to the production database. Pass the "
            "test pool (integration: the db fixture) or a fake."
        )


class AppendOutcome(enum.Enum):
    """Tri-state result of :func:`append_event` (#1799 panel round, fix 6).

    The old ``bool`` return conflated two opposite conditions under ``False``:

    * **DUPLICATE** — the row already existed and ``ON CONFLICT DO NOTHING``
      no-op'd. That is the idempotency contract WORKING (crash replays,
      staggered-process double-fires) and needs no attention.
    * **ERROR** — the write FAILED (PG down, SQL error). The event may be
      permanently missing from the log; a producer that cannot see this cannot
      warn, and the loss surfaces days later as the soak's fold<checkpoint
      mismatch with no breadcrumb pointing at the moment it happened.

    Truthiness is preserved for existing callers: ``INSERTED`` is truthy,
    ``DUPLICATE``/``ERROR`` are falsy — so ``if append_event(ev):``
    insert-counting (e.g. ``paper_ledger_seed``) behaves exactly as before.
    """

    INSERTED = "inserted"
    DUPLICATE = "duplicate"
    ERROR = "error"

    def __bool__(self) -> bool:
        return self is AppendOutcome.INSERTED


def append_event(event: LedgerEvent, *, db: object | None = None) -> AppendOutcome:
    """Append one event to the log, idempotently.

    Returns :class:`AppendOutcome`: ``INSERTED`` (a row was written),
    ``DUPLICATE`` (the ``(domain, account, idempotency_key)`` row already
    existed — the dedup contract working), or ``ERROR`` (the write failed —
    the event may be LOST; callers on the money path should log the key).
    Truthiness matches the old ``bool`` return (only ``INSERTED`` is truthy).

    Fail-soft: any DB error logs at debug and returns ``ERROR`` — the shadow
    producer must never break the trading path.

    Under pytest, an omitted ``db=`` raises :class:`AmbientDbWriteUnderTest`
    instead of resolving the ambient pool — see that class for why.
    """
    # Outside the try so the refusal happens before any connection is acquired.
    # (A BaseException would escape the handler below either way — the placement
    # is about not entering the transaction path at all, not about the catch.)
    _forbid_ambient_db_under_test(db)
    try:
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
            cur.execute(
                """
                INSERT INTO paper_ledger_events (
                    domain, account, event_type, contract_id, side, quantity,
                    price_cents, fee_cents, multiplier, realized_pnl_cents,
                    occurred_at, trace_id, idempotency_key
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (domain, account, idempotency_key) DO NOTHING
                """,
                (
                    event.domain,
                    event.account,
                    event.event_type,
                    event.contract_id,
                    event.side,
                    event.quantity,
                    event.price_cents,
                    event.fee_cents,
                    event.multiplier,
                    event.realized_pnl_cents,
                    event.occurred_at,
                    event.trace_id,
                    event.idempotency_key,
                ),
            )
            if cur.rowcount and cur.rowcount > 0:
                return AppendOutcome.INSERTED
            return AppendOutcome.DUPLICATE
    except Exception:
        logger.debug("paper_ledger append failed (shadow, fail-soft)", exc_info=True)
        return AppendOutcome.ERROR


def append_events_atomic(
    events: Sequence[LedgerEvent], *, db: object | None = None
) -> AppendOutcome:
    """Append a whole cycle's events in ONE transaction: all land, or none do.

    Why this exists (#1845). ``append_event`` opens its own transaction per
    call, so a producer that emits several events across a cycle and then
    refuses to advance its checkpoint on failure does NOT roll back cleanly:
    the emits that already succeeded are COMMITTED. The next cycle recomputes
    from fresh market data and may not reproduce those realizations at all,
    leaving the log holding events the book never took — fold ABOVE checkpoint.

    That is the DUPLICATE direction, and it is strictly worse than the shortfall
    it would be replacing: a shortfall can be closed with a stamped correction
    (#2007), while an over-count cannot be undone in an append-only log.

    Returns ``INSERTED`` if every event landed or deduped, ``ERROR`` if the
    transaction failed (in which case NOTHING was written). ``DUPLICATE`` is
    returned when every event was already present — a clean replay.

    Fail-soft like its single-event sibling: the shadow producer must never
    break the trading path. An empty sequence is ``DUPLICATE`` (nothing to do).
    """
    _forbid_ambient_db_under_test(db)
    if not events:
        return AppendOutcome.DUPLICATE
    try:
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        inserted = 0
        with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
            for event in events:
                cur.execute(
                    """
                    INSERT INTO paper_ledger_events (
                        domain, account, event_type, contract_id, side, quantity,
                        price_cents, fee_cents, multiplier, realized_pnl_cents,
                        occurred_at, trace_id, idempotency_key
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (domain, account, idempotency_key) DO NOTHING
                    """,
                    (
                        event.domain,
                        event.account,
                        event.event_type,
                        event.contract_id,
                        event.side,
                        event.quantity,
                        event.price_cents,
                        event.fee_cents,
                        event.multiplier,
                        event.realized_pnl_cents,
                        event.occurred_at,
                        event.trace_id,
                        event.idempotency_key,
                    ),
                )
                if cur.rowcount and cur.rowcount > 0:
                    inserted += 1
        return AppendOutcome.INSERTED if inserted else AppendOutcome.DUPLICATE
    except Exception:
        logger.debug("paper_ledger atomic append failed (shadow, fail-soft)", exc_info=True)
        return AppendOutcome.ERROR


#: The `reseed_reason` the AUTOMATIC boot healer stamps. Shared so the producer and
#: the recurrence counter cannot drift apart on a free-text string — the same class
#: of bug as the four-copy checkpoint parse this module already carries a scar from.
_RESEED_REASON_BOOT = "boot_drift"

#: The `reseed_reason` an OPERATOR reseed stamps. Deliberately distinct from
#: `_RESEED_REASON_BOOT`: `reseed_count_for_book` counts only automatic heals, so an
#: operator repairing a book after fixing its emitter must not consume the book's one
#: automatic heal and block the very recovery they are performing.
RESEED_REASON_OPERATOR = "operator_reseed"

#: The `reseed_reason` stamped on rows a RESTORE displaced. A restore replaces the
#: live log, so it preserves what it removes exactly as a reseed does — otherwise
#: undoing a reseed would itself be destructive.
_RESEED_REASON_RESTORE_SUPERSEDE = "restore_supersede"

#: Marks a reseed that displaced ZERO rows. Such a reseed still happened and must
#: still be counted, or the breaker never arms for the empty-log restore-gap case.
#: `orig_seq IS NULL` distinguishes it from a real displaced row.
_RESEED_MARKER_EVENT = "__reseed_marker__"


def reseed_count_for_book(
    domain: str,
    *,
    account: str = "paper",
    since_hours: float | None = None,
    db: object | None = None,
) -> int:
    """How many times this book's log has ALREADY been re-baselined.

    The recurrence counter behind the boot path's refuse-on-repeat rule. A first
    reseed has a known-benign explanation — the ``from_checkpoint`` restore gap
    documented in ``_shadow_reseed_on_boot``, where restored lots have no opening
    fill in the shadow log. A SECOND one does not: it means whatever produced the
    drift is still producing it, and healing again just deletes the next batch of
    evidence.

    Counts distinct reseed batches, not rows, so a book reseeded once with 200 rows
    reads as 1. ``since_hours`` bounds the window; None counts all of history.

    FAIL-SOFT TO ZERO, deliberately. Zero means "no prior reseed known", which
    PERMITS the heal — so a DB error or a missing table degrades to exactly today's
    behaviour rather than making every book permanently un-healable.

    That is only safe because the two mechanisms are LAYERED, and the layering is
    the point: :func:`reseed_events` quarantines unconditionally, so evidence
    survives a heal whether or not this counter can be read. This function adds the
    second property — stopping the LOOP — and losing it degrades the system to
    "preserves but keeps healing", not to "destroys". Fail-open on the counter
    would be the wrong call if the quarantine were conditional on it.
    """
    try:
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        # `reason = 'boot_drift'` ONLY. An operator running the reseed tool to
        # repair a book after fixing its emitter must NOT count as a prior
        # automatic heal — otherwise the fix itself arms the breaker and blocks
        # the one heal the book then needs.
        sql = (
            "SELECT count(DISTINCT reseed_batch_id) FROM paper_ledger_reseed_quarantine "
            "WHERE domain = %s AND account = %s AND reseed_reason = %s"
        )
        params: tuple[object, ...] = (domain, account, _RESEED_REASON_BOOT)
        if since_hours is not None:
            # `%s * interval '1 hour'`, NOT `make_interval(hours => %s)`.
            # `make_interval`'s `hours` parameter is int4; psycopg binds a Python
            # float as float8, float8->int4 is an assignment cast rather than an
            # implicit one, and function resolution fails outright:
            #   42883: function make_interval(hours => double precision) does not exist
            # That exception hit this function's fail-soft path and returned 0,
            # which PERMITS the heal — so the breaker was dead on arrival in
            # production while every unit test passed, because a fake DB does not
            # execute SQL. Five review legs found it independently. Multiplying an
            # interval takes a double and needs no cast.
            sql += " AND reseed_at > now() - (%s * interval '1 hour')"
            params = (*params, float(since_hours))
        with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
            cur.execute(sql, params)
            row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:  # noqa: BLE001 — a diagnostic must not break a book's boot
        logger.debug("reseed_count_for_book failed for %s/%s", domain, account, exc_info=True)
        return 0


def list_quarantine_batches(
    domain: str | None = None,
    *,
    account: str = "paper",
    db: object | None = None,
) -> list[dict[str, object]]:
    """The reseeds that have happened, newest first — the manifest side of the table.

    Preservation with no way to SEE what was preserved is preservation nobody uses.
    Returns one row per batch: id, book, reason, when, and how many ledger rows it
    displaced (marker rows excluded from the count, since they displaced nothing).

    RAISES rather than returning ``[]`` on error. An empty list means "no reseeds
    have happened", and that is a load-bearing statement — an operator reading it
    concludes nothing was destroyed. Making a failed query indistinguishable from
    genuinely-no-rows is the same defect this module has already been bitten by
    twice (the ledger's swallowed reads; the counter's fail-soft zero). Nothing on
    the trading path calls this; the CLI catches and prints.
    """
    if db is None:
        from sibyl.db import get_db

        db = get_db()
    sql = (
        "SELECT reseed_batch_id, domain, account, reseed_reason, max(reseed_at) AS at, "
        "       count(*) FILTER (WHERE orig_seq IS NOT NULL) AS rows_displaced "
        "FROM paper_ledger_reseed_quarantine WHERE account = %s"
    )
    params: tuple[object, ...] = (account,)
    if domain is not None:
        sql += " AND domain = %s"
        params = (*params, domain)
    sql += " GROUP BY reseed_batch_id, domain, account, reseed_reason ORDER BY at DESC"
    with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(sql, params)
        rows = cur.fetchall() or []
    return [
        {
            "batch_id": r[0],
            "domain": r[1],
            "account": r[2],
            "reason": r[3],
            "reseed_at": r[4],
            "rows_displaced": int(r[5] or 0),
        }
        for r in rows
    ]


def restore_quarantined_batch(
    batch_id: str,
    *,
    account: str = "paper",
    db: object | None = None,
) -> int:
    """REPLACE the book's live log with a quarantined batch. Returns rows restored.

    The inverse of :func:`reseed_events`, and it has to be the same SHAPE as its
    inverse: a reseed is replace-with-preservation, so a restore is too. The
    current log is quarantined under a fresh batch (``reseed_reason
    = 'restore_supersede'``) before it is removed, so an operator who restores the
    wrong batch can restore their way back out.

    WHY NOT ADDITIVE — measured, not reasoned. The first version of this function
    inserted the batch alongside whatever was live, relying on
    ``ON CONFLICT (domain, account, idempotency_key) DO NOTHING`` for safety. That
    is only idempotent against BYTE-IDENTICAL rows, and the rows a reseed leaves
    behind are SYNTHETIC: ``seed_events_from_tracker`` mints one fill per open FIFO
    lot with a fresh timestamp, so its idempotency key never collides with the real
    fill it replaced. Restoring on top therefore opened the same lot twice. Probed
    against real Postgres before changing anything:

        truth (checkpoint)      cash=99400
        after reseed            cash=99400   1 synthetic fill
        after additive restore  cash=98800   2 fills, same lot  <-- off by the lot cost

    Replacing makes the fold reproduce the restored history exactly, which is the
    only reason to keep the rows at all.

    ``seq`` is not carried over — it is the destination's identity column — so
    restored rows get fresh, monotonically increasing seq values. Their ORDER is
    preserved by inserting ``ORDER BY orig_seq``, which matters because
    ``fold_to_tracker`` replays in ``seq ASC``: a fill that folded before its
    settlement must still do so afterwards.

    Marker rows (``orig_seq IS NULL``) recorded a reseed that displaced nothing;
    they are bookkeeping, not money events, and are skipped.

    NOT fail-soft, matching :func:`reseed_events`: an operator running a restore
    needs to see it fail, and one transaction means a partial restore is not a
    possible outcome.
    """
    import uuid

    if db is None:
        from sibyl.db import get_db

        db = get_db()
    with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            "SELECT DISTINCT domain FROM paper_ledger_reseed_quarantine "
            "WHERE reseed_batch_id = %s AND account = %s AND orig_seq IS NOT NULL",
            (batch_id, account),
        )
        domains = [r[0] for r in (cur.fetchall() or [])]
        if not domains:
            logger.info("restore: batch %s holds no displaced rows — nothing to do", batch_id)
            return 0
        if len(domains) > 1:
            # One reseed is one book by construction. More than one means the batch
            # id was reused or hand-edited, and guessing which book to overwrite is
            # not a decision this function gets to make.
            raise RuntimeError(
                f"quarantine batch {batch_id} spans multiple books {sorted(domains)} — "
                "refusing to restore into an ambiguous target"
            )
        domain = domains[0]

        # 1. PRESERVE what we are about to displace, so the restore is reversible.
        supersede_batch = uuid.uuid4().hex
        cur.execute(
            """
            INSERT INTO paper_ledger_reseed_quarantine (
                reseed_batch_id, reseed_reason, orig_seq,
                domain, account, event_type, contract_id, side, quantity,
                price_cents, fee_cents, multiplier, realized_pnl_cents,
                occurred_at, trace_id, idempotency_key
            )
            SELECT %s, %s, seq,
                   domain, account, event_type, contract_id, side, quantity,
                   price_cents, fee_cents, multiplier, realized_pnl_cents,
                   occurred_at, trace_id, idempotency_key
            FROM paper_ledger_events
            WHERE domain = %s AND account = %s
            """,
            (supersede_batch, _RESEED_REASON_RESTORE_SUPERSEDE, domain, account),
        )
        superseded = cur.rowcount or 0

        # 2. Clear, then 3. re-insert the batch IN ITS ORIGINAL ORDER.
        cur.execute(
            "DELETE FROM paper_ledger_events WHERE domain = %s AND account = %s",
            (domain, account),
        )
        deleted = cur.rowcount or 0
        if superseded != deleted:
            raise RuntimeError(
                f"restore supersede/delete mismatch for {domain}/{account}: "
                f"preserved {superseded}, deleted {deleted} — refusing to destroy "
                "rows that were not preserved"
            )
        cur.execute(
            """
            INSERT INTO paper_ledger_events (
                domain, account, event_type, contract_id, side, quantity,
                price_cents, fee_cents, multiplier, realized_pnl_cents,
                occurred_at, trace_id, idempotency_key
            )
            SELECT domain, account, event_type, contract_id, side, quantity,
                   price_cents, fee_cents, multiplier, realized_pnl_cents,
                   occurred_at, trace_id, idempotency_key
            FROM paper_ledger_reseed_quarantine
            WHERE reseed_batch_id = %s AND account = %s AND orig_seq IS NOT NULL
            ORDER BY orig_seq
            ON CONFLICT (domain, account, idempotency_key) DO NOTHING
            """,
            (batch_id, account),
        )
        restored = cur.rowcount or 0
    logger.info(
        "restored %d row(s) from batch %s into %s/%s; the %d displaced row(s) are "
        "preserved under batch %s",
        restored,
        batch_id,
        domain,
        account,
        superseded,
        supersede_batch,
    )
    return restored


def reseed_events(
    domain: str,
    events: list[LedgerEvent],
    *,
    account: str = "paper",
    reason: str = "unspecified",
    db: object | None = None,
    batch_id: str | None = None,
) -> int:
    """Atomically replace a book's log: DELETE all ``(domain, account)`` rows
    then INSERT ``events``, in ONE transaction. Returns rows inserted.

    ``batch_id`` names the quarantine batch; a fresh one is generated when omitted.
    A caller that must cite the batch afterwards passes its own (the #2358
    restatement records it as paper-weather's R3 epoch).

    The empty-log seed path (:func:`seed_events_from_tracker` via
    ``paper_ledger_seed.py``) deliberately refuses a NON-empty log to avoid
    double-counting. A book whose shadow log has DRIFTED from its canonical
    checkpoint (events missing/stale — the ADR-013 soak failure) can only be
    re-baselined by clearing first; this is that operator primitive. Shadow-only
    — it touches no canonical ``PnLTracker`` checkpoint and no trading path. The
    caller MUST verify the events fold back to the checkpoint BEFORE calling
    (see ``paper_ledger_reseed.py``); this function only performs the write.

    Unlike :func:`append_event` this is NOT fail-soft: a DB error raises so the
    operator sees a failed reseed (the transaction rolls back — no partial log).

    QUARANTINES BEFORE IT DELETES (migration 062). Every displaced row is copied to
    ``paper_ledger_reseed_quarantine`` in the SAME transaction, so a reseed is
    auditable and reversible rather than destructive. This is not defensive
    programming in the abstract: on 2026-08-04 the automatic boot caller deleted
    the 26 fills that were the only evidence for the split-identity bug PR #1697
    fixed — and the drift it was "healing" WAS that bug's symptom. Preserving is
    also the house pattern (the 1.03M fabricated 50c rows; the 276 mis-tagged
    ``state.json`` rows).

    ``reseed_batch_id`` groups one call, so ``count(DISTINCT reseed_batch_id)`` per
    book is a recurrence counter — the signal that separates a possibly-benign
    first heal from a defect healing itself in a loop. See
    :func:`reseed_count_for_book`.
    """
    import uuid

    batch_id = batch_id or uuid.uuid4().hex
    if db is None:
        from sibyl.db import get_db

        db = get_db()
    with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        # A BANKROLL RE-SEED ROW IS PERMANENT (#2358 round 4). R3's identity is the
        # checkpoint's initial equity == the config bankroll + the book's _BANKROLL_
        # rows, and the fold cannot see those rows (no realized P&L). So a re-seed that
        # drops one breaks the identity for good. seed_events_from_tracker carries them
        # forward; this refuses a seed built any other way, before anything moves.
        cur.execute(
            "SELECT idempotency_key FROM paper_ledger_events "
            "WHERE domain = %s AND account = %s AND event_type = 'adjustment' "
            "AND contract_id = %s",
            (domain, account, BANKROLL_CONTRACT_ID),
        )
        kept = {e.idempotency_key for e in events}
        dropped = sorted(row[0] for row in cur.fetchall() if row[0] not in kept)
        if dropped:
            raise RuntimeError(
                f"reseed of {domain}/{account} would drop bankroll re-seed row(s) {dropped}; "
                "refusing (build the seed with seed_events_from_tracker, which carries them)"
            )
        # PRESERVE FIRST, in the same transaction — if the copy fails the DELETE
        # never happens, which is the correct direction for a destructive op.
        #
        # THE COLUMN LIST IS A KNOWN GAP, stated plainly because an earlier version
        # of this comment claimed the opposite. Explicit lists on BOTH sides are
        # stable under `ALTER TABLE paper_ledger_events ADD COLUMN`: nothing errors,
        # the statement keeps working, and the new column is simply never copied —
        # silently absent from every future quarantine, which is exactly the field
        # a future autopsy would want. `SELECT *` would not help either (the target
        # list is fixed). The real guard is a schema-parity check that the
        # quarantine payload columns match the source table; that is not built yet
        # and is tracked with the rest of #33.
        cur.execute(
            """
            INSERT INTO paper_ledger_reseed_quarantine (
                reseed_batch_id, reseed_reason, orig_seq,
                domain, account, event_type, contract_id, side, quantity,
                price_cents, fee_cents, multiplier, realized_pnl_cents,
                occurred_at, trace_id, idempotency_key
            )
            SELECT %s, %s, seq,
                   domain, account, event_type, contract_id, side, quantity,
                   price_cents, fee_cents, multiplier, realized_pnl_cents,
                   occurred_at, trace_id, idempotency_key
            FROM paper_ledger_events
            WHERE domain = %s AND account = %s
            """,
            (batch_id, reason, domain, account),
        )
        quarantined = cur.rowcount or 0
        cur.execute(
            "DELETE FROM paper_ledger_events WHERE domain = %s AND account = %s",
            (domain, account),
        )
        deleted = cur.rowcount or 0
        if quarantined != deleted:
            # Cannot happen inside one transaction on one predicate — which is why
            # a mismatch means an assumption broke, not that a row moved. Raising
            # rolls the DELETE back; this function's contract is already
            # not-fail-soft, so an operator sees it.
            raise RuntimeError(
                f"reseed quarantine/delete mismatch for {domain}/{account}: "
                f"quarantined {quarantined}, deleted {deleted} — refusing to "
                "destroy rows that were not preserved"
            )
        if quarantined == 0:
            # A RESEED THAT DISPLACED NOTHING STILL HAPPENED, and it must still be
            # counted. The empty log is not an edge case — it is the COMMON
            # restore-gap trigger (`from_checkpoint` assigns positions directly, so
            # a freshly restored book has open lots and no opening fills). Without
            # this marker the INSERT…SELECT writes no rows, no batch id is
            # persisted, and `reseed_count_for_book` reports 0 forever: the
            # recurrence breaker would never arm for precisely the books that
            # trigger it most.
            #
            # A marker row rather than a second table, so the one table keeps
            # serving all three jobs (manifest, counter, signal source). It is
            # self-describing: `event_type` names it and `orig_seq` is NULL, so no
            # reader can mistake it for a displaced ledger row.
            cur.execute(
                """
                INSERT INTO paper_ledger_reseed_quarantine (
                    reseed_batch_id, reseed_reason, orig_seq,
                    domain, account, event_type, contract_id
                ) VALUES (%s, %s, NULL, %s, %s, %s, %s)
                """,
                (batch_id, reason, domain, account, _RESEED_MARKER_EVENT, _RESEED_MARKER_EVENT),
            )
        logger.info(
            "reseed %s: quarantined %d row(s) for %s/%s before re-baselining (reason=%s)",
            batch_id,
            quarantined,
            domain,
            account,
            reason,
        )
        inserted = 0
        for ev in events:
            cur.execute(
                """
                INSERT INTO paper_ledger_events (
                    domain, account, event_type, contract_id, side, quantity,
                    price_cents, fee_cents, multiplier, realized_pnl_cents,
                    occurred_at, trace_id, idempotency_key
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (domain, account, idempotency_key) DO NOTHING
                """,
                (
                    ev.domain,
                    ev.account,
                    ev.event_type,
                    ev.contract_id,
                    ev.side,
                    ev.quantity,
                    ev.price_cents,
                    ev.fee_cents,
                    ev.multiplier,
                    ev.realized_pnl_cents,
                    ev.occurred_at,
                    ev.trace_id,
                    ev.idempotency_key,
                ),
            )
            inserted += cur.rowcount or 0
    return inserted


_EVENTS_SQL = """
    SELECT domain, account, event_type, contract_id, side, quantity,
           price_cents, fee_cents, multiplier, realized_pnl_cents,
           occurred_at, trace_id, idempotency_key
    FROM paper_ledger_events
    WHERE domain = %s AND account = %s
    ORDER BY seq ASC
"""


def _decode_events(rows: Sequence[Sequence[Any]]) -> list[LedgerEvent]:
    """THE parser of a ``paper_ledger_events`` row (the columns of ``_EVENTS_SQL``): the
    shadow reader, the strict reader, and the restatement tool's store
    (``scripts/restate_paper_books_from_venue.py``) all decode through it."""
    return [
        LedgerEvent(
            domain=r[0],
            account=r[1],
            event_type=r[2],
            contract_id=r[3],
            side=r[4],
            quantity=r[5],
            price_cents=r[6],
            fee_cents=r[7],
            multiplier=r[8],
            realized_pnl_cents=r[9],
            occurred_at=r[10],
            trace_id=r[11],
            idempotency_key=r[12],
        )
        for r in rows
    ]


def _fetch_event_rows(domain: str, account: str, db: object | None) -> list[Any]:
    if db is None:
        from sibyl.db import get_db

        db = get_db()
    with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(_EVENTS_SQL, (domain, account))
        return list(cur.fetchall())


def load_events(
    domain: str, *, account: str = "paper", db: object | None = None
) -> list[LedgerEvent]:
    """Load all events for an account in append (``seq``) order. ``[]`` on error."""
    try:
        rows = _fetch_event_rows(domain, account, db)
    except Exception:
        logger.debug("paper_ledger load failed (shadow, fail-soft)", exc_info=True)
        return []
    return _decode_events(rows)


#: The event types :func:`apply_ledger_event` dispatches; the fold ignores any other row.
LEDGER_EVENT_TYPES = frozenset({"fill", "settlement", "adjustment", "mtm"})


class MalformedLedgerEvent(ValueError):
    """A ledger row the fold would skip or misread; the strict reader refuses it."""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def strict_event_problem(ev: LedgerEvent) -> str | None:
    """Why :func:`apply_ledger_event` would skip or misread ``ev``, or None.

    The strict reader's contract (R3, tau 2026-09-30): refuse EXACTLY what the fold would
    drop or misread. Each rule mirrors a branch of the fold (an unknown type, a fill's
    side, a realized-less adjustment or mtm, the settlement's 0/100 encoding), and a test
    derives those branches from the fold's own source. The field rules name what the fold
    would apply as written but cannot mean: a fill's quantity, price or fee, a missing
    contract, key or aware timestamp. The shapes gmk's weather ledgers hold all pass.
    """
    if ev.event_type not in LEDGER_EVENT_TYPES:
        return f"event_type {ev.event_type!r} is not one the fold applies (it ignores the row)"
    if not isinstance(ev.contract_id, str) or not ev.contract_id:
        return "no contract_id"
    if not isinstance(ev.idempotency_key, str) or not ev.idempotency_key:
        return "no idempotency_key"
    if not isinstance(ev.occurred_at, datetime) or ev.occurred_at.tzinfo is None:
        return f"occurred_at {ev.occurred_at!r} is not an aware timestamp"
    if ev.event_type == "fill":
        try:
            Side(ev.side)
        except ValueError:
            return f"fill side {ev.side!r} is not a Side (the fold skips the fill)"
        if not _is_int(ev.quantity) or ev.quantity < 1:
            return f"fill quantity {ev.quantity!r} is not a positive integer"
        if not _is_int(ev.price_cents) or not 1 <= ev.price_cents <= 99:
            return f"fill price_cents {ev.price_cents!r} is not a contract price (1-99)"
        if not _is_int(ev.fee_cents) or ev.fee_cents < 0:
            return f"fill fee_cents {ev.fee_cents!r} is not a non-negative integer"
    elif ev.event_type == "settlement":
        # The SHAPE only: a 1-99 settlement on a market the venue settled yes/no reads
        # fine here. That is a wrong price, not a malformed row, and R3's reconciliation
        # (account_reconciliation, pricing each settle on the venue's verdict) catches it.
        if not _is_int(ev.price_cents) or not 0 <= ev.price_cents <= 100:
            return (
                f"settlement price_cents {ev.price_cents!r} is not what the venue paid a YES "
                "contract: 0 (NO), 100 (YES), or 1-99 for a last fair price settle (#2393)"
            )
        if not _is_int(ev.realized_pnl_cents):  # the booked P&L a reconciliation reads
            return f"settlement realized_pnl_cents {ev.realized_pnl_cents!r} is not an integer"
    elif ev.realized_pnl_cents is None:  # adjustment | mtm
        if ev.event_type == "adjustment" and ev.contract_id == BANKROLL_CONTRACT_ID:
            # A bankroll re-seed's audit row: its amount is price_cents, which the
            # bankroll identity sums.
            if not _is_int(ev.price_cents):
                return f"bankroll re-seed price_cents {ev.price_cents!r} is not an integer"
            return None
        return f"{ev.event_type} with no realized_pnl_cents (the fold moves nothing)"
    elif not _is_int(ev.realized_pnl_cents):
        return f"{ev.event_type} realized_pnl_cents {ev.realized_pnl_cents!r} is not an integer"
    return None


def load_events_strict(
    domain: str, *, account: str = "paper", db: object | None = None
) -> list[LedgerEvent]:
    """:func:`load_events` for a CHECKER: a failed query RAISES, never ``[]``, and a row
    the fold would skip or misread is REFUSED, by key (:func:`strict_event_problem`).

    A fail-soft ``[]`` reads as an empty book, and an empty book is a clean one to every
    comparison built on it; a row the fold silently drops hides from the fold AND the
    replay alike, so their agreement conceals it. The R3 check (``scripts/check_r3.py``)
    grades a book from this. The same query and the same parser as :func:`load_events`,
    which keeps its contract (a failed query is ``[]``; nothing is validated).
    """
    events = _decode_events(_fetch_event_rows(domain, account, db))
    bad = [(ev, why) for ev in events if (why := strict_event_problem(ev)) is not None]
    if bad:
        shown = "; ".join(
            f"{ev.idempotency_key!r} ({ev.event_type} {ev.contract_id}): {why}"
            for ev, why in bad[:5]
        )
        more = f"; and {len(bad) - 5} more" if len(bad) > 5 else ""
        raise MalformedLedgerEvent(
            f"{len(bad)} ledger row(s) the fold would skip or misread: {shown}{more}"
        )
    return events


def fold_to_tracker(events: list[LedgerEvent], initial_equity_cents: int) -> PnLTracker:
    """Replay all four event types into a fresh PnLTracker.

    Replays through the SAME tracker methods the live path uses — ``fill`` via
    ``record_fill``, ``settlement`` via ``settle_contract``, ``adjustment`` via
    ``record_adjustment`` (equities notional book), ``mtm`` via ``record_mtm``
    (futures daily variation) — so the fold reproduces live state byte-for-byte
    (including the ``round()`` avg-entry in ``settle_contract``) unless an event
    is missing or mis-recorded, which is exactly what the shadow assert
    surfaces.

    Settlement encoding (matches the producer in ``LiveTrader._settle_expired``):
    ``price_cents`` = 100 when the market question resolved YES, else 0. The
    open position (with its held side) is already folded in, so
    ``settle_contract`` derives the favorable/unfavorable payout exactly as
    live.
    """
    # log_flips=False: this is a REPLAY of history, not live order flow — the
    # flip warnings already fired live. Re-logging them at every boot-time fold
    # buried the one live flip that mattered (2026-07-11 crypto incident).
    tracker = PnLTracker(initial_equity_cents=initial_equity_cents, log_flips=False)
    for ev in events:
        apply_ledger_event(tracker, ev)
    return tracker


def apply_ledger_event(tracker: PnLTracker, ev: LedgerEvent) -> None:
    """Apply ONE ledger event to ``tracker``, exactly as :func:`fold_to_tracker` does.

    The fold's per-event dispatch, factored out so a replay that must stop at each
    event (``sibyl.learning.account_reconciliation``, #2358 / R3) goes through the
    same code and cannot drift from the fold.
    """
    if ev.event_type == "fill":
        try:
            side = Side(ev.side)
        except ValueError:
            logger.debug("fold: unknown side %r on %s, skipping", ev.side, ev.contract_id)
            return
        tracker.record_fill(
            ev.contract_id, side, ev.price_cents, ev.quantity, fee_cents=ev.fee_cents
        )
    elif ev.event_type == "settlement":
        # #2018 NOTE — do NOT "skip zero-valued settlements" here. It looks
        # safe and is not: `price_cents == 0` is MEANINGFUL, it encodes
        # "resolved NO" (see the line below). An all-zero settlement is
        # therefore ambiguous between a NO resolution and a genuine no-op,
        # and skipping it silently drops real money from the fold. Tried and
        # reverted 2026-08-29; `test_fold_settlement_no_side_loss_matches_live`
        # is the test that catches it.
        #
        # `price_cents` is what the venue paid a YES contract: 100 or 0 for a yes/no
        # market, and 1..99 for a "last fair price" settle (#2393), replayed at that
        # price exactly as `LiveTrader._settle_expired` booked it. Reading a 99 as
        # `>= 100` would replay a 99c settle as NO.
        # No-op when the position isn't folded in (settle_contract returns
        # None on missing/closed position) — keeps the fold robust to a
        # settlement whose opening fills predate the log's seed.
        if 0 < ev.price_cents < 100:
            tracker.settle_contract_at(ev.contract_id, ev.price_cents)
        else:
            tracker.settle_contract(ev.contract_id, ev.price_cents >= 100)
    elif ev.event_type == "adjustment":
        # Realized P&L with no per-lot fill detail (equities notional book,
        # ADR-013 phase 3). Books realized + cash directly. A row with no
        # realized P&L moves nothing (the bankroll re-seed's audit row, #2358).
        if ev.realized_pnl_cents is not None:
            tracker.record_adjustment(ev.realized_pnl_cents)
    elif ev.event_type == "mtm":
        # Futures daily mark-to-market variation (ADR-013 A2). The producer
        # records the per-session daily P&L delta in realized_pnl_cents.
        if ev.realized_pnl_cents is not None:
            tracker.record_mtm(ev.realized_pnl_cents)


def fold_with_synthetic_fees(
    events: list[LedgerEvent], initial_equity_cents: int, cost_model: object
) -> PnLTracker:
    """Like ``fold_to_tracker`` but recompute each fill's fee from ``cost_model``.

    Read-only analysis: the input events are NOT mutated and nothing is written
    back. ``cost_model`` must expose ``fee_cents(price_cents, quantity) -> int``.
    """
    priced: list[LedgerEvent] = []
    for ev in events:
        if ev.event_type == "fill":
            fee = int(cost_model.fee_cents(ev.price_cents, ev.quantity))  # type: ignore[attr-defined]
            priced.append(replace(ev, fee_cents=fee))
        else:
            priced.append(ev)
    return fold_to_tracker(priced, initial_equity_cents)


def seed_realized_baseline(
    domain: str,
    realized_pnl_cents: int,
    occurred_at: datetime,
    *,
    account: str = "paper",
) -> list[LedgerEvent]:
    """The single ``adjustment`` event that baselines a book's realized P&L.

    Returns ``[]`` when realized is 0 (a clean no-op — nothing to baseline).
    Folded via ``record_adjustment`` it moves both cash AND realized by
    ``realized_pnl_cents``, which is exactly the ``-realized`` residual an
    open-positions-only seed leaves on both deltas (the tracker invariant
    ``cash + open_cost - realized == initial`` is fee-independent). One stable
    key per ``(domain, account)`` so re-seeding is a no-op and the baseline is
    frozen at first seed — forward closes append their own settlement/fill
    events, so the fold stays matched without ever re-baselining.

    Used standalone for residual books (equities Alpaca, copy) that persist only
    a realized total and have no PnLTracker / open FIFO lots to seed.
    """
    if realized_pnl_cents == 0:
        return []
    return [
        LedgerEvent(
            domain=domain,
            account=account,
            event_type="adjustment",
            contract_id="__seed_realized__",
            side="",
            quantity=0,
            price_cents=0,
            realized_pnl_cents=int(realized_pnl_cents),
            occurred_at=occurred_at,
            idempotency_key=f"seed-realized|{domain}",
        )
    ]


def seed_genesis_marker(
    domain: str,
    occurred_at: datetime,
    *,
    account: str = "paper",
) -> list[LedgerEvent]:
    """A single zero-value ``adjustment`` marking a book that is at zero-state.

    A real book with no open positions and no realized P&L (e.g. a fresh horizon
    cohort, or a residual book that hasn't closed anything yet) seeds NO events —
    its log would stay empty, which the soak reports as ``skipped`` and the
    ``--require-all`` cutover gate treats as a FAILURE (it can't tell "empty
    because zero-state" from "empty because un-instrumented"). This emits one
    explicit genesis event so the log is non-empty: folded via
    ``record_adjustment(0)`` it moves neither cash nor realized, so the fold
    reproduces the zero-state checkpoint EXACTLY (both deltas 0) and the gate
    passes. Forward activity appends real events on top — the genesis stays a
    harmless no-op. Idempotent per ``(domain, account)``.

    Use only for NON-excluded books that would otherwise seed nothing; an
    excluded book (no money to reconcile, e.g. signal-only) is left empty.
    """
    return [
        LedgerEvent(
            domain=domain,
            account=account,
            event_type="adjustment",
            contract_id="__seed_genesis__",
            side="",
            quantity=0,
            price_cents=0,
            realized_pnl_cents=0,
            occurred_at=occurred_at,
            idempotency_key=f"seed-genesis|{domain}",
        )
    ]


def seed_events_from_tracker(
    domain: str,
    tracker: PnLTracker,
    occurred_at: datetime,
    *,
    account: str = "paper",
    log: Sequence[LedgerEvent],
    carry_unbooked: frozenset[str] = frozenset(),
) -> list[LedgerEvent]:
    """Build the events that reproduce a tracker's CURRENT state at soak start.

    ``log`` is the book's CURRENT live log, which this seed will replace. It is
    required (#2358 round 4) because two kinds of row in it must not be lost:

    * **An in-flight operator action** (:func:`in_flight_keys`: checkpoint-keyed rows
      the checkpoint has not booked) raises :class:`InFlightAction`. A seed built
      from that checkpoint would quarantine the action's rows and so undo it.
    * **A bankroll re-seed's audit rows** (``_BANKROLL_`` adjustments the checkpoint
      HAS booked) are carried forward unchanged (same key, amount and time). They
      carry no realized P&L, so the fold (and every caller's fold-back check) is
      unchanged, and R3's identity (initial equity == bankroll + the re-seed rows)
      survives every later heal. A restatement row is never carried: it is bound
      to its settle, which the re-seed moves to the quarantine, and its P&L is
      already inside the realized baseline below.

    ``carry_unbooked`` names ``_BANKROLL_`` rows to carry although the checkpoint has
    not booked them yet. Only the restatement's own re-baseline passes it, for ITS
    action's rows, which it books right after; the boot healer and the operator
    re-seed never do.

    The JSON checkpoint retains only *open* FIFO lots (closed lots are gone), so
    this emits those open lots as ``fill`` events PLUS one ``adjustment`` that
    baselines the tracker's accumulated realized (:func:`seed_realized_baseline`).
    Together they make ``fold_to_tracker`` reproduce the tracker's cash AND
    realized exactly: the open fills reproduce the open cost basis, and the
    realized baseline supplies the ``-realized`` residual that open-positions
    alone would leave on both the cash and realized deltas — so a freshly-seeded
    book passes the soak's ``--require-all`` cutover gate instead of failing by
    ``-realized``. Idempotency keys are seed-scoped so re-running is a no-op;
    forward activity (closes after the seed) is then validated against this
    baseline by the live producers.
    """
    unbooked_rows = {
        ev.idempotency_key: ev
        for ev in log
        if is_checkpoint_keyed(ev) and ev.idempotency_key not in tracker.applied_adjustment_keys
    }
    stray = sorted(k for k in carry_unbooked if k not in unbooked_rows)
    not_bankroll = sorted(
        k
        for k in carry_unbooked
        if k in unbooked_rows and unbooked_rows[k].contract_id != BANKROLL_CONTRACT_ID
    )
    if stray or not_bankroll:
        raise ValueError(
            "carry_unbooked names only unbooked _BANKROLL_ rows of the log; "
            f"not in the log unbooked: {stray}; not a _BANKROLL_ row: {not_bankroll}"
        )
    in_flight = sorted(k for k in unbooked_rows if k not in carry_unbooked)
    if in_flight:
        raise InFlightAction(in_flight)

    events: list[LedgerEvent] = []
    for cid, pos in tracker._positions.items():  # noqa: SLF001 — same-package seed
        if pos.quantity <= 0:
            continue
        for i, (price, qty) in enumerate(pos.fills_fifo):
            events.append(
                LedgerEvent(
                    domain=domain,
                    account=account,
                    event_type="fill",
                    contract_id=cid,
                    side=pos.side.value,
                    quantity=qty,
                    price_cents=price,
                    occurred_at=occurred_at,
                    idempotency_key=f"seed|{cid}|{i}",
                )
            )
    events.extend(
        seed_realized_baseline(domain, tracker.realized_pnl_cents, occurred_at, account=account)
    )
    carried = set(tracker.applied_adjustment_keys) | carry_unbooked
    events.extend(
        replace(ev, domain=domain, account=account)
        for ev in log
        if ev.event_type == "adjustment"
        and ev.contract_id == BANKROLL_CONTRACT_ID
        and ev.idempotency_key in carried
    )
    return events


def fold_matches_tracker(
    domain: str,
    live_tracker: PnLTracker,
    *,
    tolerance_cents: int = 5,
    account: str = "paper",
    db: object | None = None,
) -> tuple[bool, dict]:
    """Shadow assert: does a fold of the log reproduce the live tracker?

    Returns ``(ok, detail)`` where ``detail`` carries the per-field deltas
    (cash, realized) between the fold and the live tracker. ``ok`` is True
    when both deltas are within ``tolerance_cents``. Used by the shadow soak
    to surface un-instrumented mutation sites BEFORE any cutover — a non-zero
    delta means an event the live path applied was never appended to the log
    (or vice-versa). Never raises; PG-unavailable ⇒ ``(True, {skipped})`` so
    the soak degrades quietly.
    """
    events = load_events(domain, account=account, db=db)
    if not events:
        return True, {"skipped": "no events (PG unavailable or empty log)"}
    folded = fold_to_tracker(events, live_tracker._initial_equity_cents)  # noqa: SLF001
    cash_delta = folded._cash_cents - live_tracker._cash_cents  # noqa: SLF001
    realized_delta = folded.realized_pnl_cents - live_tracker.realized_pnl_cents
    ok = abs(cash_delta) <= tolerance_cents and abs(realized_delta) <= tolerance_cents
    detail = {
        "domain": domain,
        "n_events": len(events),
        "fold_cash_cents": folded._cash_cents,  # noqa: SLF001
        "live_cash_cents": live_tracker._cash_cents,  # noqa: SLF001
        "cash_delta_cents": cash_delta,
        "fold_realized_cents": folded.realized_pnl_cents,
        "live_realized_cents": live_tracker.realized_pnl_cents,
        "realized_delta_cents": realized_delta,
        "ok": ok,
    }
    if not ok:
        logger.warning("paper_ledger shadow fold MISMATCH: %s", detail)
    return ok, detail


def fold_realized_matches(
    domain: str,
    expected_realized_cents: int,
    *,
    tolerance_cents: int = 5,
    account: str = "paper",
    db: object | None = None,
) -> tuple[bool, dict]:
    """Realized-only shadow assert for books with no PnLTracker checkpoint.

    The equities Alpaca book (ADR-013 phase 3) realizes P&L via notional
    orders and persists only ``realized_pnl_cents`` in ``paper_equities_state
    .json`` — there is no FIFO tracker to compare cash/positions against. So we
    fold the log (whose ``adjustment`` events carry per-close realized) and
    compare the SUM of realized against the book's persisted realized total.
    Realized-to-realized; cash/positions are out of scope for this book.

    Returns ``(ok, detail)``; ``skipped`` when the log is empty / PG is down.
    """
    events = load_events(domain, account=account, db=db)
    if not events:
        return True, {"skipped": "no events (PG unavailable or empty log)"}
    # initial_equity is irrelevant for a realized-only sum; fold from 0.
    folded = fold_to_tracker(events, 0)
    delta = folded.realized_pnl_cents - expected_realized_cents
    ok = abs(delta) <= tolerance_cents
    detail = {
        "domain": domain,
        "n_events": len(events),
        "fold_realized_cents": folded.realized_pnl_cents,
        "live_realized_cents": expected_realized_cents,
        "realized_delta_cents": delta,
        "cash_delta_cents": 0,  # n/a for this book — keeps the soak schema uniform
        "ok": ok,
    }
    if not ok:
        logger.warning("paper_ledger realized-only fold MISMATCH: %s", detail)
    return ok, detail


def reconcile_realized_checkpoint(
    domain: str,
    checkpoint_realized_cents: int,
    *,
    account: str = "paper",
    db: object | None = None,
    log_name: str | None = None,
) -> int:
    """Boot-time ledger↔checkpoint reconcile for RESIDUAL (realized-only) books.

    The residual-book producers (copy, vrp, mm_*) append the realized
    adjustment to the ledger and then flush their checkpoint — a SIGKILL in
    that window loses the flush while the ledger keeps the event, and the
    checkpoint mis-states realized forever (the copy +350c of 2026-07-09).
    Both stores can miss events (``append_event`` is fail-soft on PG-down,
    the flush is lost on SIGKILL), so which one wins is an AUTHORITY
    question: per ADR-013 checkpoints stay canonical until the phase-5
    cutover, and adoption of the ledger's fold is gated behind
    ``SIBYL_PAPER_LEDGER_CANONICAL=1`` (the same gate as
    :func:`reconcile_on_boot`). Un-gated, a mismatch logs a loud WARNING and
    the checkpoint stands — the soak stays the alarm, nothing is silently
    rewritten. Empty log / PG-down returns the checkpoint (fail-soft; shadow
    never enabled ⇒ no-op).

    Returns the realized total the book should boot with.
    """
    log = logging.getLogger(log_name or f"paper_{domain}")
    try:
        events = load_events(domain, account=account, db=db)
        if not events:
            return checkpoint_realized_cents
        folded_realized = fold_to_tracker(events, 0).realized_pnl_cents
        if folded_realized == checkpoint_realized_cents:
            return checkpoint_realized_cents
        if os.environ.get("SIBYL_PAPER_LEDGER_CANONICAL") == "1":
            log.warning(
                "%s realized checkpoint %dc != ledger fold %dc over %d events — "
                "ADOPTING the ledger (SIBYL_PAPER_LEDGER_CANONICAL=1; a lost "
                "checkpoint flush cannot mis-state realized anymore)",
                domain,
                checkpoint_realized_cents,
                folded_realized,
                len(events),
            )
            return folded_realized
        log.warning(
            "%s realized checkpoint %dc != ledger fold %dc over %d events — "
            "keeping the checkpoint (ledger not canonical; set "
            "SIBYL_PAPER_LEDGER_CANONICAL=1 to adopt the fold at boot, or "
            "correct the state file once after verifying the ledger)",
            domain,
            checkpoint_realized_cents,
            folded_realized,
            len(events),
        )
    except Exception:  # noqa: BLE001 — reconcile is best-effort; checkpoint is the fallback
        log.warning("%s boot reconcile skipped (ledger unreadable)", domain, exc_info=True)
    return checkpoint_realized_cents


def reconcile_on_boot(
    domain: str,
    checkpoint_tracker: PnLTracker,
    *,
    tolerance_cents: int = 5,
    account: str = "paper",
    db: object | None = None,
) -> PnLTracker:
    """ADR-013 phase 5 cutover: return the AUTHORITATIVE tracker at boot.

    Gated by the caller (``SIBYL_PAPER_LEDGER_CANONICAL=1``). Folds the log and
    compares to the checkpoint-loaded tracker:

    * agree within tolerance (or empty log) → return the checkpoint tracker
      unchanged (the log adds nothing; safe).
    * disagree → the FOLD WINS. We log a CRITICAL warning (the checkpoint and
      the event log diverged — a real incident) and return the folded tracker,
      because the append-only log is the canonical source once cutover is on.

    The fold preserves the checkpoint's auxiliary state (kill-switch /
    drawdown / tracked_orders) since those are not ledger-derived. Returns the
    checkpoint tracker untouched on any error — cutover must never brick boot.
    """
    try:
        events = load_events(domain, account=account, db=db)
        if not events:
            return checkpoint_tracker
        folded = fold_to_tracker(events, checkpoint_tracker._initial_equity_cents)  # noqa: SLF001
        cash_delta = folded._cash_cents - checkpoint_tracker._cash_cents  # noqa: SLF001
        realized_delta = folded.realized_pnl_cents - checkpoint_tracker.realized_pnl_cents
        if abs(cash_delta) <= tolerance_cents and abs(realized_delta) <= tolerance_cents:
            return checkpoint_tracker
        # COMPLETENESS GUARD (critical, adversarial-review finding): "fold wins"
        # is only safe when the fold is at least as COMPLETE as the checkpoint.
        # A shadow log is SEEDED from open positions only (seed_events_from_tracker
        # cannot reconstruct closed-trade history), so a freshly-seeded log folds
        # to realized≈0. If the fold's realized is materially LOWER than the
        # checkpoint's, the log is presumptively partial — NOT more authoritative,
        # just less complete. Clobbering here would wipe valid realized history
        # (e.g. the first settlement after a seed). Refuse: keep the checkpoint.
        # The soak (fold_matches_tracker, run continuously) is the right place to
        # detect genuine drift; cutover must never DESTROY history on a partial log.
        if realized_delta < -tolerance_cents:
            logger.warning(
                "paper_ledger reconcile_on_boot: fold realized (%dc) < checkpoint "
                "realized (%dc) for %s — log is partial/seeded, NOT more "
                "authoritative; keeping checkpoint to avoid clobbering valid history.",
                folded.realized_pnl_cents,
                checkpoint_tracker.realized_pnl_cents,
                domain,
            )
            return checkpoint_tracker
        logger.critical(
            "paper_ledger CANONICAL cutover: fold ≠ checkpoint for %s "
            "(Δcash=%dc Δrealized=%dc) — FOLD WINS (log is canonical). "
            "checkpoint=%s fold=%s",
            domain,
            cash_delta,
            realized_delta,
            checkpoint_tracker.summary(),
            folded.summary(),
        )
        # Carry forward non-ledger auxiliary state + unrealized (mark-to-market
        # is recomputed each cycle anyway, but keep the checkpoint's last value).
        folded._auxiliary = checkpoint_tracker._auxiliary  # noqa: SLF001
        folded._unrealized_pnl_cents = checkpoint_tracker._unrealized_pnl_cents  # noqa: SLF001
        folded._pnl_history = checkpoint_tracker._pnl_history  # noqa: SLF001
        return folded
    except Exception:  # noqa: BLE001 — cutover must never brick boot
        logger.warning("paper_ledger reconcile_on_boot failed; using checkpoint", exc_info=True)
        return checkpoint_tracker
