"""The #2358 restatement engine: a paper book's booked P&L priced on the venue's verdict.

Every class has a control that sits one fact away from it, so a test cannot pass by
classifying everything the same way. The golden test replays e2's #2358 inputs and must
reproduce e2's reference reconciliation figure for figure.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.learning.account_reconciliation import (
    BANKROLL_CONTRACT_ID,
    ReconciliationError,
    SettleClass,
    bankroll_reseed_event,
    bankroll_reseed_key,
    reconcile_book,
    restatement_key,
    traded_contracts,
)
from sibyl.learning.paper_ledger import LedgerEvent, fold_to_tracker
from sibyl.reality.determination_store import VenueVerdicts

T0 = datetime(2026, 9, 20, 12, tzinfo=UTC)
C = "KXHIGHNY-26SEP20-B80.5"
C2 = "KXHIGHNY-26SEP20-B82.5"
BOOK = "weather"


def fill(cid: str, side: str, px: int, q: int, key: str) -> LedgerEvent:
    return LedgerEvent(
        domain=BOOK,
        event_type="fill",
        contract_id=cid,
        side=side,
        quantity=q,
        price_cents=px,
        occurred_at=T0,
        idempotency_key=key,
    )


def settle(cid: str, yes: bool, rpnl: int | None, key: str) -> LedgerEvent:
    return LedgerEvent(
        domain=BOOK,
        event_type="settlement",
        contract_id=cid,
        side="",
        quantity=0,
        price_cents=100 if yes else 0,
        occurred_at=T0,
        idempotency_key=key,
        realized_pnl_cents=rpnl,
    )


def verdicts(
    *,
    final: dict[str, bool] | None = None,
    determined: dict[str, bool] | None = None,
    contradictory: tuple[str, ...] = (),
    unreadable: tuple[str, ...] = (),
    failed: bool = False,
    fractional: dict[str, int] | None = None,
) -> VenueVerdicts:
    decided = {**(determined or {}), **(final or {})}
    return VenueVerdicts(
        decided=decided,
        contradictory=frozenset(contradictory),
        unreadable=frozenset(unreadable),
        lookup_failed=failed,
        unfinalized={t: T0 for t in (determined or {})},
        fractional=dict(fractional or {}),
    )


def run(events: list[LedgerEvent], v: VenueVerdicts, *, asked=None):
    return reconcile_book(
        BOOK,
        events,
        v,
        asked=traded_contracts(events) if asked is None else asked,
        initial_equity_cents=100_000,
    )


# YES 10 @ 30c (cost 300), settled as YES by the book: +700 booked.
YES_BOOKED_YES = [fill(C, "yes", 30, 10, "f1"), settle(C, True, 700, "s1")]


class TestClasses:
    def test_a_book_verdict_the_venue_reversed_restates_venue_minus_booked(self) -> None:
        rec = run(YES_BOOKED_YES, verdicts(final={C: False}))
        (r,) = rec.records
        assert (r.klass, r.booked_cents, r.venue_cents, r.restatement_cents) == (
            SettleClass.DISAGREE,
            700,
            -300,
            -1_000,
        )
        (rs,) = rec.restatements
        assert (rs.key, rs.amount_cents, rs.contract_id) == ("s1:venue_restatement", -1_000, C)

    def test_control_the_same_settle_on_the_same_verdict_agrees(self) -> None:
        rec = run(YES_BOOKED_YES, verdicts(final={C: True}))
        assert rec.records[0].klass is SettleClass.AGREE
        assert rec.restatements == ()

    def test_a_reversal_that_pays_the_book_restates_upward(self) -> None:
        """YES 10@30 booked as NO (-300); the venue said YES (+700): restate +1,000. A
        restatement is venue - booked, not a penalty; an abs() in it survived every other test."""
        ev = [fill(C, "yes", 30, 10, "f1"), settle(C, False, -300, "s1")]
        rec = run(ev, verdicts(final={C: True}))
        r = rec.records[0]
        assert (r.klass, r.booked_cents, r.venue_cents, r.restatement_cents) == (
            SettleClass.DISAGREE,
            -300,
            700,
            1_000,
        )
        assert rec.restatement_cents == 1_000 and rec.restatements[0].amount_cents == 1_000

    def test_a_no_position_is_priced_from_its_own_side(self) -> None:
        """NO 10 @ 40c: booked NO pays +600; the venue said YES, so -400. Restate -1,000."""
        rec = run(
            [fill(C, "no", 40, 10, "f1"), settle(C, False, 600, "s1")], verdicts(final={C: True})
        )
        r = rec.records[0]
        assert (r.klass, r.booked_cents, r.venue_cents, r.restatement_cents) == (
            SettleClass.DISAGREE,
            600,
            -400,
            -1_000,
        )

    def test_a_flip_is_priced_through_the_trackers_own_fifo(self) -> None:
        """YES 10@30, then NO 15@60: closes the YES at exit 40 (+100) and opens NO 5@60.
        The settle prices only the residual NO lot: booked NO +200, venue YES -300."""
        ev = [
            fill(C, "yes", 30, 10, "f1"),
            fill(C, "no", 60, 15, "f2"),
            settle(C, False, 200, "s1"),
        ]
        r = run(ev, verdicts(final={C: True})).records[0]
        assert (r.booked_cents, r.venue_cents, r.restatement_cents) == (200, -300, -500)

    def test_a_determined_only_verdict_never_restates(self) -> None:
        """#2325: a determined capture can differ from the finalized one."""
        rec = run(YES_BOOKED_YES, verdicts(determined={C: False}))
        assert rec.records[0].klass is SettleClass.NOT_FINAL
        assert rec.restatements == ()

    @pytest.mark.parametrize(
        ("v", "want"),
        [
            (verdicts(contradictory=(C,)), SettleClass.CONTRADICTED),
            (verdicts(unreadable=(C,)), SettleClass.UNREADABLE),
            (verdicts(), SettleClass.NO_VERDICT),
            (verdicts(final={C2: False}), SettleClass.NO_VERDICT),
        ],
        ids=["contradicted", "unreadable", "absent", "another-contract-only"],
    )
    def test_no_final_verdict_no_restatement(self, v, want) -> None:
        rec = run(YES_BOOKED_YES, v)
        assert rec.records[0].klass is want
        assert rec.restatements == ()

    def test_a_row_recording_other_money_than_the_fold_books_is_unreconciled(self) -> None:
        rec = run(
            [fill(C, "yes", 30, 10, "f1"), settle(C, True, 650, "s1")], verdicts(final={C: False})
        )
        assert rec.records[0].klass is SettleClass.UNRECONCILED
        assert rec.restatements == ()

    def test_a_row_with_no_recorded_pnl_is_judged_on_the_fold(self) -> None:
        rec = run(
            [fill(C, "yes", 30, 10, "f1"), settle(C, True, None, "s1")], verdicts(final={C: False})
        )
        assert rec.records[0].klass is SettleClass.DISAGREE

    def test_money_booked_on_a_settle_the_log_holds_no_position_for_is_unreconciled(self) -> None:
        rec = run([settle(C, True, 700, "s1")], verdicts(final={C: False}))
        assert rec.records[0].klass is SettleClass.UNRECONCILED

    def test_a_position_that_pays_the_same_either_way_is_non_discriminating(self) -> None:
        """A directional lot: settle refuses it, so both outcomes book 0. Never AGREE:
        it would count as evidence the book used the venue's verdict."""
        ev = [fill(C, "buy", 30, 10, "f1"), settle(C, True, 0, "s1")]
        assert (
            run(ev, verdicts(final={C: False})).records[0].klass is SettleClass.NON_DISCRIMINATING
        )

    def test_control_a_positionless_settle_that_booked_nothing_is_non_discriminating(self) -> None:
        rec = run([settle(C, True, 0, "s1")], verdicts(final={C: False}))
        assert rec.records[0].klass is SettleClass.NON_DISCRIMINATING


