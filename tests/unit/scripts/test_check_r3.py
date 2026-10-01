"""R3/weather (``scripts/check_r3.py``): ADR-026 §"R3 for a domain traded only on paper".

The fixtures are the ledger's own row shapes: a fill, then a settlement whose
``price_cents`` encodes the outcome (100 = YES) and whose ``realized_pnl_cents`` is what the
book booked, priced by the #2358 engine on the venue's verdict. Nothing reaches a database.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.learning.account_reconciliation import (
    BANKROLL_CONTRACT_ID,
    restatement_key,
)
from sibyl.learning.paper_ledger import LedgerEvent, fold_to_tracker
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND, VenueVerdicts

_REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("check_r3", _REPO / "scripts/check_r3.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_r3"] = mod
    spec.loader.exec_module(mod)
    return mod


R = _load()
DOM = "weather_ensemble"
BANKROLL = 100_000
LOOK = datetime(2026, 9, 27, 12, tzinfo=UTC)


def _ticker(target: datetime, n: int) -> str:
    return f"KXHIGHNY-{target.strftime('%y%b%d').upper()}-B{60 + 2 * n}.5"


def fill(cid: str, side: str, px: int, q: int, key: str, at: datetime) -> LedgerEvent:
    return LedgerEvent(
        domain=DOM,
        event_type="fill",
        contract_id=cid,
        side=side,
        quantity=q,
        price_cents=px,
        occurred_at=at,
        idempotency_key=key,
    )


def settle(cid: str, yes: bool, rpnl: int, key: str, at: datetime) -> LedgerEvent:
    return LedgerEvent(
        domain=DOM,
        event_type="settlement",
        contract_id=cid,
        side="",
        quantity=0,
        price_cents=100 if yes else 0,
        occurred_at=at,
        idempotency_key=key,
        realized_pnl_cents=rpnl,
    )


class Book:
    """A ledger and the venue's verdicts, built one settle at a time."""

    def __init__(self) -> None:
        self.events: list[LedgerEvent] = []
        self.decided: dict[str, bool] = {}
        self.unfinalized: dict[str, datetime] = {}
        self.contradictory: set[str] = set()
        self.unreadable: set[str] = set()
        self.fractional: dict[str, int] = {}
        self.under_review: set[str] = set()
        self._n = 0

    def agreeing(self, settled_at: datetime, *, yes: bool = True) -> str:
        """A YES lot of 1 @ 40, settled on the venue's own verdict."""
        self._n += 1
        cid = _ticker(settled_at - timedelta(days=1), self._n)
        self.events.append(fill(cid, "yes", 40, 1, f"f{self._n}", settled_at - timedelta(hours=20)))
        self.events.append(settle(cid, yes, 60 if yes else -40, f"s{self._n}", settled_at))
        self.decided[cid] = yes
        return cid

    def settles_on(self, dates: int, per_date: int, *, last: datetime | None = None) -> None:
        last = last or LOOK - timedelta(hours=2)
        for d in range(dates):
            for _ in range(per_date):
                self.agreeing(last - timedelta(days=d))

    def verdicts(self) -> VenueVerdicts:
        return VenueVerdicts(
            decided=dict(self.decided),
            contradictory=frozenset(self.contradictory),
            unreadable=frozenset(self.unreadable),
            unfinalized=dict(self.unfinalized),
            fractional=dict(self.fractional),
            under_review=frozenset(self.under_review),
        )

    def checkpoint(self) -> PnLTracker:
        """The checkpoint the ledger folds to (the identity holds)."""
        return fold_to_tracker(list(self.events), BANKROLL)

    def grade(self, *, checkpoint: PnLTracker | None = None, look: datetime = LOOK):
        return R.grade_book(
            "ens",
            ledger_domain=DOM,
            events=self.events,
            verdicts=self.verdicts(),
            checkpoint=checkpoint or self.checkpoint(),
            bankroll_cents=BANKROLL,
            look=look,
        )


def passing() -> Book:
    b = Book()
    b.settles_on(dates=7, per_date=9)  # 63 settles on 7 dates
    return b


# ── the floor and the controls ────────────────────────────────────────────────────────────


def test_control_sixty_agreeing_settles_on_seven_dates_pass():
    b = Book()
    b.settles_on(dates=6, per_date=9)
    b.settles_on(dates=1, per_date=6, last=LOOK - timedelta(days=6, hours=2))  # 60 on 7 dates
    r = b.grade()
    assert r.state is R.State.PASS, r.reasons
    assert r.counts["reconciled"] == 60 and r.settle_dates == 7


def test_fifty_nine_settles_are_insufficient():
    b = Book()
    b.settles_on(dates=6, per_date=9)
    b.settles_on(dates=1, per_date=5, last=LOOK - timedelta(days=6, hours=2))
    r = b.grade()
    assert r.state is R.State.INSUFFICIENT
    assert "below the floor: 59 reconciled settle(s) on 7 date(s)" in r.reasons[0]


def test_sixty_settles_on_six_dates_are_insufficient():
    b = Book()
    b.settles_on(dates=6, per_date=10)
    r = b.grade()
    assert r.state is R.State.INSUFFICIENT and "on 6 date(s)" in r.reasons[0]


