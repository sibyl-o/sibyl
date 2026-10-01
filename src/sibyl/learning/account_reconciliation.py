"""A paper book's booked P&L, priced again on the venue's verdict (#2358; ADR-026 R3 leg (b)).

A paper book settles its positions on a verdict it computed itself. Before #2313 the
weather books settled on the NWS reading, not on the venue's determination, so the
P&L they booked describes a different event than the one the venue settled (#2358:
paper-weather 448 of 959 settles, the ensemble 78 of 175). This module answers one
question per settle, from durable data only: **what did the book book, and what would
the same position have paid on the venue's final verdict?**

How, and why this way:

* **The replay IS the fold.** Events go through :func:`paper_ledger.apply_ledger_event`,
  the per-event dispatch :func:`paper_ledger.fold_to_tracker` uses, so the FIFO netting,
  the flips and the exact cost basis are the tracker's own, not a re-implementation
  that could drift from it. At each settle, before applying it, the open position is
  priced under both outcomes with :meth:`PnLTracker.preview_settlement`.
* **What the book booked is what the FOLD books**: the position priced on the outcome
  the settlement row encodes (``price_cents >= 100`` is YES, exactly as the fold reads
  it). The row's own ``realized_pnl_cents`` is the live tracker's figure; where the two
  differ the durable record disagrees with itself and the settle is UNRECONCILED.
  Restating against anything but the fold would break the invariant the boot healer
  enforces (fold == checkpoint).
* **Only a FINAL verdict restates.** A verdict resting on ``determined`` captures is
  NOT_FINAL: #2325 showed a determined capture can differ from the finalized one.
  Contradictory and unreadable captures are their own classes, and a contract nobody
  captured is NO_VERDICT, never NO. The verdicts come from
  :func:`determination_store.venue_verdicts`, the one owner of "usable" and "final".
* **A failed lookup, or a contract that was never ASKED, refuses.** Both would
  otherwise read as "no verdict" and quietly shrink the plan.

The restatement of a DISAGREE settle is ``venue - booked``, booked as an ``adjustment``
keyed ``<settlement key>:venue_restatement``. The same keyed adjustment goes to the
checkpoint (:meth:`PnLTracker.record_adjustment`), so both stores move together and a
re-run after a partial apply books nothing twice. Restatement rows already in the log
are recognised by key and must match the plan to the cent.

The bankroll re-seed (ruling A2) is an ``adjustment`` on contract ``_BANKROLL_`` with
no realized P&L and the signed amount in ``price_cents``. The fold ignores it; this
module collects it, so R3's cash identity can use initial = config bankroll + the sum
of the re-seeds.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sibyl.learning.paper_ledger import (
    BANKROLL_CONTRACT_ID,
    BANKROLL_RESEED_KEY_MARK,
    RESTATEMENT_KEY_SUFFIX,
    LedgerEvent,
    apply_ledger_event,
)
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.reality.determination_store import VenueVerdicts

# BANKROLL_CONTRACT_ID and RESTATEMENT_KEY_SUFFIX live in paper_ledger (round 4): the
# seed builder and the boot guard must recognise these rows without importing the
# engine.


def restatement_key(settle_key: str) -> str:
    """The idempotency key of the restatement of the settle keyed ``settle_key``."""
    return f"{settle_key}{RESTATEMENT_KEY_SUFFIX}"


def bankroll_reseed_key(book: str, action: str) -> str:
    """The idempotency key of ``book``'s bankroll re-seed for the operator ``action``.

    It names the ACTION, never a date. A date in the key let a re-plan on another day
    mint a second key, and so a second deposit row for one deposit the checkpoint booked
    once (#2358 round 1, E2).
    """
    return f"{book}{BANKROLL_RESEED_KEY_MARK}{action}"


class SettleClass(StrEnum):
    """How one settle's booked P&L compares with the venue's verdict."""

    #: Booked on the venue's final verdict.
    AGREE = "agree"
    #: Booked on the other outcome; restated by ``venue - booked``.
    DISAGREE = "disagree"
    #: The settlement row's realized P&L is not what the fold books for it (or the
    #: row booked money while the log holds no position to settle).
    UNRECONCILED = "unreconciled"
    #: Either outcome pays the same (no open lot in the log, or a directional
    #: position), so no verdict can change what was booked.
    NON_DISCRIMINATING = "non_discriminating"
    #: The venue decided, on ``determined`` captures only.
    NOT_FINAL = "not_final"
    #: The venue's counted captures disagree.
    CONTRADICTED = "contradicted"
    #: The venue answered with something that is not yes/no.
    UNREADABLE = "unreadable"
    #: No usable capture for the contract.
    NO_VERDICT = "no_verdict"


class ReconciliationError(ValueError):
    """The inputs cannot support a plan; nothing may be restated from them."""


@dataclass(frozen=True)
class SettleRecord:
    """One settlement row of the log, priced on the venue's verdict."""

    settle_key: str
    contract_id: str
    occurred_at: datetime
    #: The settlement row's ``price_cents``: the outcome it encodes (100 = YES).
    price_cents: int
    klass: SettleClass
    #: What the fold booked (None: the log held no open position to settle).
    booked_cents: int | None
    #: The settlement row's own ``realized_pnl_cents``.
    recorded_cents: int | None
    #: The same position on the venue's final verdict (AGREE / DISAGREE only).
    venue_cents: int | None
    venue_yes: bool | None
    #: ``venue - booked`` for a DISAGREE settle, else 0.
    restatement_cents: int = 0


@dataclass(frozen=True)
class Restatement:
    """The adjustment that restates one DISAGREE settle."""

    settle_key: str
    contract_id: str
    amount_cents: int
    settled_at: datetime

    @property
    def key(self) -> str:
        return restatement_key(self.settle_key)

    def ledger_event(
        self, *, domain: str, occurred_at: datetime, account: str = "paper"
    ) -> LedgerEvent:
        """The ``adjustment`` row that books this restatement in the ledger."""
        return LedgerEvent(
            domain=domain,
            account=account,
            event_type="adjustment",
            contract_id=self.contract_id,
            side="",
            quantity=0,
            price_cents=0,
            realized_pnl_cents=self.amount_cents,
            occurred_at=occurred_at,
            idempotency_key=self.key,
        )


@dataclass(frozen=True)
class BankrollReseed:
    """A bankroll re-seed's audit row (signed: a deposit is positive)."""

    key: str
    amount_cents: int
    occurred_at: datetime


def bankroll_reseed_event(
    *, domain: str, key: str, amount_cents: int, occurred_at: datetime, account: str = "paper"
) -> LedgerEvent:
    """The audit row of a bankroll re-seed: realized NULL, so the fold ignores it."""
    return LedgerEvent(
        domain=domain,
        account=account,
        event_type="adjustment",
        contract_id=BANKROLL_CONTRACT_ID,
        side="",
        quantity=0,
        price_cents=amount_cents,
        realized_pnl_cents=None,
        occurred_at=occurred_at,
        idempotency_key=key,
    )


@dataclass(frozen=True)
class Reconciliation:
    """One book's log, replayed and priced on the venue's verdicts."""

    book: str
    records: tuple[SettleRecord, ...]
    #: One per DISAGREE settle, in log order.
    restatements: tuple[Restatement, ...]
    #: Restatement keys already present in the log.
    applied: frozenset[str]
    reseeds: tuple[BankrollReseed, ...]
    #: Contracts still open at the end of the log whose verdict is FINAL: a position
    #: the venue has settled and the book has not.
    stranded: tuple[str, ...]
    #: The fold of the log exactly as given (existing restatement rows included).
    tracker: PnLTracker

    def counts(self) -> dict[SettleClass, int]:
        c = Counter(r.klass for r in self.records)
        return {k: c.get(k, 0) for k in SettleClass}

    @property
    def pending(self) -> tuple[Restatement, ...]:
        """The restatements the log does not hold yet."""
        return tuple(r for r in self.restatements if r.key not in self.applied)

    @property
    def restatement_cents(self) -> int:
        """The sum of every restatement, applied or not."""
        return sum(r.amount_cents for r in self.restatements)

    def plan_rows(self) -> list[tuple[str, str, int]]:
        """The plan's identity: ``(settle key, contract, amount)`` per restatement.

        Stable across partial applies (it does not depend on which restatements the
        log already holds), so an ``--apply`` can compare it whole against the plan
        the operator approved.
        """
        return [(r.settle_key, r.contract_id, r.amount_cents) for r in self.restatements]


def traded_contracts(events: Iterable[LedgerEvent]) -> list[str]:
    """Every market contract the log touches, in first-seen order (for the verdict lookup)."""
    seen: dict[str, None] = {}
    for ev in events:
        if ev.contract_id != BANKROLL_CONTRACT_ID and ev.event_type in ("fill", "settlement"):
            seen.setdefault(ev.contract_id, None)
    return list(seen)


def _final_verdict(verdicts: VenueVerdicts, cid: str) -> tuple[SettleClass | None, bool | None]:
    """``(None, yes?)`` for a final verdict, else ``(class, None)`` naming why not."""
    if cid in verdicts.contradictory:
        return SettleClass.CONTRADICTED, None
    if cid in verdicts.unreadable:
        return SettleClass.UNREADABLE, None
    if cid not in verdicts.decided:
        return SettleClass.NO_VERDICT, None
    if cid in verdicts.unfinalized:
        return SettleClass.NOT_FINAL, None
    return None, verdicts.decided[cid]


def reconcile_book(
    book: str,
    events: Sequence[LedgerEvent],
    verdicts: VenueVerdicts,
    *,
    asked: Iterable[str],
    initial_equity_cents: int,
) -> Reconciliation:
    """Replay ``events`` (in log order) and price every settle on the venue's verdict.

    ``asked`` is the set of contracts the verdict lookup was asked about. Every traded
    contract must be in it: a contract left out of the lookup would come back as
    "no verdict" and silently drop out of the plan, so it refuses instead. It also
    refuses a failed lookup, a restatement row the plan does not reproduce to the cent,
    and a bankroll row carrying realized P&L (the fold would book it as trading P&L).
    """
    if verdicts.lookup_failed:
        raise ReconciliationError(f"{book}: the venue verdict lookup failed; no plan can be made")
    asked_set = frozenset(asked)
    missing = [c for c in traded_contracts(events) if c not in asked_set]
    if missing:
        raise ReconciliationError(
            f"{book}: {len(missing)} traded contract(s) were never asked for a verdict "
            f"(first: {missing[0]!r}); refusing a plan built on a partial lookup"
        )

    tracker = PnLTracker(initial_equity_cents=initial_equity_cents, log_flips=False)
    records: list[SettleRecord] = []
    restatements: list[Restatement] = []
    existing: dict[str, LedgerEvent] = {}
    reseeds: list[BankrollReseed] = []

    for ev in events:
        if ev.event_type == "adjustment" and ev.contract_id == BANKROLL_CONTRACT_ID:
            if ev.realized_pnl_cents is not None:
                raise ReconciliationError(
                    f"{book}: bankroll row {ev.idempotency_key!r} carries realized P&L "
                    f"({ev.realized_pnl_cents}); the fold would book a deposit as trading P&L"
                )
            reseeds.append(BankrollReseed(ev.idempotency_key, ev.price_cents, ev.occurred_at))
        elif ev.event_type == "adjustment" and ev.idempotency_key.endswith(RESTATEMENT_KEY_SUFFIX):
            existing[ev.idempotency_key] = ev
        elif ev.event_type == "settlement":
            record = _price_settle(tracker, ev, verdicts)
            records.append(record)
            if record.klass is SettleClass.DISAGREE:
                restatements.append(
                    Restatement(
                        settle_key=ev.idempotency_key,
                        contract_id=ev.contract_id,
                        amount_cents=record.restatement_cents,
                        settled_at=ev.occurred_at,
                    )
                )
        apply_ledger_event(tracker, ev)

    planned = {r.key: r for r in restatements}
    for key, ev in existing.items():
        want = planned.get(key)
        if want is None:
            raise ReconciliationError(
                f"{book}: the log holds restatement row {key!r}, which restates no "
                "DISAGREE settle of this plan"
            )
        if ev.realized_pnl_cents != want.amount_cents or ev.contract_id != want.contract_id:
            raise ReconciliationError(
                f"{book}: restatement row {key!r} books {ev.realized_pnl_cents} on "
                f"{ev.contract_id}; the plan restates {want.amount_cents} on {want.contract_id}"
            )

    # A market the venue FINALIZED at a price (a "last fair price" settle, #2393) is final
    # too: a position left open on it should have been paid that price.
    stranded = tuple(
        cid
        for cid in sorted(tracker.open_position_ids)
        if _final_verdict(verdicts, cid)[0] is None or cid in verdicts.fractional
    )
    return Reconciliation(
        book=book,
        records=tuple(records),
        restatements=tuple(restatements),
        applied=frozenset(existing),
        reseeds=tuple(reseeds),
        stranded=stranded,
        tracker=tracker,
    )


def _price_settle(tracker: PnLTracker, ev: LedgerEvent, verdicts: VenueVerdicts) -> SettleRecord:
    """Classify one settlement row against the tracker state just before it applies."""
    cid = ev.contract_id
    # A 1..99 row is a "last fair price" settle (#2393), booked at that price.
    booked = (
        tracker.preview_settlement_at(cid, ev.price_cents)
        if 0 < ev.price_cents < 100
        else tracker.preview_settlement(cid, ev.price_cents >= 100)
    )
    klass: SettleClass
    venue_cents: int | None = None
    venue_yes: bool | None = None
    if booked is None:
        # The fold books nothing here. A row that recorded money anyway is a record
        # the log cannot reproduce; one that recorded nothing just has nothing to price.
        klass = (
            SettleClass.UNRECONCILED if ev.realized_pnl_cents else SettleClass.NON_DISCRIMINATING
        )
    elif ev.realized_pnl_cents is not None and ev.realized_pnl_cents != booked:
        klass = SettleClass.UNRECONCILED
    else:
        pnl_yes = tracker.preview_settlement(cid, True)
        pnl_no = tracker.preview_settlement(cid, False)
        if pnl_yes == pnl_no:
            klass = SettleClass.NON_DISCRIMINATING
        elif cid in verdicts.fractional:
            # The venue settled at a PRICE (#2393): the venue's P&L is the position priced
            # at it, whatever the row booked. venue_yes stays None (it is not yes/no).
            venue_cents = tracker.preview_settlement_at(cid, verdicts.fractional[cid])
            klass = SettleClass.AGREE if venue_cents == booked else SettleClass.DISAGREE
        else:
            why_not, yes = _final_verdict(verdicts, cid)
            if why_not is not None:
                klass = why_not
            else:
                venue_yes = yes
                venue_cents = pnl_yes if yes else pnl_no
                klass = SettleClass.AGREE if venue_cents == booked else SettleClass.DISAGREE
    return SettleRecord(
        settle_key=ev.idempotency_key,
        contract_id=cid,
        occurred_at=ev.occurred_at,
        price_cents=ev.price_cents,
        klass=klass,
        booked_cents=booked,
        recorded_cents=ev.realized_pnl_cents,
        venue_cents=venue_cents,
        venue_yes=venue_yes,
        restatement_cents=(
            venue_cents - booked
            if klass is SettleClass.DISAGREE and venue_cents is not None and booked is not None
            else 0
        ),
    )