class TestRefusals:
    def test_a_failed_lookup_refuses(self) -> None:
        with pytest.raises(ReconciliationError, match="lookup failed"):
            run(YES_BOOKED_YES, verdicts(final={C: False}, failed=True))

    def test_a_traded_contract_never_asked_refuses(self) -> None:
        """Left out of the lookup it would read as NO_VERDICT and fall out of the plan."""
        with pytest.raises(ReconciliationError, match="never asked"):
            run(YES_BOOKED_YES, verdicts(final={C: False}), asked=[C2])

    def test_control_every_contract_asked_does_not_refuse(self) -> None:
        assert run(YES_BOOKED_YES, verdicts(final={C: False}), asked=[C, C2]).restatements

    def test_a_bankroll_row_carrying_realized_pnl_refuses(self) -> None:
        bad = LedgerEvent(
            domain=BOOK,
            event_type="adjustment",
            contract_id=BANKROLL_CONTRACT_ID,
            side="",
            quantity=0,
            price_cents=5_000,
            occurred_at=T0,
            idempotency_key="b",
            realized_pnl_cents=5_000,
        )
        with pytest.raises(ReconciliationError, match="carries realized"):
            run([*YES_BOOKED_YES, bad], verdicts(final={C: False}))


def _restatement_row(key: str, amount: int, cid: str = C) -> LedgerEvent:
    return LedgerEvent(
        domain=BOOK,
        event_type="adjustment",
        contract_id=cid,
        side="",
        quantity=0,
        price_cents=0,
        occurred_at=T0,
        idempotency_key=key,
        realized_pnl_cents=amount,
    )