def test_a_non_discriminating_settle_is_reported_and_never_counts():
    """No open lot at the settle: either verdict books the same, so it is no evidence."""
    b = Book()
    b.settles_on(dates=7, per_date=8)
    b.settles_on(dates=1, per_date=3)  # 59 agreeing
    cid = _ticker(LOOK - timedelta(days=2), 99)
    b.events.append(settle(cid, True, 0, "s-nolot", LOOK - timedelta(hours=3)))
    b.decided[cid] = True
    r = b.grade()
    assert r.counts["non_discriminating"] == 1 and r.counts["reconciled"] == 59
    assert r.state is R.State.INSUFFICIENT


# ── leg (b): the settles R3 fails ─────────────────────────────────────────────────────────


def test_red_1_a_settle_booked_on_the_wrong_verdict_fails_named():
    """KXHIGHCHI-26SEP18-B74.5's shape: YES booked as winning, the venue says NO."""
    b = passing()
    cid = b.agreeing(LOOK - timedelta(hours=5), yes=True)
    b.decided[cid] = False
    r = b.grade()
    assert r.state is R.State.FAIL
    (f,) = r.failing
    assert (f["ticker"], f["class"], f["booked_cents"], f["venue_cents"]) == (
        cid,
        "disagree",
        60,
        -40,
    )


def test_a_disagreement_restated_exactly_is_reconciled():
    b = passing()
    cid = b.agreeing(LOOK - timedelta(hours=5), yes=True)
    b.decided[cid] = False
    key = next(
        e.idempotency_key for e in b.events if e.event_type == "settlement" and e.contract_id == cid
    )
    b.events.append(
        LedgerEvent(
            domain=DOM,
            event_type="adjustment",
            contract_id=cid,
            side="",
            quantity=0,
            price_cents=0,
            occurred_at=LOOK - timedelta(hours=4),
            idempotency_key=restatement_key(key),
            realized_pnl_cents=-100,
        )
    )
    r = b.grade()
    assert r.state is R.State.PASS, r.reasons
    assert r.counts["restated"] == 1


@pytest.mark.parametrize("off", [-1, 1])
def test_a_restatement_off_by_a_cent_fails(off):
    b = passing()
    cid = b.agreeing(LOOK - timedelta(hours=5), yes=True)
    b.decided[cid] = False
    key = next(
        e.idempotency_key for e in b.events if e.event_type == "settlement" and e.contract_id == cid
    )
    b.events.append(
        LedgerEvent(
            domain=DOM,
            event_type="adjustment",
            contract_id=cid,
            side="",
            quantity=0,
            price_cents=0,
            occurred_at=LOOK - timedelta(hours=4),
            idempotency_key=restatement_key(key),
            realized_pnl_cents=-100 + off,
        )
    )
    r = b.grade()
    assert r.state is R.State.FAIL and "the reconciliation refused" in r.reasons[0]


def test_red_2_a_payoff_defect_on_the_right_verdict_fails():
    """The verdict is right, but the book booked half the quantity: UNRECONCILED, the class
    no event-shaped check sees."""
    b = passing()
    b._n += 1
    cid = _ticker(LOOK - timedelta(days=1), b._n)
    b.events.append(fill(cid, "yes", 40, 2, "f-half", LOOK - timedelta(hours=20)))
    b.events.append(settle(cid, True, 60, "s-half", LOOK - timedelta(hours=3)))  # 2 lots: 120
    b.decided[cid] = True
    r = b.grade(checkpoint=fold_to_tracker(list(b.events), BANKROLL))
    assert r.state is R.State.FAIL
    assert any(f["ticker"] == cid and f["class"] == "unreconciled" for f in r.failing)


@pytest.mark.parametrize("gap", ["no_verdict", "contradicted", "unreadable"])
def test_red_3_a_settle_the_venue_cannot_grade_fails_and_is_counted(gap):
    b = passing()
    cid = b.agreeing(LOOK - timedelta(hours=5))
    del b.decided[cid]
    if gap == "contradicted":
        b.decided[cid] = True
        b.contradictory.add(cid)
    elif gap == "unreadable":
        b.unreadable.add(cid)
    r = b.grade()
    assert r.state is R.State.FAIL
    assert [f["ticker"] for f in r.failing] == [cid]
    assert r.counts[gap] == 1


def test_not_final_counts_neither_way_until_the_venues_bound():
    b = passing()
    cid = b.agreeing(LOOK - timedelta(hours=5))
    b.unfinalized[cid] = LOOK - timedelta(hours=5)
    r = b.grade()
    assert r.state is R.State.PASS, r.reasons
    assert r.counts["not_final"] == 1 and r.counts["reconciled"] == 63


def test_not_final_past_the_venues_bound_is_a_named_fail():
    """tau's ruling: VENUE_SETTLEMENT_BOUND (10 days) after the target day's UTC end."""
    b = passing()
    settled = LOOK - timedelta(days=12)
    cid = b.agreeing(settled)
    b.unfinalized[cid] = settled
    target_end = settled.replace(hour=0) - timedelta(days=1) + timedelta(days=1)
    assert LOOK > target_end + VENUE_SETTLEMENT_BOUND
    r = b.grade()
    assert r.state is R.State.FAIL
    (f,) = r.failing
    assert f["ticker"] == cid and "past the venue's settlement bound" in f["why"]