class TestPartialApply:
    TWO = [
        fill(C, "yes", 30, 10, "f1"),
        settle(C, True, 700, "s1"),
        fill(C2, "no", 20, 5, "f2"),
        settle(C2, False, 400, "s2"),
    ]
    V = verdicts(final={C: False, C2: True})

    def test_a_restatement_already_in_the_log_is_applied_not_pending(self) -> None:
        before = run(self.TWO, self.V)
        after = run([*self.TWO, _restatement_row(restatement_key("s1"), -1_000)], self.V)
        assert after.applied == {"s1:venue_restatement"}
        assert [r.settle_key for r in after.pending] == ["s2"]
        assert after.plan_rows() == before.plan_rows()

    def test_a_restatement_row_with_another_amount_refuses(self) -> None:
        with pytest.raises(ReconciliationError, match="books -999"):
            run([*self.TWO, _restatement_row(restatement_key("s1"), -999)], self.V)

    def test_a_restatement_row_on_another_contract_refuses(self) -> None:
        with pytest.raises(ReconciliationError, match="the plan restates"):
            run([*self.TWO, _restatement_row(restatement_key("s1"), -1_000, cid=C2)], self.V)

    def test_a_restatement_row_the_plan_does_not_hold_refuses(self) -> None:
        with pytest.raises(ReconciliationError, match="restates no"):
            run([*self.TWO, _restatement_row(restatement_key("s9"), -1)], self.V)


class TestStranded:
    OPEN = [fill(C, "yes", 30, 10, "f1")]

    @pytest.mark.parametrize(
        "v",
        [verdicts(final={C: True}), verdicts(fractional={C: 99})],
        ids=["yes-no", "last-fair-price"],
    )
    def test_an_open_position_the_venue_has_finalized_is_stranded(self, v) -> None:
        # #2393 round 1 (F2): finalized at a price is final too.
        assert run(self.OPEN, v).stranded == (C,)

    @pytest.mark.parametrize(
        "v",
        [verdicts(determined={C: True}), verdicts(), verdicts(contradictory=(C,))],
        ids=["determined-only", "no-verdict", "contradicted"],
    )
    def test_an_open_position_without_a_final_verdict_is_not(self, v) -> None:
        assert run(self.OPEN, v).stranded == ()

    def test_control_a_settled_position_is_not_stranded(self) -> None:
        assert run(YES_BOOKED_YES, verdicts(final={C: True})).stranded == ()