def test_the_not_final_bound_is_measured_from_the_target_days_end():
    """One day inside the bound passes; one day past it fails."""
    for days_after_end, state in ((9, R.State.PASS), (11, R.State.FAIL)):
        b = passing()
        target = (LOOK - timedelta(days=days_after_end + 1)).replace(hour=0)
        b._n += 1
        cid = _ticker(target, b._n)
        b.events.append(fill(cid, "yes", 40, 1, "f-nf", LOOK - timedelta(days=5)))
        b.events.append(settle(cid, True, 60, "s-nf", LOOK - timedelta(days=4)))
        b.decided[cid] = True
        b.unfinalized[cid] = LOOK - timedelta(days=4)
        assert b.grade().state is state, days_after_end


def test_a_pre_window_disagreement_is_outside_r3_the_named_limit():
    """R3 grades the window; a wrong settle before it is the restatement's job (ADR-026:
    'What R3 cannot see'). Pinned so the window cannot silently widen or vanish."""
    b = passing()
    cid = b.agreeing(LOOK - R.WINDOW - timedelta(hours=1), yes=True)
    b.decided[cid] = False
    assert b.grade().state is R.State.PASS


def test_red_7_a_fifo_flip_is_replayed_like_the_tracker():
    b = passing()
    cid = _ticker(LOOK - timedelta(days=1), 99)
    b.events.append(fill(cid, "yes", 40, 3, "f-flip-1", LOOK - timedelta(hours=10)))
    b.events.append(fill(cid, "no", 55, 5, "f-flip-2", LOOK - timedelta(hours=9)))
    b.events.append(settle(cid, False, 90, "s-flip", LOOK - timedelta(hours=3)))
    b.decided[cid] = False
    r = b.grade()
    assert r.state is R.State.PASS, r.reasons
    assert r.counts["reconciled"] == 64


# ── positions, identities, freshness ─────────────────────────────────────────────────────


def test_red_6_a_position_held_on_a_finalized_market_fails():
    b = passing()
    cid = _ticker(LOOK - timedelta(days=2), 77)
    b.events.append(fill(cid, "yes", 40, 1, "f-held", LOOK - timedelta(days=2)))
    b.decided[cid] = False  # final, and still held
    r = b.grade()
    assert r.state is R.State.FAIL and r.stranded == [cid]


def test_the_bankroll_identity_fails_when_the_checkpoint_was_reseeded_outside_the_ledger():
    b = passing()
    ck = b.checkpoint()
    ck.record_bankroll_reseed(-100, key="elsewhere")
    r = b.grade(checkpoint=ck)
    assert r.state is R.State.FAIL
    assert any(
        "not the bankroll 100000 plus the ledger's bankroll re-seeds 0" in x for x in r.reasons
    )


def test_the_bankroll_identity_holds_with_the_actions_reseed_row():
    b = passing()
    b.events.append(
        LedgerEvent(
            domain=DOM,
            event_type="adjustment",
            contract_id=BANKROLL_CONTRACT_ID,
            side="",
            quantity=0,
            price_cents=-100,
            occurred_at=LOOK - timedelta(days=20),
            idempotency_key=f"{DOM}:bankroll_reseed:restate-2358",
        )
    )
    ck = b.checkpoint()
    ck.record_bankroll_reseed(-100, key=f"{DOM}:bankroll_reseed:restate-2358")
    r = b.grade(checkpoint=ck)
    assert r.state is R.State.PASS, r.reasons
    assert r.identity["bankroll_reseeded_cents"] == -100


def test_a_ledger_that_does_not_fold_to_the_checkpoint_fails():
    b = passing()
    ck = b.checkpoint()
    ck.record_adjustment(-5)
    r = b.grade(checkpoint=ck)
    assert r.state is R.State.FAIL and any("does not fold" in x for x in r.reasons)


@pytest.mark.parametrize(("hours", "state"), [(71, R.State.PASS), (73, R.State.INSUFFICIENT)])
def test_a_stale_settler_is_insufficient(hours, state):
    b = Book()
    b.settles_on(dates=7, per_date=9, last=LOOK - timedelta(hours=hours))
    r = b.grade()
    assert r.state is state, r.reasons
    if state is R.State.INSUFFICIENT:
        assert any(x.startswith("settler stale (newest settle ") for x in r.reasons)


def test_a_live_log_with_no_settle_is_insufficient():
    """Right after a re-baseline: the epoch starts empty."""
    r = Book().grade()
    assert r.state is R.State.INSUFFICIENT and "no settle in the live log" in r.reasons


def test_the_overall_state_is_the_worse_book():
    ok = R.BookResult("a", R.State.PASS)
    short = R.BookResult("b", R.State.INSUFFICIENT)
    bad = R.BookResult("c", R.State.FAIL)
    assert R.overall([ok, short]) is R.State.INSUFFICIENT
    assert R.overall([bad, ok]) is R.State.FAIL
    assert R.overall([ok, ok]) is R.State.PASS
    assert R.overall([]) is R.State.FAIL, "no book graded is never a PASS"


# ── the I/O layer ────────────────────────────────────────────────────────────────────────


class FakeReader:
    def __init__(self, books: dict[str, Book], *, fail: set[str] = frozenset(), writes: int = 0):
        self.books, self.fail, self.writes = books, set(fail), writes

    def events(self, ledger_domain: str) -> list[LedgerEvent]:
        if ledger_domain in self.fail:
            raise ConnectionError("the query failed")
        evs = list(self.books[ledger_domain].events)
        if self.writes:
            self.writes -= 1
            self.books[ledger_domain].agreeing(LOOK - timedelta(hours=1))  # the book wrote
        return evs

    def verdicts(self, tickers):
        merged = Book()
        for b in self.books.values():
            merged.decided.update(b.decided)
        return merged.verdicts()


def _world(tmp_path: Path, books: dict[str, Book]):
    configs = {}
    for spec in R.BOOKS:
        b = books[spec.ledger_domain]
        path = tmp_path / f"{spec.ledger_domain}.json"
        b.checkpoint().save_checkpoint(path)
        configs[spec.config] = R.BookConfig(str(path), BANKROLL)
    return configs


def _two_passing() -> dict[str, Book]:
    return {"weather": passing(), "weather_ensemble": passing()}


def test_run_grades_both_books_and_writes_the_report(tmp_path):
    books = _two_passing()
    configs = _world(tmp_path, books)
    out: list[str] = []
    rc = R.run(
        ["--json", str(tmp_path / "r3.json")],
        reader_factory=lambda: FakeReader(books),
        repo_root=tmp_path,
        config_reader=configs.__getitem__,
        now=lambda: LOOK,
        out=out.append,
    )
    assert rc == 0, out
    doc = json.loads((tmp_path / "r3.json").read_text())
    assert doc["state"] == "PASS" and [b["book"] for b in doc["books"]] == [
        "paper-weather",
        "paper-weather-ensemble",
    ]
    assert doc["leg_a"].startswith("NOT APPLICABLE (paper)")
    assert any("leg (a): NOT APPLICABLE (paper)" in line for line in out)


def test_a_failed_ledger_read_is_a_fail_never_a_pass_on_an_empty_book(tmp_path):
    """tau's ruling 5: a failed query is a FAIL. A fail-soft [] would grade an empty book."""
    books = _two_passing()
    configs = _world(tmp_path, books)
    out: list[str] = []
    rc = R.run(
        [],
        reader_factory=lambda: FakeReader(books, fail={"weather"}),
        repo_root=tmp_path,
        config_reader=configs.__getitem__,
        now=lambda: LOOK,
        out=out.append,
    )
    assert rc == 2
    assert any("paper-weather: FAIL" in x and "could not be resolved or read" in x for x in out)


def test_an_unresolvable_book_is_a_named_fail(tmp_path):
    books = _two_passing()
    configs = _world(tmp_path, books)
    del configs["/etc/sibyl/paper_weather_ensemble.toml"]
    out: list[str] = []
    rc = R.run(
        [],
        reader_factory=lambda: FakeReader(books),
        repo_root=tmp_path,
        config_reader=configs.__getitem__,
        now=lambda: LOOK,
        out=out.append,
    )
    assert rc == 2 and any("paper-weather-ensemble: FAIL" in x for x in out)


def test_a_book_writing_through_every_read_is_insufficient(tmp_path):
    books = _two_passing()
    configs = _world(tmp_path, books)
    out: list[str] = []
    rc = R.run(
        [],
        reader_factory=lambda: FakeReader(books, writes=99),
        repo_root=tmp_path,
        config_reader=configs.__getitem__,
        now=lambda: LOOK,
        out=out.append,
        pause=lambda: None,
    )
    assert rc == 3 and any("changed during each of 3 reads" in x for x in out)


def test_a_book_that_settles_down_is_graded_on_the_stable_read(tmp_path):
    books = _two_passing()
    configs = _world(tmp_path, books)
    reader = FakeReader(books, writes=1)
    results = R.check(
        R.BOOKS,
        reader=reader,
        repo_root=tmp_path,
        config_reader=configs.__getitem__,
        look=LOOK,
        pause=lambda: None,
    )
    # the first read of paper-weather saw a write; the retry is stable. The checkpoint was
    # saved before the write, so the stable pair does not fold: graded, not skipped.
    assert results[0].state is R.State.FAIL and any(
        "does not fold" in x for x in results[0].reasons
    )
    assert results[1].state is R.State.PASS


def test_a_not_final_settle_whose_ticker_names_no_day_is_a_named_fail():
    """No target day, no bound: it can never be shown to be within the venue's time."""
    b = passing()
    cid = "KXWEIRD-NODATE"
    b.events.append(fill(cid, "yes", 40, 1, "f-nd", LOOK - timedelta(days=1)))
    b.events.append(settle(cid, True, 60, "s-nd", LOOK - timedelta(hours=6)))
    b.decided[cid] = True
    b.unfinalized[cid] = LOOK - timedelta(hours=6)
    r = b.grade()
    assert r.state is R.State.FAIL
    (f,) = r.failing
    assert "names no day" in f["why"]