class TestTwoStoreInvariant:
    """The design rests on this: after the operator action the ledger folds to the checkpoint.

    The checkpoint is simulated as the live tracker (the fold of the same history), the
    restatement goes to both stores keyed, then the bankroll re-seed goes to the
    checkpoint (A2) and its audit row to the log.
    """

    EVENTS = [
        fill(C, "yes", 30, 10, "f1"),
        settle(C, True, 700, "s1"),
        fill(C2, "no", 20, 5, "f2"),  # still open at the operator action
    ]
    V = verdicts(final={C: False})

    def _operator_action(self, reseed_amount_override: int | None = None):
        events = list(self.EVENTS)
        checkpoint = fold_to_tracker(events, 100_000)
        rec = run(events, self.V)
        for r in rec.pending:
            assert checkpoint.record_adjustment(r.amount_cents, key=r.key)
            events.append(r.ledger_event(domain=BOOK, occurred_at=T0))
        d = 100_000 - checkpoint.total_equity_cents
        key = bankroll_reseed_key(BOOK, "restate-2358")
        checkpoint.record_bankroll_reseed(d, key=key)
        amount = d if reseed_amount_override is None else reseed_amount_override
        events.append(
            bankroll_reseed_event(domain=BOOK, key=key, amount_cents=amount, occurred_at=T0)
        )
        return events, checkpoint, d

    def test_the_fold_reproduces_the_checkpoint_after_restatement_and_reseed(self) -> None:
        events, checkpoint, d = self._operator_action()
        folded = fold_to_tracker(events, checkpoint._initial_equity_cents)  # noqa: SLF001
        assert folded._cash_cents == checkpoint._cash_cents  # noqa: SLF001
        assert folded.realized_pnl_cents == checkpoint.realized_pnl_cents
        assert checkpoint.total_equity_cents == 100_000
        # booked +700, restated by -1,000 to -300; the open C2 lot is unmarked: equity 99,700
        assert d == 300

    def test_a_rerun_after_the_action_has_nothing_pending_and_the_same_plan(self) -> None:
        events, _, d = self._operator_action()
        again = run(events, self.V)
        assert again.pending == ()
        assert again.plan_rows() == run(list(self.EVENTS), self.V).plan_rows()
        assert [(r.key, r.amount_cents) for r in again.reseeds] == [
            ("weather:bankroll_reseed:restate-2358", d)
        ]

    def test_the_r3_identity_config_bankroll_plus_reseeds_is_the_checkpoints_initial(self) -> None:
        events, checkpoint, _ = self._operator_action()
        rec = run(events, self.V)
        assert (
            100_000 + sum(r.amount_cents for r in rec.reseeds) == checkpoint._initial_equity_cents
        )  # noqa: SLF001

    def test_control_a_reseed_row_with_the_wrong_amount_breaks_the_identity(self) -> None:
        events, checkpoint, d = self._operator_action(reseed_amount_override=0)
        assert d != 0
        rec = run(events, self.V)
        assert (
            100_000 + sum(r.amount_cents for r in rec.reseeds) != checkpoint._initial_equity_cents
        )  # noqa: SLF001


# ── golden: e2's #2358 inputs and reference figures ─────────────────────────────

FIXTURE = Path(__file__).parent / "fixtures" / "restatement_2358"
EPOCH = "2026-09-23 23:53"  # #2313 reached gmk (e2's reconcile.py)

#: e2's reconcile.py on these inputs (.claude/handoff/2026-09-26/pnl-misstatement/,
#: run 2026-09-26): settles since 09-19, verdict inferred + venue, DISAGREE, booked,
#: on-venue. e2 counts a determined-only verdict as known.
E2_REFERENCE = {
    ("weather", "pre"): (72, 72, 31, 47_564, -59_036),
    ("weather", "post"): (0, 0, 0, 0, 0),
    ("weather_ensemble", "pre"): (77, 77, 32, 1_347_753, -627_947),
    ("weather_ensemble", "post"): (7, 7, 0, 18_184, 18_184),
}