@pytest.mark.parametrize("why", ["determined only", "contradicted"])
def test_a_position_on_a_market_not_finally_decided_is_not_stranded(why):
    b = passing()
    cid = _ticker(LOOK - timedelta(days=1), 88)
    b.events.append(fill(cid, "yes", 40, 1, "f-open", LOOK - timedelta(days=1)))
    b.decided[cid] = False
    if why == "determined only":
        b.unfinalized[cid] = LOOK - timedelta(hours=10)
    else:
        b.contradictory.add(cid)
    r = b.grade()
    assert r.stranded == [] and r.state is R.State.PASS, r.reasons


# ── positions past the settlement bound (tau's ruling, 2026-09-30) ───────────────────────
#
# Kalshi's LIVE /markets 404s a settled market after about 2-3 months; the archive,
# /trade-api/v2/historical/markets, still serves it (KXHIGHCHI-26JUL15-T96: 404 live;
# archive finalized, result yes; verified by sibyl-26, 2026-09-30T01:22Z). check_r3 never
# calls Kalshi: it decides "finalized" from the determination store (venue_verdicts over
# venue_determination), so the archive consult belongs to the store's writer. At THIS
# decision point the ruling reads: a held position on a market the store has finalized
# (from either source) is stranded; one the store holds no final determination for, once
# the venue's time is up (VENUE_SETTLEMENT_BOUND past the target day, or no day in the
# ticker), is an ADR-031 coverage FAIL, named. It is never a silent pass, and never
# INSUFFICIENT. The positions leg is not windowed.

OLD = LOOK - timedelta(days=80)  # target day ~80 days back: the live endpoint's 404 regime


def _held(b: Book, cid: str, at: datetime, key: str) -> None:
    b.events.append(fill(cid, "yes", 40, 1, key, at))


@pytest.mark.parametrize("final", ["yes-no", "last-fair-price"])
def test_an_old_position_the_store_finalized_from_the_archive_is_stranded(final):
    """Live-404, archive-finalized: the store holds the archive's finalized capture. A
    market finalized at a price (#2393 round 1, F2) is final too, and named as such."""
    b = passing()
    cid = _ticker(OLD, 71)
    _held(b, cid, OLD, "f-old-final")
    if final == "yes-no":
        b.decided[cid] = True  # finalized (not in unfinalized)
    else:
        b.fractional[cid] = 99
    r = b.grade()
    assert r.state is R.State.FAIL and r.stranded == [cid]
    assert r.unresolved == []  # stranded, and named once
    named = any("venue's last fair price, 99c" in reason for reason in r.reasons)
    assert named is (final == "last-fair-price"), r.reasons


@pytest.mark.parametrize("final", ["yes-no", "last-fair-price"])
def test_a_position_only_the_checkpoint_holds_on_a_finalized_market_is_stranded(final):
    """The reconciliation's own stranded list covers the LEDGER's open lots; a position the
    checkpoint holds and the ledger does not is check_r3's ``_final`` alone (#2393 round 1,
    F2: a market finalized at a price is final there too)."""
    from sibyl.markets.base import Side

    b = passing()
    cid = _ticker(LOOK - timedelta(days=2), 78)
    if final == "yes-no":
        b.decided[cid] = True
    else:
        b.fractional[cid] = 99
    checkpoint = b.checkpoint()
    checkpoint.record_fill(cid, Side.YES, 40, 1)
    r = b.grade(checkpoint=checkpoint)
    assert r.state is R.State.FAIL
    assert cid in r.stranded, (r.stranded, r.reasons)


@pytest.mark.parametrize("final", ["yes-no", "last-fair-price"])
def test_a_recent_position_on_a_finalized_market_is_stranded(final):
    b = passing()
    cid = _ticker(LOOK - timedelta(days=2), 77)
    _held(b, cid, LOOK - timedelta(days=2), "f-held")
    if final == "yes-no":
        b.decided[cid] = True
    else:
        b.fractional[cid] = 99
    r = b.grade()
    assert r.state is R.State.FAIL and r.stranded == [cid], (r.stranded, r.reasons)


@pytest.mark.parametrize(
    ("store", "why"),
    [
        ("absent", "no determination in the store"),
        ("determined-only", "decided on determined captures only, never finalized"),
        ("contradicted", "its captures contradict each other"),
        ("unreadable", "the venue's answer is unreadable"),
        ("under-review", "the venue's outcome review is outstanding (#2394)"),
    ],
)
def test_an_old_position_with_no_final_determination_is_a_named_coverage_fail(store, why):
    """Live-404, archive-not-found (``absent``), and every other way the store can lack a
    final verdict once the venue's time is up: FAIL, named, never a silent pass."""
    b = passing()
    cid = _ticker(OLD, 72)
    _held(b, cid, OLD, "f-old-open")
    if store == "determined-only":
        b.decided[cid] = True
        b.unfinalized[cid] = OLD + timedelta(days=1)
    elif store == "contradicted":
        b.decided[cid] = True
        b.contradictory.add(cid)
    elif store == "unreadable":
        b.unreadable.add(cid)
    elif store == "under-review":
        b.under_review.add(cid)  # round 2 low: named, never "no determination"
    r = b.grade()
    assert r.state is R.State.FAIL, r.reasons
    assert r.stranded == [] and r.unresolved == [f"{cid} ({why})"]
    assert any("past the venue's settlement bound" in x and "ADR-031 coverage" in x
               and f"{cid} ({why})" in x for x in r.reasons), r.reasons  # fmt: skip


def test_a_held_position_whose_ticker_names_no_day_is_a_named_coverage_fail():
    b = passing()
    _held(b, "KXWEIRD-NODATE", LOOK - timedelta(days=1), "f-nd-open")
    r = b.grade()
    assert r.state is R.State.FAIL and r.unresolved == [
        "KXWEIRD-NODATE (no determination in the store)"
    ]


def test_the_bound_is_the_edge_for_a_held_position_with_no_determination():
    """Target day D ends at D+1 00:00 UTC; the venue has until +10 days. At the edge it is
    still within the venue's time; one microsecond past, it FAILs (#2395 round 1, F5)."""
    b = passing()
    day = datetime(2026, 9, 10, tzinfo=UTC)
    cid = _ticker(day, 73)
    _held(b, cid, day, "f-edge")
    edge = day + timedelta(days=1) + VENUE_SETTLEMENT_BOUND
    assert b.grade(look=edge).unresolved == []
    assert b.grade(look=edge + timedelta(microseconds=1)).unresolved == [
        f"{cid} (no determination in the store)"
    ]


@pytest.mark.parametrize("side", ["checkpoint only", "ledger only"])
def test_either_holder_is_read_for_an_unresolved_position(side):
    """The checkpoint's open positions and the ledger's open lots are both read."""
    b = passing()
    cid = _ticker(OLD, 74)
    held = fill(cid, "yes", 40, 1, "f-one-side", OLD)
    if side == "checkpoint only":
        r = b.grade(checkpoint=fold_to_tracker([*b.events, held], BANKROLL))
    else:
        ck = b.checkpoint()
        b.events.append(held)
        r = b.grade(checkpoint=ck)
    assert f"{cid} (no determination in the store)" in r.unresolved, r.reasons


def test_control_a_recent_position_with_no_determination_is_not_a_fail():
    """Within the venue's time, no capture yet is normal (the market may still be open)."""
    b = passing()
    cid = _ticker(LOOK - timedelta(days=1), 75)
    _held(b, cid, LOOK - timedelta(days=1), "f-recent")
    r = b.grade()
    assert r.state is R.State.PASS and r.unresolved == [], r.reasons


def test_the_production_reader_reads_the_ledger_strictly():
    """tau's ruling 5, at the seam the scorecard runs: a failed query raises out of the
    reader (and the book is a named FAIL), never an empty book."""
    from contextlib import contextmanager

    class _Broken:
        @contextmanager
        def transaction(self):
            raise ConnectionError("PG down")
            yield  # pragma: no cover

    with pytest.raises(ConnectionError):
        R.PgReader(_Broken()).events("weather")


def test_the_floor_counts_the_dates_of_reconciled_settles_only():
    """60 reconciled settles on 6 dates, plus a no-lot settle on a 7th: still 6 dates."""
    b = Book()
    b.settles_on(dates=6, per_date=10)
    cid = _ticker(LOOK - timedelta(days=8), 97)
    b.events.append(settle(cid, True, 0, "s-nolot-7th", LOOK - timedelta(days=6, hours=5)))
    b.decided[cid] = True
    r = b.grade()
    assert r.state is R.State.INSUFFICIENT and r.settle_dates == 6


def test_a_checkpoint_position_on_a_finalized_market_fails_even_when_the_ledger_holds_another():
    """The fold identity compares cash and realized, not WHICH lots are open: a checkpoint
    holding X where the ledger holds Y at the same cost passes it. The positions leg reads
    the checkpoint's own open positions, so X on a finalized market still fails."""
    b = passing()
    x = _ticker(LOOK - timedelta(days=2), 81)
    y = _ticker(LOOK - timedelta(days=2), 82)
    ck_events = [*b.events, fill(x, "yes", 40, 1, "f-x", LOOK - timedelta(days=2))]
    b.events.append(fill(y, "yes", 40, 1, "f-y", LOOK - timedelta(days=2)))
    b.decided[x] = False  # X final; Y undecided
    r = b.grade(checkpoint=fold_to_tracker(ck_events, BANKROLL))
    assert r.state is R.State.FAIL and r.stranded == [x]


# ── round 2 (tau's rulings, 2026-09-30): the numbers as literals, both edges ──────────────


def test_the_constants_are_the_rulings_as_literals():
    """The tests below use literals, never the production names, so a changed constant
    fails here and cannot carry its own tests along with it."""
    assert VENUE_SETTLEMENT_BOUND == timedelta(days=10)
    assert R.STALE_SETTLE == timedelta(hours=72)
    assert R.WINDOW == timedelta(days=30)
    assert (R.FLOOR_SETTLES, R.FLOOR_DATES) == (60, 7)