def _golden_inputs():
    by_book: dict[str, list[tuple[int, LedgerEvent]]] = {}
    for line in (FIXTURE / "events.psv").read_text().splitlines():
        p = line.split("|")
        if len(p) == 9 and p[0].isdigit():
            by_book.setdefault(p[1], []).append(
                (
                    int(p[0]),
                    LedgerEvent(
                        domain=p[1],
                        event_type=p[3],
                        contract_id=p[2],
                        side=p[4],
                        quantity=int(p[5] or 0),
                        price_cents=int(p[6] or 0),
                        occurred_at=datetime.fromisoformat(p[8]),
                        idempotency_key=f"seq:{p[0]}",
                        realized_pnl_cents=None if p[7] == "" else int(p[7]),
                    ),
                )
            )
    final: dict[str, str] = {}
    determined: dict[str, str] = {}
    for line in (FIXTURE / "venue.psv").read_text().splitlines():
        p = line.split("|")
        if len(p) == 3 and p[0].startswith("KX"):
            if p[1]:
                final[p[0]] = p[1]
            if p[2]:
                determined[p[0]] = p[2]
    events = {b: [e for _, e in sorted(rows, key=lambda x: x[0])] for b, rows in by_book.items()}
    return events, final, determined


def _golden_verdicts(final, determined, *, determined_counts: bool) -> VenueVerdicts:
    decided: dict[str, bool] = {}
    contradictory: set[str] = set()
    unfinalized: dict[str, datetime] = {}
    for t in set(final) | set(determined):
        v = final.get(t) or determined[t]
        if "," in v:
            contradictory.add(t)
            continue
        decided[t] = v == "yes"
        if t not in final and not determined_counts:
            unfinalized[t] = T0
    return VenueVerdicts(
        decided=decided, contradictory=frozenset(contradictory), unfinalized=unfinalized
    )


def _summaries(determined_counts: bool):
    events, final, determined = _golden_inputs()
    v = _golden_verdicts(final, determined, determined_counts=determined_counts)
    out = {}
    for book, es in events.items():
        rec = reconcile_book(book, es, v, asked=traded_contracts(es), initial_equity_cents=100_000)
        since = [r for r in rec.records if r.occurred_at.strftime("%Y-%m-%d") >= "2026-09-19"]
        for period in ("pre", "post"):
            rs = [
                r
                for r in since
                if (r.occurred_at.strftime("%Y-%m-%d %H:%M") < EPOCH) == (period == "pre")
            ]
            known = [r for r in rs if r.klass in (SettleClass.AGREE, SettleClass.DISAGREE)]
            out[(book, period)] = (
                len(rs),
                len(known),
                sum(r.klass is SettleClass.DISAGREE for r in known),
                sum(r.booked_cents for r in known),
                sum(r.venue_cents for r in known),
                Counter(r.klass for r in rs),
            )
    return out


def test_golden_reproduces_e2s_reference_reconciliation() -> None:
    got = _summaries(determined_counts=True)
    assert {k: v[:5] for k, v in got.items()} == E2_REFERENCE
    assert all(v[5][SettleClass.UNRECONCILED] == 0 for v in got.values())


def test_golden_strict_finality_withholds_the_determined_only_settles() -> None:
    """Final-only (the rule the plan uses): 3 + 5 settles rest on determined captures."""
    got = _summaries(determined_counts=False)
    assert got[("weather", "pre")][5][SettleClass.NOT_FINAL] == 3
    assert got[("weather_ensemble", "pre")][5][SettleClass.NOT_FINAL] == 5
    assert got[("weather", "pre")][2] == 29
    assert got[("weather_ensemble", "pre")][2] == 29


#: The engine's restatement on e2's inputs: (restatements, their sum, upward ones, their sum).
GOLDEN_RESTATEMENT = {
    (True, "weather"): (31, -106_600, 3, 10_100),
    (True, "weather_ensemble"): (32, -1_975_700, 4, 134_500),
    (False, "weather"): (29, -103_400, 3, 10_100),
    (False, "weather_ensemble"): (29, -1_871_800, 4, 134_500),
}


@pytest.mark.parametrize("determined_counts", [True, False], ids=["e2-rule", "final-only"])
def test_golden_restatement_amounts_including_the_upward_ones(determined_counts) -> None:
    events, final, determined = _golden_inputs()
    v = _golden_verdicts(final, determined, determined_counts=determined_counts)
    for book, es in events.items():
        rec = reconcile_book(book, es, v, asked=traded_contracts(es), initial_equity_cents=100_000)
        upward = [r.amount_cents for r in rec.restatements if r.amount_cents > 0]
        assert (len(rec.restatements), rec.restatement_cents, len(upward), sum(upward)) == (
            GOLDEN_RESTATEMENT[(determined_counts, book)]
        )