def _passing_at(look: datetime) -> Book:
    b = Book()
    b.settles_on(dates=7, per_date=9, last=look - timedelta(hours=2))
    return b


@pytest.mark.parametrize(("past", "state"), [(timedelta(0), R.State.PASS),
                                              (timedelta(microseconds=1), R.State.FAIL)])  # fmt: skip
def test_the_not_final_bound_is_ten_days_after_the_target_days_end_exactly(past, state):
    """Target day D ends at D+1 00:00 UTC; the venue has 10 days from then. At the edge the
    settle is still within the venue's time; one microsecond past it is a named FAIL
    (#2395 round 1, F5)."""
    look = datetime(2026, 9, 27, tzinfo=UTC) + past
    b = _passing_at(look)
    day = datetime(2026, 9, 16, tzinfo=UTC)  # ends 09-17 00:00; + 10 days = 09-27 00:00
    cid = _ticker(day, 90)
    b.events.append(fill(cid, "yes", 40, 1, "f-edge-nf", look - timedelta(days=2)))
    b.events.append(settle(cid, True, 60, "s-edge-nf", look - timedelta(days=1)))
    b.decided[cid] = True
    b.unfinalized[cid] = look - timedelta(days=1)
    r = b.grade(look=look)
    assert r.state is state, r.reasons
    if state is R.State.FAIL:
        assert [f["ticker"] for f in r.failing] == [cid]


@pytest.mark.parametrize(
    ("age", "state"),
    [
        (timedelta(hours=71), R.State.PASS),
        (timedelta(hours=72), R.State.PASS),
        (timedelta(hours=72, seconds=1), R.State.INSUFFICIENT),
        (timedelta(hours=73), R.State.INSUFFICIENT),
    ],
    ids=["71h", "72h-the-edge", "72h+1s", "73h"],
)
def test_the_staleness_bound_is_72_hours_exactly(age, state):
    b = Book()
    b.settles_on(dates=7, per_date=9, last=LOOK - age)
    r = b.grade()
    assert r.state is state, r.reasons


def test_a_settle_at_exactly_the_windows_start_is_in_the_window():
    """R2's window, inclusive start: the 60th reconciled settle at exactly look - 30 days."""
    b = Book()
    b.settles_on(dates=6, per_date=9)  # 54 on 6 dates
    b.settles_on(dates=1, per_date=5, last=LOOK - timedelta(days=6, hours=2))  # 59 on 7
    assert b.grade().state is R.State.INSUFFICIENT
    b.agreeing(LOOK - timedelta(days=30))
    r = b.grade()
    assert r.state is R.State.PASS and r.counts["reconciled"] == 60, r.reasons


def test_a_settle_at_exactly_the_look_is_outside_the_window():
    """Exclusive end: an unrestated DISAGREE stamped exactly at the look is not graded."""
    b = passing()
    cid = b.agreeing(LOOK, yes=True)
    b.decided[cid] = False
    r = b.grade()
    assert r.state is R.State.PASS and r.failing == [], r.reasons


def test_the_held_position_bound_is_ten_days_as_a_literal():
    """The edge test above derives nothing from the production constant."""
    b = passing()
    day = datetime(2026, 9, 10, tzinfo=UTC)
    cid = _ticker(day, 91)
    _held(b, cid, day, "f-edge-literal")
    edge = datetime(2026, 9, 21, tzinfo=UTC)  # 09-10 ends 09-11 00:00; + 10 days
    assert b.grade(look=edge).unresolved == []
    assert b.grade(look=edge + timedelta(microseconds=1)).unresolved == [
        f"{cid} (no determination in the store)"
    ]


# ── round 2: the verify's surviving mutants M14 and M22 ──────────────────────────────────


def _restate(b: Book, cid: str, amount: int, at: datetime) -> None:
    key = next(
        e.idempotency_key for e in b.events if e.event_type == "settlement" and e.contract_id == cid
    )
    b.events.append(
        LedgerEvent(domain=DOM, event_type="adjustment", contract_id=cid, side="", quantity=0,
                    price_cents=0, occurred_at=at, idempotency_key=restatement_key(key),
                    realized_pnl_cents=amount)
    )  # fmt: skip


def _by_key(b: Book, key: str) -> str:
    return next(e.contract_id for e in b.events if e.idempotency_key == key)


def test_m14_a_restatement_is_matched_by_its_exact_key_never_a_prefix():
    """An unrestated DISAGREE 's1' beside a restated 's10': s10's restatement key starts
    with 's1', so a prefix match would pass s1 as restated."""
    b = passing()
    s1, s10 = _by_key(b, "s1"), _by_key(b, "s10")
    b.decided[s1] = False
    b.decided[s10] = False
    _restate(b, s10, -100, LOOK - timedelta(hours=1))
    r = b.grade()
    assert r.state is R.State.FAIL, r.reasons
    assert [f["ticker"] for f in r.failing] == [s1]
    assert r.counts["restated"] == 1


def test_m22_a_fail_is_never_masked_by_insufficient():
    """A book below the floor (live paper-weather today) with an unrestated DISAGREE is a
    named FAIL, never INSUFFICIENT."""
    b = Book()
    b.settles_on(dates=2, per_date=5)  # 10 on 2 dates: below the floor
    cid = b.agreeing(LOOK - timedelta(hours=3), yes=True)
    b.decided[cid] = False
    r = b.grade()
    assert r.state is R.State.FAIL, r.reasons
    assert [f["ticker"] for f in r.failing] == [cid]
    assert any(x.startswith("below the floor") for x in r.reasons)


# ── round 2: an exhaustive settle-class chain, and _final over unreadable ───────────────


class _ForeignClass:
    """A settle class the engine might add later (a DEFERRED, a RESTATED_PENDING...)."""

    value = "deferred"


def test_a_settle_class_the_check_does_not_know_is_a_named_fail(monkeypatch):
    import dataclasses

    real = R.reconcile_book

    def foreign(*a, **k):
        rec = real(*a, **k)
        first = dataclasses.replace(rec.records[0], klass=_ForeignClass())
        return dataclasses.replace(rec, records=(first, *rec.records[1:]))

    monkeypatch.setattr(R, "reconcile_book", foreign)
    r = passing().grade()
    assert r.state is R.State.FAIL, r.reasons
    (f,) = r.failing
    assert f["class"] == "deferred" and f["why"] == "a settle class this check does not know"


def test_a_market_decided_and_unreadable_is_unresolved_never_stranded():
    """If the store ever holds a ticker in both ``decided`` and ``unreadable``, it is not
    final: named as unreadable coverage, not as a stranded position."""
    b = passing()
    cid = _ticker(OLD, 92)
    _held(b, cid, OLD, "f-dual")
    b.decided[cid] = True
    b.unreadable.add(cid)
    r = b.grade()
    assert r.stranded == [] and r.unresolved == [f"{cid} (the venue's answer is unreadable)"]


# ── round 2: a book that cannot be graded is a named FAIL for that book alone ───────────


def test_a_book_that_raises_while_graded_is_a_named_fail_and_the_other_survives(
    tmp_path, monkeypatch
):
    books = _two_passing()
    configs = _world(tmp_path, books)
    real = R.grade_book

    def boom(book, **kw):
        if book == "paper-weather":
            raise TypeError("a poisoned event")
        return real(book, **kw)

    monkeypatch.setattr(R, "grade_book", boom)
    results = R.check(R.BOOKS, reader=FakeReader(books), repo_root=tmp_path,
                      config_reader=configs.__getitem__, look=LOOK, pause=lambda: None)  # fmt: skip
    assert [(r.book, r.state) for r in results] == [
        ("paper-weather", R.State.FAIL),
        ("paper-weather-ensemble", R.State.PASS),
    ]
    assert results[0].reasons == ["the book could not be graded: TypeError: a poisoned event"]


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_while_grading_stops_the_run(tmp_path, monkeypatch, exc):
    books = _two_passing()
    configs = _world(tmp_path, books)

    def interrupt(book, **kw):
        raise exc

    monkeypatch.setattr(R, "grade_book", interrupt)
    with pytest.raises(exc):
        R.check(R.BOOKS, reader=FakeReader(books), repo_root=tmp_path,
                config_reader=configs.__getitem__, look=LOOK, pause=lambda: None)  # fmt: skip


def test_the_production_reader_refuses_a_row_the_fold_would_skip():
    """Round 2 (tau): a fill the fold would skip (a corrupt side) hides from the fold and
    the replay alike, so their agreement conceals it. The production reader refuses it by
    key, and check() makes that a named FAIL for the book (OpenAI's repro: it graded PASS)."""
    from contextlib import contextmanager

    from sibyl.learning.paper_ledger import MalformedLedgerEvent

    row = ("weather", "paper", "fill", _ticker(OLD, 93), "corrupt-side", 1, 40, 0, 1, None,
           OLD, None, "f-corrupt")  # fmt: skip

    class _Db:
        @contextmanager
        def transaction(self):
            yield self

        @contextmanager
        def cursor(self):
            yield self

        def execute(self, sql, params):
            pass

        def fetchall(self):
            return [row]

    with pytest.raises(MalformedLedgerEvent, match="'f-corrupt'"):
        R.PgReader(_Db()).events("weather")


def test_a_refused_row_makes_the_book_a_named_fail(tmp_path):
    from sibyl.learning.paper_ledger import MalformedLedgerEvent

    books = _two_passing()
    configs = _world(tmp_path, books)

    class _Refusing(FakeReader):
        def events(self, ledger_domain):
            if ledger_domain == "weather":
                raise MalformedLedgerEvent("1 ledger row(s) the fold would skip or misread: 'f-x'")
            return super().events(ledger_domain)

    results = R.check(R.BOOKS, reader=_Refusing(books), repo_root=tmp_path,
                      config_reader=configs.__getitem__, look=LOOK, pause=lambda: None)  # fmt: skip
    assert results[0].state is R.State.FAIL and "MalformedLedgerEvent" in results[0].reasons[0]
    assert "'f-x'" in results[0].reasons[0]
    assert results[1].state is R.State.PASS
