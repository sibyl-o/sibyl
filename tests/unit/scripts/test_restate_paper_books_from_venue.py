"""``scripts/restate_paper_books_from_venue.py``: the #2358 operator action, end to end on fakes.

Every side effect goes through a fake (systemd, the ledger, the venue captures, the
config) and the checkpoint lives under ``tmp_path``, so no test can reach a real unit or
database on any tree. The healer red drives the REAL ``_shadow_reseed_on_boot`` with a
sentinel ``db`` that raises on use, so it is inert even if its monkeypatch stopped applying.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.learning.paper_ledger import LedgerEvent, fold_to_tracker
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.reality.determination_store import VenueVerdicts
from sibyl.risk.drawdown_monitor import DrawdownMonitor

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "restate_paper_books_from_venue.py"


def _load():
    spec = importlib.util.spec_from_file_location("restate_paper_books_from_venue", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


R = _load()

T0 = datetime(2026, 9, 26, 12, tzinfo=UTC)
NOW = datetime(2026, 9, 27, 14, tzinfo=UTC)
BANKROLL = 100_000
C, C2, C3, J = (
    "KXHIGHNY-26SEP25-B80.5",
    "KXHIGHNY-26SEP25-B82.5",
    "KXHIGHNY-26SEP27-B78.5",
    "KXHIGHNY-26JUN05-B91.5",
)


def fill(dom: str, cid: str, side: str, px: int, q: int, key: str) -> LedgerEvent:
    return LedgerEvent(
        domain=dom,
        event_type="fill",
        contract_id=cid,
        side=side,
        quantity=q,
        price_cents=px,
        occurred_at=T0,
        idempotency_key=key,
    )


def settle(dom: str, cid: str, yes: bool, rpnl: int, key: str) -> LedgerEvent:
    return LedgerEvent(
        domain=dom,
        event_type="settlement",
        contract_id=cid,
        side="",
        quantity=0,
        price_cents=100 if yes else 0,
        occurred_at=T0,
        idempotency_key=key,
        realized_pnl_cents=rpnl,
    )


def history(dom: str) -> list[LedgerEvent]:
    """C: YES 10@30 booked YES (+700), the venue says NO (restate -1,000).
    C2: NO 5@20 booked NO (+400), the venue agrees. C3: YES 4@50, still open."""
    return [
        fill(dom, C, "yes", 30, 10, f"{dom}:f1"),
        settle(dom, C, True, 700, f"{dom}:s1"),
        fill(dom, C2, "no", 20, 5, f"{dom}:f2"),
        settle(dom, C2, False, 400, f"{dom}:s2"),
        fill(dom, C3, "yes", 50, 4, f"{dom}:f3"),
    ]


FINAL = {C: False, C2: False}


class FakeHost:
    def __init__(self, books, state: str = "inactive", config_override: dict | None = None) -> None:
        self.configs = {b.unit: (config_override or {}).get(b.unit, b.config) for b in books}
        self.state = state
        self.started: list[str] = []

    def exec_start(self, unit: str) -> str:
        return (
            f"ExecStart={{ path=/x/.venv/bin/sibyl ; argv[]=/x/.venv/bin/sibyl run --paper "
            f"--config {self.configs[unit]} --domain weather --yes ; ignore_errors=no }}"
        )

    def is_active(self, unit: str) -> str:
        return self.state

    def start(self, unit: str) -> None:
        self.started.append(unit)


class FakeStore:
    def __init__(
        self,
        logs: dict[str, list[LedgerEvent]],
        final: dict[str, bool],
        determined: dict[str, bool] | None = None,
    ) -> None:
        self.logs = {k: list(v) for k, v in logs.items()}
        # COPIES: a test that finalizes a verdict mid-test (store.final[C2] = True) must not
        # rewrite the module-level FINAL every later test starts from.
        self.final, self.determined = dict(final), dict(determined or {})
        #: Markets the venue finalized at a price, a "last fair price" settle (#2393).
        self.fractional: dict[str, int] = {}
        self.quarantine: list[tuple[str, str, int]] = []  # (batch_id, reason, rows)
        self.writes = 0
        self.fail_rebaseline_once = False
        #: The ``venue_determination.domain`` of every verdict lookup, in order.
        self.verdict_domains: list[str] = []

    def load_events(self, domain: str) -> list[LedgerEvent]:
        return list(self.logs.get(domain, []))

    def venue_verdicts(self, tickers, *, domain: str) -> VenueVerdicts:
        self.verdict_domains.append(domain)
        decided = {t: v for t, v in {**self.determined, **self.final}.items() if t in set(tickers)}
        return VenueVerdicts(
            decided=decided,
            contradictory=frozenset(),
            unfinalized={t: T0 for t in self.determined if t not in self.final},
            fractional={t: v for t, v in self.fractional.items() if t in set(tickers)},
        )

    def _insert(self, ev: LedgerEvent) -> int:
        log = self.logs.setdefault(ev.domain, [])
        if any(e.idempotency_key == ev.idempotency_key for e in log):
            return 0
        log.append(ev)
        self.writes += 1
        return 1

    def append_restatements(self, domain, rows, fingerprints) -> int:
        have = {
            e.idempotency_key: (e.contract_id, e.price_cents, e.realized_pnl_cents)
            for e in self.logs[domain]
            if e.event_type == "settlement" and e.idempotency_key in fingerprints
        }
        if have != fingerprints:
            raise R.Refused("fingerprints changed")
        return sum(self._insert(ev) for ev in rows)

    def rebaseline(self, domain, events, *, reason, batch_id) -> int:
        if self.fail_rebaseline_once:
            self.fail_rebaseline_once = False
            raise RuntimeError("simulated crash inside the re-baseline")
        self.quarantine.append((batch_id, reason, len(self.logs.get(domain, []))))
        self.logs[domain] = []
        self.writes += 1
        return sum(self._insert(ev) for ev in events)

    def append_event(self, ev: LedgerEvent) -> int:
        return self._insert(ev)


@dataclass
class World:
    root: Path
    books: tuple
    host: FakeHost
    store: FakeStore
    checkpoint_override: str | None = None
    bankroll: int = BANKROLL
    max_daily_loss_pct: float = 0.10
    max_drawdown_pct: float = 0.15
    #: Prepended to every run: an economics world names its book, as production must
    #: (select_books: no --book means the 2358 weather books only).
    book_args: tuple[str, ...] = ()

    def ckpt(self, book) -> Path:
        return self.root / book.checkpoint

    def run(self, *args: str) -> tuple[int, str]:
        out: list[str] = []
        rc = R.run(
            ["--bankroll", str(self.bankroll), *self.book_args, *args],
            repo_root=self.root,
            host=self.host,
            store=self.store,
            config_reader=lambda path: R.RiskSettings(
                checkpoint_path=self.checkpoint_override
                or next(b.checkpoint for b in self.books if b.config == path),
                bankroll_cents=self.bankroll,
                max_daily_loss_pct=self.max_daily_loss_pct,
                max_drawdown_pct=self.max_drawdown_pct,
            ),
            books=self.books,
            now=NOW,
            new_batch_id=lambda: "batch-fixed",
            out=out.append,
        )
        return rc, "\n".join(out)


def _write_checkpoint(
    path: Path, tracker: PnLTracker, *, peak: int | None = None, day_start: int | None = None
) -> None:
    eq = tracker.total_equity_cents
    ks = {
        "triggered": False,
        "trigger_reason": None,
        "peak_equity_cents": peak or eq,
        "current_equity_cents": eq,
        "day_start_equity_cents": day_start or eq,
        "current_day": "2026-09-26@KALSHI_ET",
        "consecutive_errors": 0,
    }
    dm = DrawdownMonitor(initial_equity_cents=BANKROLL)
    dm.record_equity(eq)
    path.parent.mkdir(parents=True, exist_ok=True)
    tracker.save_checkpoint(
        path, kill_switch_state=ks, drawdown_state=dm.snapshot_state(), tracked_orders=[]
    )


def _ensemble_book(tmp: Path):
    return R.Book(
        name="ens",
        ledger_domain="weather_ensemble",
        venue_domain="weather",
        unit="sibyl-paper-weather-ensemble.service",
        config=str(tmp / "ens.toml"),
        checkpoint="data/paper_weather_ensemble_state.json",
        action=R.RESTATE_2358,
    )


def _gap_book(tmp: Path):
    return R.Book(
        name="pw",
        ledger_domain="weather",
        venue_domain="weather",
        unit="sibyl-paper-weather.service",
        config=str(tmp / "pw.toml"),
        checkpoint="data/paper_state_weather_v2.json",
        action=R.RESTATE_2358,
        rebaseline_ledger=True,
        rebaseline_note="see #2376 and the 0701 backup",
    )


def world(
    tmp_path: Path,
    *,
    gap_book: bool = False,
    peak: int | None = None,
    day_start: int | None = None,
    **store_kw,
) -> World:
    """One book whose checkpoint is the fold of its ledger; or (gap_book) a book whose
    checkpoint closed a lot the ledger holds open (J, written off) and took an equal
    cash/realized shift of -123, the shape #2376 measured on paper-weather."""
    book = _gap_book(tmp_path) if gap_book else _ensemble_book(tmp_path)
    dom = book.ledger_domain
    log = history(dom)
    if gap_book:
        log.append(fill(dom, J, "yes", 20, 5, f"{dom}:fJ"))
    tracker = fold_to_tracker(log, BANKROLL)
    # Roll the tracker's own day so its day start (101,100) is NOT the bankroll: with
    # day start == bankroll, dropping the action's day roll left the same number (S18).
    tracker.new_trading_day()
    if gap_book:
        tracker.settle_contract(J, False)  # the checkpoint wrote J off; the ledger never did
        tracker.record_adjustment(-123)  # the unexplained equal shift
    _write_checkpoint(tmp_path / book.checkpoint, tracker, peak=peak, day_start=day_start)
    books = (book,)
    return World(
        tmp_path,
        books,
        FakeHost(books),
        FakeStore({dom: log}, store_kw.pop("final", FINAL), **store_kw),
    )


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def plan(w: World) -> Path:
    out = w.root / "plan.json"
    rc, text = w.run("--plan-out", str(out))
    assert rc == 0, text
    return out


# ── the dry run writes nothing ────────────────────────────────────────────────────


def test_the_dry_run_writes_nothing_and_reports_the_plan(tmp_path) -> None:
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    before = sha(w.ckpt(book))
    rc, text = w.run()
    assert rc == 0, text
    assert sha(w.ckpt(book)) == before
    assert w.store.writes == 0 and w.host.started == []
    assert "settles: agree 1  disagree 1" in text
    assert "restatement: 1 settle(s), sum -1000c (1 pending, 0 already in the ledger)" in text
    assert "equal, no re-baseline" in text
    # restated equity 100,000 + 1,100 - 1,000 = 100,100, against a 1,680,701 peak: trips
    assert "re-seed weather_ensemble:bankroll_reseed:restate-2358 -100c -> 100000c" in text
    assert "RESTATED ONLY (no re-seed): equity 100100c" in text and "trips at 15.00%: YES" in text
    assert "daily -0.99% (trips at -10.00%: no)" in text  # day_start 101,100
    assert "live_trader.py:2187-2188" in text
    assert "REFUSALS: none" in text


# ── apply ─────────────────────────────────────────────────────────────────────────


def _assert_clean_end_state(w: World, book) -> PnLTracker:
    ck = PnLTracker.from_checkpoint(w.ckpt(book))
    raw = json.loads(w.ckpt(book).read_text())
    assert ck.total_equity_cents == BANKROLL
    assert raw["kill_switch"]["triggered"] is False
    assert raw["kill_switch"]["peak_equity_cents"] == BANKROLL
    assert raw["kill_switch"]["current_equity_cents"] == BANKROLL
    assert raw["kill_switch"]["day_start_equity_cents"] == BANKROLL
    assert raw["kill_switch"]["current_day"] == "2026-09-27@KALSHI_ET"
    assert raw["drawdown"]["peak_equity_cents"] == BANKROLL
    assert type(raw["initial_equity_cents"]) is int and type(raw["cash_cents"]) is int
    assert raw["day_start_equity_cents"] == BANKROLL  # the tracker's own day, too
    folded = fold_to_tracker(w.store.load_events(book.ledger_domain), ck._initial_equity_cents)  # noqa: SLF001
    assert folded._cash_cents == ck._cash_cents  # noqa: SLF001
    assert folded.realized_pnl_cents == ck.realized_pnl_cents
    assert w.host.started == [book.unit]
    return ck


def test_apply_restates_both_stores_reseeds_and_rebases(tmp_path) -> None:
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    p = plan(w)
    rc, text = w.run("--apply", "--plan", str(p))
    assert rc == 0, text
    ck = _assert_clean_end_state(w, book)
    keys = [e.idempotency_key for e in w.store.logs["weather_ensemble"]]
    assert "weather_ensemble:s1:venue_restatement" in keys
    assert "weather_ensemble:bankroll_reseed:restate-2358" in keys
    assert ck.realized_pnl_cents == 700 + 400 - 1_000  # true P&L, not the deposit
    assert ck._initial_equity_cents == BANKROLL - 100  # noqa: SLF001  # the withdrawal of 100
    audit = next(e for e in w.store.logs["weather_ensemble"] if e.contract_id == "_BANKROLL_")
    assert (audit.price_cents, audit.realized_pnl_cents) == (-100, None)


def test_apply_keeps_every_checkpoint_key(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    before = set(json.loads(w.ckpt(book).read_text()))
    w.run("--apply", "--plan", str(plan(w)))
    assert before <= set(json.loads(w.ckpt(book).read_text()))


def test_the_healer_after_the_action_deletes_nothing(tmp_path, monkeypatch) -> None:
    """THE invariant (tau, 09-26): a simulated boot's _shadow_reseed_on_boot finds
    fold == checkpoint and re-baselines NOTHING."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    reseeds = _drive_healer(w, book, monkeypatch)
    assert reseeds == []


def _drift_row(book: R.Book, key: str) -> LedgerEvent:
    return LedgerEvent(
        domain=book.ledger_domain,
        event_type="adjustment",
        contract_id=C,
        side="",
        quantity=0,
        price_cents=0,
        occurred_at=T0,
        idempotency_key=key,
        realized_pnl_cents=-1_000,
    )


def test_control_the_healer_does_heal_a_checkpoint_the_ledger_does_not_match(
    tmp_path, monkeypatch
) -> None:
    """The red above must be able to see a heal: an ordinary (unkeyed) row the checkpoint
    lacks, and it fires.

    Until round 4 this control drifted the ledger with an UNBOOKED RESTATEMENT row
    (``x:venue_restatement``) and asserted the heal. That row is an in-flight action, and
    healing it is round 3's F1: the fixture pinned the defect as the expected behaviour.
    The in-flight case is now its own test, below."""
    w = world(tmp_path)
    (book,) = w.books
    w.store.logs[book.ledger_domain].append(_drift_row(book, "x:operator_adjustment"))
    assert _drive_healer(w, book, monkeypatch) != []


def test_the_healer_never_re_seeds_over_an_action_in_flight(tmp_path, monkeypatch, caplog) -> None:
    """Round 3, F1: the ledger holds a restatement row the checkpoint has not booked (the
    apply stopped between the ledger write and the checkpoint write). The REAL healer must
    re-seed NOTHING (a re-seed from the unrestated checkpoint would quarantine the row and
    undo the action) and say so at ERROR, not at the fail-soft DEBUG."""
    w = world(tmp_path)
    (book,) = w.books
    w.store.logs[book.ledger_domain].append(_drift_row(book, "x:venue_restatement"))
    with caplog.at_level(logging.DEBUG, logger="sibyl.cli.factory"):
        assert _drive_healer(w, book, monkeypatch) == []
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("REFUSED" in m and "x:venue_restatement" in m for m in errors), errors


class _NoDb:
    """Records any use AND raises: the healer swallows every exception
    (factory.py:2652), so a raise alone could be silenced into a vacuous pass."""

    touched: list[str] = []

    def __getattr__(self, name: str) -> Any:
        _NoDb.touched.append(name)
        raise AssertionError(f"a test reached a database handle ({name})")


def _drive_healer(w: World, book, monkeypatch) -> list:
    import sibyl.learning.paper_ledger as pl
    from sibyl.cli.factory import _shadow_reseed_on_boot

    calls: list = []
    monkeypatch.setattr(
        pl, "load_events", lambda domain, account="paper", db=None: w.store.load_events(domain)
    )
    monkeypatch.setattr(pl, "reseed_count_for_book", lambda *a, **k: 0)
    monkeypatch.setattr(pl, "reseed_events", lambda *a, **k: calls.append((a, k)) or 0)

    @dataclass
    class _Cfg:
        checkpoint_path: str
        mode: str = "paper"

    _NoDb.touched.clear()
    _shadow_reseed_on_boot(
        _Cfg(book.checkpoint), PnLTracker.from_checkpoint(w.ckpt(book)), db=_NoDb()
    )
    assert _NoDb.touched == []
    return calls


@pytest.mark.parametrize("j_final", ["none", "last-fair-price"])
def test_a_gap_book_is_rebaselined_in_one_recorded_batch(tmp_path, j_final) -> None:
    w = world(tmp_path, gap_book=True)
    if j_final == "last-fair-price":  # #2393 round 2 (F2-R2-P1): the reason names the price
        w.store.fractional[J] = 99
    (book,) = w.books
    rc, text = w.run("--plan-out", str(tmp_path / "plan.json"))
    assert rc == 0, text
    assert "RE-BASELINE the ledger (batch batch-fixed)" in text
    rc, text = w.run("--apply", "--plan", str(tmp_path / "plan.json"))
    assert rc == 0, text
    ((batch, reason, displaced),) = w.store.quarantine
    assert batch == "batch-fixed" and displaced == 7  # 5 history rows + J + the restatement
    want = "venue last fair price 99c" if j_final == "last-fair-price" else "no venue verdict"
    assert f"{J} (cost 100c, {want})" in reason
    # the checkpoint took -123 that the ledger never saw: fold - checkpoint = +123
    assert "equal cash/realized shift (fold-checkpoint) 123c" in reason
    assert "see #2376 and the 0701 backup" in reason
    assert "0 of 2 settles unreconciled" in reason
    _assert_clean_end_state(w, book)
    # the audit row lands AFTER the re-baseline, so it survives in the live log
    assert any(e.contract_id == "_BANKROLL_" for e in w.store.logs["weather"])


# ── refusals: nothing written ─────────────────────────────────────────────────────


def _untouched(w: World, book, before_sha: str) -> None:
    assert sha(w.ckpt(book)) == before_sha
    assert w.store.writes == 0 and w.host.started == []


def test_apply_refuses_while_the_unit_runs(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    p = plan(w)
    w.host.state = "active"
    before = sha(w.ckpt(book))
    rc, text = w.run("--apply", "--plan", str(p))
    assert rc == 2 and "stop it first" in text
    _untouched(w, book, before)


def test_apply_refuses_a_checkpoint_that_changed_since_the_plan(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    p = plan(w)
    t = PnLTracker.from_checkpoint(w.ckpt(book))
    t.record_adjustment(1)
    _write_checkpoint(w.ckpt(book), t)
    before = sha(w.ckpt(book))
    rc, text = w.run("--apply", "--plan", str(p))
    assert rc == 2 and "differs from the approved one" in text
    _untouched(w, book, before)


def test_a_book_not_declared_for_rebaseline_refuses_a_ledger_gap(tmp_path) -> None:
    w = world(tmp_path, gap_book=True)
    w.books = (replace(w.books[0], rebaseline_ledger=False),)
    w.host = FakeHost(w.books)
    rc, text = w.run()
    assert rc == 1 and "not declared for a re-baseline" in text


@pytest.mark.parametrize("final", ["yes-no", "last-fair-price"])
def test_an_open_position_on_a_final_verdict_refuses(tmp_path, final) -> None:
    """P1 condition 2: the new epoch must not start with a stranded lot. A market finalized
    at a price (#2393 round 1, F2) is a final verdict too."""
    if final == "yes-no":
        w = world(tmp_path, final={**FINAL, C3: True})
    else:
        w = world(tmp_path)
        w.store.fractional[C3] = 99
    (book,) = w.books
    before = sha(w.ckpt(book))
    rc, text = w.run("--plan-out", str(tmp_path / "plan.json"))
    assert rc == 1 and f"({C3})" in text and "FINAL venue verdict" in text
    rc, text = w.run("--apply", "--plan", str(tmp_path / "plan.json"))
    assert rc == 2 and "the plan refuses" in text
    _untouched(w, book, before)


def test_control_a_determined_only_verdict_on_an_open_position_does_not_refuse(tmp_path) -> None:
    w = world(tmp_path, determined={C3: True})
    rc, text = w.run()
    assert rc == 0, text


def test_a_unit_running_another_config_refuses(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    w.host = FakeHost(w.books, config_override={book.unit: "/etc/sibyl/paper_weather_v1.toml"})
    rc, text = w.run()
    assert rc == 1 and "not the declared" in text


def test_the_checkpoint_write_is_a_compare_and_swap(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    path = w.ckpt(book)
    stale = sha(path)
    t = PnLTracker.from_checkpoint(path)
    t.record_adjustment(1)
    _write_checkpoint(path, t)  # another writer (the halt scrubber) got there first
    after_other_writer = sha(path)
    aux = t.auxiliary_state
    with pytest.raises(R.Refused, match="changed since it was read"):
        R._cas_save(t, path, stale, ks=aux["kill_switch"], dd=aux["drawdown"], tracked=[])
    assert sha(path) == after_other_writer


# ── re-runs ───────────────────────────────────────────────────────────────────────


def test_a_rerun_after_a_complete_apply_writes_nothing(tmp_path) -> None:
    """Round 2: a completed action is a NO-OP. The re-plan says so, and the apply writes
    nothing (no ledger row, no checkpoint byte) before starting the unit."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    rows = list(w.store.logs["weather_ensemble"])
    before = sha(w.ckpt(book))
    rc, text = w.run("--plan-out", str(tmp_path / "plan2.json"))
    assert rc == 0, text
    assert "COMPLETE (booked), nothing to write" in text and "ACTION COMPLETE" in text
    assert w.run("--apply", "--plan", str(tmp_path / "plan2.json"))[0] == 0
    assert w.store.logs["weather_ensemble"] == rows
    assert sha(w.ckpt(book)) == before
    assert w.host.started == [book.unit, book.unit]


def test_a_crash_mid_apply_resumes_by_replanning_and_books_nothing_twice(tmp_path) -> None:
    w = world(tmp_path, gap_book=True)
    (book,) = w.books
    p = plan(w)
    w.store.fail_rebaseline_once = True
    rc, text = w.run("--apply", "--plan", str(p))
    # after the first write a failure is a REFUSED line that says not to start the unit
    assert rc == 2 and "simulated crash" in text and f"DO NOT start {book.unit}" in text, text
    # the ledger restatement and the checkpoint restatement landed; the re-baseline did not
    rc, text = w.run("--apply", "--plan", str(p))
    assert rc == 2 and "differs from the approved one" in text  # never forced
    p2 = plan(w)
    assert w.run("--apply", "--plan", str(p2))[0] == 0
    ck = _assert_clean_end_state(w, book)
    assert ck.realized_pnl_cents == 700 + 400 - 100 - 123 - 1_000  # restated once


# ── the checkpoint keeps every key ────────────────────────────────────────────────


def _add_keys(path: Path, **extra: Any) -> None:
    raw = json.loads(path.read_text())
    raw.update(extra)
    path.write_text(json.dumps(raw, indent=2))


def test_signal_settle_skips_survive_the_apply(tmp_path) -> None:
    """The live trader writes it whenever a skip is counted, and never restores it."""
    w = world(tmp_path)
    (book,) = w.books
    _add_keys(w.ckpt(book), signal_settle_skips={"no_verdict": 3})
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert json.loads(w.ckpt(book).read_text())["signal_settle_skips"] == {"no_verdict": 3}


def test_a_key_the_tracker_cannot_write_refuses_in_the_dry_run(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    _add_keys(w.ckpt(book), future_key=1)
    before = sha(w.ckpt(book))
    rc, text = w.run("--plan-out", str(tmp_path / "plan.json"))
    assert rc == 1 and "cannot write back: ['future_key']" in text
    rc, text = w.run("--apply", "--plan", str(tmp_path / "plan.json"))
    assert rc == 2
    _untouched(w, book, before)


@pytest.mark.parametrize(
    ("snapshots", "why"),
    [(True, "changed since it was read"), (False, "would drop key")],
    ids=["stale-sha", "lost-keys"],
)
def test_the_cas_write_leaves_no_candidate_behind_when_it_refuses(tmp_path, snapshots, why) -> None:
    w = world(tmp_path)
    (book,) = w.books
    path = w.ckpt(book)
    before = sha(path)
    t = PnLTracker.from_checkpoint(path)
    aux = t.auxiliary_state if snapshots else {}
    with pytest.raises(R.Refused, match=why):
        R._cas_save(
            t,
            path,
            "0" * 64 if snapshots else before,
            ks=aux.get("kill_switch"),
            dd=aux.get("drawdown"),
            tracked=[],
        )
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
    assert sha(path) == before


class _LosingStore(FakeStore):
    def append_restatements(self, domain, rows, fingerprints) -> int:
        return 0  # acknowledges, writes nothing


def test_a_store_that_loses_the_restatement_is_caught_before_the_unit_starts(tmp_path) -> None:
    w = world(tmp_path)
    w.store = _LosingStore(w.store.logs, FINAL)
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 2 and "does not fold to the checkpoint" in text
    assert w.host.started == []


def test_a_restated_equity_far_below_the_days_start_trips_the_daily_loss(tmp_path) -> None:
    """paper-weather's shape: day_start 1,674,971 against a restated equity near zero."""
    w = world(tmp_path, peak=1_680_701, day_start=1_674_971)
    rc, text = w.run()
    assert rc == 0, text
    assert "(trips at -10.00%: YES)" in text


def test_a_ledger_row_of_another_amount_is_booked_as_it_stands_and_topped_up(tmp_path) -> None:
    """Round 2: the row is the record. It is booked at ITS amount, never re-sized, and a
    top-up row closes the difference: -99 booked, then -1."""
    from sibyl.learning.account_reconciliation import bankroll_reseed_event

    w = world(tmp_path)
    (book,) = w.books
    w.store.logs[book.ledger_domain].append(
        bankroll_reseed_event(
            domain=book.ledger_domain, key=ACTION_KEY, amount_cents=-99, occurred_at=T0
        )
    )
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [(ACTION_KEY, -99), (f"{ACTION_KEY}:topup-1", -1)]
    _assert_clean_end_state(w, book)


def test_a_config_writing_another_checkpoint_refuses(tmp_path) -> None:
    w = world(tmp_path)
    w.checkpoint_override = "data/paper_state_weather_v1.json"
    rc, text = w.run()
    assert rc == 1 and "not the declared" in text and "paper_state_weather_v1.json" in text


# ── the PG adapter, on a recording handle (never a database) ──────────────────────


class _RecordingDb:
    """A cursor/transaction double that records every statement and answers the
    FOR UPDATE select with ``locked``."""

    def __init__(self, locked: list[tuple] | None = None, insert_rowcount: int = 1) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.locked = locked or []
        self.rowcount = 0
        self.insert_rowcount = insert_rowcount
        self.outcomes: list[str] = []
        self.fetched: list[str] = []
        self._result: list[tuple] = []

    @contextmanager
    def transaction(self):
        try:
            yield self
        except BaseException:
            self.outcomes.append("rolled back")
            raise
        self.outcomes.append("committed")

    def fetch_all(self, sql: str, params: Any = None) -> list[tuple]:
        self.fetched.append(" ".join(sql.split()))
        return []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        flat = " ".join(sql.split())
        self.statements.append((flat, params))
        self._result = self.locked if "FOR UPDATE" in flat else []
        self.rowcount = (
            self.insert_rowcount if flat.startswith("INSERT INTO paper_ledger_events") else 1
        )

    def fetchall(self) -> list[tuple]:
        return self._result


def test_the_rebaseline_quarantines_under_the_plans_batch_id_and_reason() -> None:
    db = _RecordingDb()
    seed = [fill("weather", C3, "yes", 50, 4, "seed|C3|0")]
    R.PgStore(db).rebaseline("weather", seed, reason="the gap, see #2376", batch_id="b-2358")
    quarantine = [
        p for s, p in db.statements if s.startswith("INSERT INTO paper_ledger_reseed_quarantine")
    ]
    assert quarantine and quarantine[0][:2] == ("b-2358", "the gap, see #2376")


def test_the_ledger_write_locks_first_and_refuses_changed_settles() -> None:
    fp = {"s1": (C, 100, 700)}
    row = LedgerEvent(
        domain="weather_ensemble",
        event_type="adjustment",
        contract_id=C,
        side="",
        quantity=0,
        price_cents=0,
        occurred_at=T0,
        idempotency_key="s1:venue_restatement",
        realized_pnl_cents=-1_000,
    )
    changed = _RecordingDb(locked=[("s1", C, 100, 650)])
    with pytest.raises(R.Refused, match="no longer match"):
        R.PgStore(changed).append_restatements("weather_ensemble", [row], fp)
    assert changed.statements[0][0] == "SET LOCAL lock_timeout = '5s'"
    assert not any(s.startswith("INSERT INTO paper_ledger_events") for s, _ in changed.statements)

    same = _RecordingDb(locked=[("s1", C, 100, 700)])
    assert R.PgStore(same).append_restatements("weather_ensemble", [row], fp) == 1
    assert "FOR UPDATE" in same.statements[1][0]


def test_the_batch_reason_names_the_unreconciled_settles_it_absorbs(tmp_path) -> None:
    """P1 condition 1: a settle the log cannot reproduce goes into the batch, named."""
    w = world(tmp_path, gap_book=True)
    # booked 500c on a contract the log holds no lot for: the fold books nothing
    w.store.logs["weather"].insert(
        0, settle("weather", "KXHIGHNY-26JUL01-B80.5", True, 500, "old:s")
    )
    rc, text = w.run()
    assert rc == 0, text
    assert (
        "1 of 3 settles unreconciled (1 with no lot in the log, 0 recording other P&L "
        "than the fold), 2026-09-26..2026-09-26"
    ) in text


# ── round 1 fold (#2358): the double deposit, the insert count, and the pins ────────

ACTION_KEY = f"weather_ensemble:bankroll_reseed:{R.RESEED_ACTION}"


def _bankroll_rows(w: World, book) -> list[tuple[str, int]]:
    return [
        (e.idempotency_key, e.price_cents)
        for e in w.store.logs[book.ledger_domain]
        if e.contract_id == "_BANKROLL_"
    ]


def test_a_kill_between_the_audit_row_and_the_final_save_books_one_deposit(
    tmp_path, monkeypatch
) -> None:
    """E2 (round 1). The audit row landed; the final checkpoint save did not. A re-plan and
    re-apply must book the deposit ONCE. The key names the action, never a day, so the
    second apply's audit row IS the first one."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    first_plan = plan(w)
    real = R._cas_save
    calls = {"n": 0}

    def dies_on_the_final_save(*a: Any, **k: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("killed between the audit row and the final save")
        return real(*a, **k)

    monkeypatch.setattr(R, "_cas_save", dies_on_the_final_save)
    with pytest.raises(KeyboardInterrupt):
        w.run("--apply", "--plan", str(first_plan))
    monkeypatch.setattr(R, "_cas_save", real)
    assert _bankroll_rows(w, book) == [(ACTION_KEY, -100)]
    assert w.host.started == []

    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [(ACTION_KEY, -100)]
    ck = _assert_clean_end_state(w, book)
    assert ck._initial_equity_cents == BANKROLL - 100  # noqa: SLF001
    assert _drive_healer(w, book, monkeypatch) == []


class _DoublingStore(FakeStore):
    """Writes every audit row twice, under two keys. The fold cannot see the second (its
    realized P&L is NULL); only R3's identity can."""

    def append_event(self, ev: LedgerEvent) -> int:
        again = replace(ev, idempotency_key=f"{ev.idempotency_key}:again")
        return self._insert(ev) + self._insert(again)


def test_a_second_deposit_row_is_refused_by_the_identity_before_the_unit_starts(
    tmp_path, monkeypatch
) -> None:
    w = world(tmp_path)
    (book,) = w.books
    approved = plan(w)
    w.store = _DoublingStore(w.store.logs, FINAL)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and "plus the ledger's re-seeds -200" in text
    assert w.host.started == []
    assert _drive_healer(w, book, monkeypatch) == [], "the healer cannot see it; the identity can"


def test_a_bankroll_row_this_action_did_not_write_refuses(tmp_path) -> None:
    from sibyl.learning.account_reconciliation import bankroll_reseed_event

    w = world(tmp_path)
    (book,) = w.books
    w.store.logs[book.ledger_domain].append(
        bankroll_reseed_event(
            domain=book.ledger_domain,
            key=f"{book.ledger_domain}:bankroll_reseed:2026-09-27",
            amount_cents=5_000,
            occurred_at=T0,
        )
    )
    rc, text = w.run()
    assert rc == 1 and "did not write" in text and "bankroll_reseed:2026-09-27" in text


def test_a_checkpoint_reseeded_outside_this_action_refuses(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    t = PnLTracker.from_checkpoint(w.ckpt(book))
    t.record_bankroll_reseed(5_000, key="some:earlier:reseed")
    _write_checkpoint(w.ckpt(book), t)
    rc, text = w.run()
    assert rc == 1 and "re-seeded outside this action" in text


ROW_S1 = LedgerEvent(
    domain="weather_ensemble",
    event_type="adjustment",
    contract_id=C,
    side="",
    quantity=0,
    price_cents=0,
    occurred_at=T0,
    idempotency_key="s1:venue_restatement",
    realized_pnl_cents=-1_000,
)
FP_S1 = {"s1": (C, 100, 700)}


@pytest.mark.parametrize(("rowcount", "outcome"), [(0, "rolled back"), (1, "committed")])
def test_a_restatement_insert_short_of_the_plan_rolls_back(rowcount, outcome) -> None:
    """R2 (round 1): every pending row must insert, checked INSIDE the transaction."""
    db = _RecordingDb(locked=[("s1", C, 100, 700)], insert_rowcount=rowcount)
    if rowcount == 0:
        with pytest.raises(R.Refused, match="0 of 1 restatement rows inserted"):
            R.PgStore(db).append_restatements("weather_ensemble", [ROW_S1], FP_S1)
    else:
        assert R.PgStore(db).append_restatements("weather_ensemble", [ROW_S1], FP_S1) == 1
    assert db.outcomes == [outcome]


def test_a_gap_in_any_one_term_is_not_zero() -> None:
    """V08: the cash term included."""
    assert not R.Gap(1, 0, (), ()).zero
    assert not R.Gap(0, 1, (), ()).zero
    assert not R.Gap(0, 0, (("C", 1),), ()).zero
    assert not R.Gap(0, 0, (), (("C", 1),)).zero
    assert R.Gap(0, 0, (), ()).zero


def test_the_restatement_insert_writes_realized_pnl_into_its_column() -> None:
    """V10: pairs the INSERT's column list with its parameters."""
    db = _RecordingDb(locked=[("s1", C, 100, 700)])
    R.PgStore(db).append_restatements("weather_ensemble", [ROW_S1], FP_S1)
    ((sql, params),) = [
        (s, p) for s, p in db.statements if s.startswith("INSERT INTO paper_ledger_events")
    ]
    columns = [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
    assert dict(zip(columns, params, strict=True))["realized_pnl_cents"] == -1_000


def test_the_insert_conflict_target_is_the_ledgers_unique_key() -> None:
    """V11: the conflict target must BE the table's unique key (migration 028), or a
    re-run inserts a second copy instead of doing nothing."""
    import re

    migration = (
        Path(__file__).resolve().parents[3] / "migrations/versions/028_paper_ledger_events.py"
    ).read_text()
    unique = re.search(r"UNIQUE \(([^)]*)\)", migration)
    target = re.search(r"ON CONFLICT \(([^)]*)\)", R._INSERT_SQL)
    assert unique and target
    assert [c.strip() for c in target.group(1).split(",")] == [
        c.strip() for c in unique.group(1).split(",")
    ]


def test_the_money_the_apply_writes_stays_integer(tmp_path) -> None:
    """V12: no float enters the checkpoint's money."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    raw = json.loads(w.ckpt(book).read_text())
    for field_name in ("initial_equity_cents", "cash_cents", "realized_pnl_cents"):
        assert type(raw[field_name]) is int, (field_name, raw[field_name])


@pytest.mark.parametrize("state", ["activating", "reloading", "deactivating", "", "unknown"])
def test_apply_refuses_every_state_but_stopped(tmp_path, state) -> None:
    """V15: not just 'active'."""
    w = world(tmp_path)
    (book,) = w.books
    approved = plan(w)
    w.host.state = state
    before = sha(w.ckpt(book))
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and "stop it first" in text
    _untouched(w, book, before)


class _FingerprintStore(FakeStore):
    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self.fingerprints: list[dict[str, Any]] = []

    def append_restatements(self, domain, rows, fingerprints) -> int:
        self.fingerprints.append(dict(fingerprints))
        return super().append_restatements(domain, rows, fingerprints)


def test_every_restated_settle_is_locked_and_fingerprinted(tmp_path) -> None:
    """V16: both settles disagree here, so both must be locked."""
    both = {C: False, C2: True}
    w = world(tmp_path, final=both)
    w.store = _FingerprintStore(w.store.logs, both)
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    (fingerprints,) = w.store.fingerprints
    assert set(fingerprints) == {"weather_ensemble:s1", "weather_ensemble:s2"}


def test_the_ledger_is_read_in_append_order() -> None:
    """V19: the replay is the fold, and the fold is in seq order."""
    db = _RecordingDb()
    R.PgStore(db).load_events("weather")
    (sql,) = db.fetched
    assert sql.endswith("ORDER BY seq ASC")


class _RacingStore(FakeStore):
    """Another writer (the halt scrubber's clear_halt) rewrites the checkpoint mid-apply:
    right after the ledger restatement, or right after the deposit's audit row."""

    def __init__(self, logs, final, *, ckpt: Path, at: str) -> None:
        super().__init__(logs, final)
        self.ckpt, self.at = ckpt, at

    def _race(self) -> None:
        raw = json.loads(self.ckpt.read_text())
        raw["kill_switch"]["triggered"] = True
        self.ckpt.write_text(json.dumps(raw, indent=2))

    def append_restatements(self, domain, rows, fingerprints) -> int:
        n = super().append_restatements(domain, rows, fingerprints)
        if self.at == "restate":
            self._race()
        return n

    def append_event(self, ev: LedgerEvent) -> int:
        n = super().append_event(ev)
        if self.at == "deposit":
            self._race()
        return n


@pytest.mark.parametrize("at", ["restate", "deposit"])
def test_another_writer_during_the_apply_makes_it_refuse(tmp_path, at) -> None:
    """V01 (the CAS on the first save) and V02 (on the final save), driven through the apply."""
    w = world(tmp_path)
    (book,) = w.books
    approved = plan(w)
    w.store = _RacingStore(w.store.logs, FINAL, ckpt=w.ckpt(book), at=at)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and "changed since it was read" in text
    assert json.loads(w.ckpt(book).read_text())["kill_switch"]["triggered"] is True
    assert w.host.started == []


def test_the_deposit_and_the_rebased_kill_switch_land_in_one_write(tmp_path, monkeypatch) -> None:
    """V06: no checkpoint the apply writes holds the deposit beside the OLD kill-switch
    scale; the boot guard would read that pair as a loss and trip (factory.py:2745)."""
    import os

    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    approved = plan(w)
    written: list[dict[str, Any]] = []
    real_replace = os.replace

    def spy(src: Any, dst: Any) -> None:
        if Path(dst) == w.ckpt(book):
            written.append(json.loads(Path(src).read_text()))
        real_replace(src, dst)

    monkeypatch.setattr(R.os, "replace", spy)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 0, text
    with_deposit = [c for c in written if ACTION_KEY in c.get("applied_adjustment_keys", [])]
    assert with_deposit
    for c in with_deposit:
        ks = c["kill_switch"]
        assert ks["current_equity_cents"] == ks["peak_equity_cents"] == BANKROLL


def test_the_post_apply_check_reads_the_file_it_wrote(tmp_path, monkeypatch) -> None:
    """V07: when the file on disk is not the tracker in memory, the check sees the disk."""
    w = world(tmp_path)
    (book,) = w.books
    approved = plan(w)
    real_save = PnLTracker.save_checkpoint

    def off_by_one_on_the_final_save(self: PnLTracker, path: Any, **kw: Any) -> None:
        real_save(self, path, **kw)
        if (kw.get("kill_switch_state") or {}).get("peak_equity_cents") == BANKROLL:
            raw = json.loads(Path(path).read_text())
            raw["cash_cents"] += 1
            Path(path).write_text(json.dumps(raw, indent=2))

    monkeypatch.setattr(PnLTracker, "save_checkpoint", off_by_one_on_the_final_save)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and "does not fold to the checkpoint" in text
    assert w.host.started == []


def test_a_complete_action_whose_equity_moved_since_is_still_a_no_op(tmp_path) -> None:
    """Round 2, probe iii: the deposit is booked, then equity moved (the book traded, or a
    late verdict). The plan must not promise an apply that will refuse, and must not top
    up: that would erase real P&L. It writes nothing."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    raw = json.loads(w.ckpt(book).read_text())
    raw["unrealized_pnl_cents"] = 250
    w.ckpt(book).write_text(json.dumps(raw, indent=2))
    before, writes = sha(w.ckpt(book)), w.store.writes
    rc, text = w.run("--plan-out", str(tmp_path / "p2.json"))
    assert rc == 0 and "REFUSALS: none" in text and "ACTION COMPLETE" in text
    assert "equity = peak = day_start" not in text, "no promise the apply will not keep"
    assert w.run("--apply", "--plan", str(tmp_path / "p2.json"))[0] == 0
    assert sha(w.ckpt(book)) == before and w.store.writes == writes


def test_the_apply_refuses_an_equity_the_plan_did_not_project(tmp_path, monkeypatch) -> None:
    """V18: the apply re-checks equity == bankroll before the rebase, whatever the plan said."""
    w = world(tmp_path)
    (book,) = w.books
    approved = plan(w)
    real = PnLTracker.record_bankroll_reseed

    def one_cent_short(self: PnLTracker, amount_cents: int, *, key: str) -> bool:
        return real(self, amount_cents - 1, key=key)

    monkeypatch.setattr(PnLTracker, "record_bankroll_reseed", one_cent_short)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and "equity after the re-seed is 99999" in text
    assert w.host.started == []


# ── round 2 (#2358): the deposit resumes, a completed action is a no-op, --verify ──


class _Kill(KeyboardInterrupt):
    """A kill AFTER a step's write landed (the round-2 probes' shape)."""


def _kill_after_the_audit_row(w: World, monkeypatch) -> None:
    approved = plan(w)
    real = w.store.append_event

    def lands_then_dies(ev: LedgerEvent) -> int:
        real(ev)
        raise _Kill("killed after the audit row")

    monkeypatch.setattr(w.store, "append_event", lands_then_dies)
    with pytest.raises(_Kill):
        w.run("--apply", "--plan", str(approved))
    monkeypatch.setattr(w.store, "append_event", real)


def test_a_late_verdict_after_a_kill_is_resumed_with_a_top_up(tmp_path, monkeypatch) -> None:
    """STUCK-K4 (i). The audit row (-100) landed; the checkpoint never took it; then C2's
    verdict finalized, a new DISAGREE (-500). Every re-plan used to refuse. Now the row is
    booked as it stands and a top-up closes the rest."""
    w = world(tmp_path, final={C: False}, determined={C2: True}, peak=1_680_701)
    (book,) = w.books
    _kill_after_the_audit_row(w, monkeypatch)
    w.store.final[C2] = True
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [(ACTION_KEY, -100), (f"{ACTION_KEY}:topup-1", 500)]
    _assert_clean_end_state(w, book)
    assert _drive_healer(w, book, monkeypatch) == []


def test_a_position_on_a_final_verdict_mid_action_is_a_warning_never_a_start(
    tmp_path, monkeypatch
) -> None:
    """Round 4 (b). Until round 4 this was STUCK-K4 (ii): C3 finalized mid-action, the plan
    refused "let the book settle them", and the test had the BOOK settle C3 before the
    re-plan. Running the book mid-action is exactly what round 4 forbids (it now refuses to
    boot). So in flight a stranded position is a WARNING with the equity move, the action
    completes without it, and C3 settles on the venue's verdict when the book runs after."""
    w = world(tmp_path, determined={C3: True}, peak=1_680_701)
    (book,) = w.books
    _kill_after_the_audit_row(w, monkeypatch)
    w.store.final[C3] = True
    rc, text = w.run()
    assert rc == 0, text
    assert "IN FLIGHT" in text and "WARNING:" in text and "FINAL venue verdict" in text
    # C3 is open in the checkpoint AND the ledger: one position, counted once (round 4, A11)
    assert f"1 open position(s) sit on a FINAL venue verdict ({C3})" in text, text
    assert "move equity off the bankroll by +200c" in text, text  # C3 is the checkpoint's
    assert "settle them" not in text and "Let the book" not in text
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [(ACTION_KEY, -100)]
    ck = _assert_clean_end_state(w, book)
    assert C3 in ck.open_position_ids, "the action does not settle positions"
    ck.settle_contract(C3, True)  # the book, after completion, on the venue's verdict
    assert ck.total_equity_cents == BANKROLL + 200, "the move the warning printed"


def test_a_position_finalized_at_a_price_mid_action_warns_with_that_prices_move(
    tmp_path, monkeypatch
) -> None:
    """#2393 round 1 (F2): the same in-flight warning for a market the venue finalized at a
    price; its equity move is the book's payout AT that price (C3 = YES 4 @ 50 at 99c is
    4 x 99 - 200 = +196c, where a YES settle would be +200c)."""
    w = world(tmp_path, determined={C3: True}, peak=1_680_701)
    (book,) = w.books
    _kill_after_the_audit_row(w, monkeypatch)
    w.store.determined.pop(C3)
    w.store.fractional[C3] = 99
    rc, text = w.run()
    assert rc == 0, text
    assert f"1 open position(s) sit on a FINAL venue verdict ({C3})" in text, text
    assert "move equity off the bankroll by +196c" in text, text


def test_a_late_disagreement_after_a_completed_action_is_reported_not_restated(
    tmp_path, monkeypatch
) -> None:
    """Probe iii with a kill before the start: every write landed, then C2 finalized. The
    action is complete; the new disagreement is reported as outstanding (a new action's
    job), and nothing is written."""
    w = world(tmp_path, final={C: False}, determined={C2: True}, peak=1_680_701)
    (book,) = w.books
    approved = plan(w)

    def dies(unit: str) -> None:
        raise _Kill("killed before the start")

    monkeypatch.setattr(w.host, "start", dies)
    with pytest.raises(_Kill):
        w.run("--apply", "--plan", str(approved))
    monkeypatch.undo()
    w.store.final[C2] = True
    before, writes = sha(w.ckpt(book)), w.store.writes
    rc, text = w.run("--plan-out", str(tmp_path / "p2.json"))
    assert rc == 0 and "ACTION COMPLETE" in text and "outstanding: 1 settle(s)" in text
    assert w.run("--apply", "--plan", str(tmp_path / "p2.json"))[0] == 0
    assert sha(w.ckpt(book)) == before and w.store.writes == writes
    assert w.host.started == [book.unit]


class _LosingAuditStore(FakeStore):
    """Acknowledges the audit row and writes nothing."""

    def append_event(self, ev: LedgerEvent) -> int:
        return 1


@pytest.mark.parametrize(
    ("final", "store_cls", "reseeds"),
    [
        ({C: False, C2: True}, "_DoublingStore", 800),  # D = +400, doubled
        ({C: False, C2: True}, "_LosingAuditStore", 0),  # D = +400, lost
        (FINAL, "_DoublingStore", -200),  # D = -100, doubled
        (FINAL, "_LosingAuditStore", 0),  # D = -100, lost
    ],
    ids=["doubled+D", "lost+D", "doubled-D", "lost-D"],
)
def test_the_identity_refuses_a_deposit_row_off_in_either_direction(
    tmp_path, final, store_cls, reseeds
) -> None:
    """X10a: `!=`, not `>` or `<`. paper-weather's deposit is POSITIVE (+136,080), the
    ensemble's negative; a row doubled or lost must refuse in both signs."""
    w = world(tmp_path, final=final)
    (book,) = w.books
    approved = plan(w)
    w.store = globals()[store_cls](w.store.logs, final)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and f"plus the ledger's re-seeds {reseeds}" in text
    assert w.host.started == []


def test_a_checkpoint_booking_a_deposit_the_ledger_lost_refuses(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.store.logs[book.ledger_domain] = [
        e for e in w.store.logs[book.ledger_domain] if e.contract_id != "_BANKROLL_"
    ]
    rc, text = w.run()
    assert rc == 1 and "the ledger does not hold" in text


def test_verify_passes_after_the_action_and_writes_nothing(tmp_path) -> None:
    w = world(tmp_path)
    (book,) = w.books
    rc, text = w.run("--verify")
    assert rc == 1 and "has not booked" in text, "before the action"
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = "active"
    before, writes = sha(w.ckpt(book)), w.store.writes
    rc, text = w.run("--verify")
    assert rc == 0 and f"VERIFY {book.name}: PASS" in text
    assert sha(w.ckpt(book)) == before and w.store.writes == writes


def test_verify_reports_a_later_disagreement_as_outstanding_not_a_failure(tmp_path) -> None:
    """Round 3: a settle that disagrees only after the action completed is one the complete
    path deliberately does not top up over. --verify must not FAIL on it forever; it is
    reported on its own line, for a new action."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = "active"
    w.store.final[C2] = True  # a settle the action did not restate now disagrees
    rc, text = w.run("--verify")
    assert rc == 0, text
    assert f"VERIFY {book.name}: PASS" in text
    assert f"OUTSTANDING {book.name}: 1 settle(s)" in text, text


@pytest.mark.parametrize("fault", ["unit-inactive", "doubled-row"])
def test_verify_fails_on_each_fact_it_checks(tmp_path, fault) -> None:
    from sibyl.learning.account_reconciliation import bankroll_reseed_event

    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = "inactive" if fault == "unit-inactive" else "active"
    if fault == "doubled-row":
        w.store.logs[book.ledger_domain].append(
            bankroll_reseed_event(
                domain=book.ledger_domain, key=f"{ACTION_KEY}:x", amount_cents=-100, occurred_at=T0
            )
        )
    rc, text = w.run("--verify")
    assert rc == 1 and f"VERIFY {book.name}: FAIL" in text


def _mark(w: World, book, cents: int) -> None:
    """The book's equity moves (a new mark), as it does while the unit runs."""
    raw = json.loads(w.ckpt(book).read_text())
    raw["unrealized_pnl_cents"] += cents
    w.ckpt(book).write_text(json.dumps(raw, indent=2))


def test_two_kills_with_drift_between_them_number_their_top_ups(tmp_path, monkeypatch) -> None:
    """The top-up key is derived and COUNTED: a second one is topup-2, never a second
    write under topup-1 (which ON CONFLICT would silently drop)."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    _kill_after_the_audit_row(w, monkeypatch)  # the deposit row (-100) lands
    _mark(w, book, 250)
    _kill_after_the_audit_row(w, monkeypatch)  # the -250 top-up lands; the checkpoint again not
    _mark(w, book, 40)
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [
        (ACTION_KEY, -100),
        (f"{ACTION_KEY}:topup-1", -250),
        (f"{ACTION_KEY}:topup-2", -40),
    ]
    _assert_clean_end_state(w, book)


def test_a_complete_action_whose_ledger_drifted_does_not_start_the_unit(tmp_path) -> None:
    """The no-op apply still checks what the action wrote before starting anything, and
    since round 4 the DRY RUN makes the same check: it never says "none" for an apply
    that will refuse (round 3; this test pinned the plan's "none" until then)."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.store.logs[book.ledger_domain].append(fill(book.ledger_domain, C, "yes", 10, 1, "stray"))
    out = w.root / "plan-drifted.json"
    rc, text = w.run("--plan-out", str(out))
    assert rc == 1 and "the action is complete but" in text and "does not fold" in text
    rc, text = w.run("--apply", "--plan", str(out))
    assert rc == 2 and "the action is complete but" in text and "does not fold" in text
    assert w.host.started == [book.unit], "only the first apply started it"


def test_a_row_under_the_action_key_that_is_not_a_top_up_is_foreign(tmp_path) -> None:
    """Only the deposit and COUNTED top-ups are this action's rows; anything else under
    its key is history it did not write, refused rather than booked."""
    from sibyl.learning.account_reconciliation import bankroll_reseed_event

    w = world(tmp_path)
    (book,) = w.books
    w.store.logs[book.ledger_domain].append(
        bankroll_reseed_event(
            domain=book.ledger_domain, key=f"{ACTION_KEY}:other", amount_cents=7, occurred_at=T0
        )
    )
    rc, text = w.run()
    assert rc == 1 and "did not write" in text and f"{ACTION_KEY}:other" in text


# ── round 4: no unit runs while the action is in flight, nothing undoes it ────────────


def _cas_refuses_after_the_ledger_write(w: World, book, monkeypatch) -> None:
    """Round 3's F1 trigger, no kill needed: the ledger restatement lands, then another
    writer (``clear_halt``, say) rewrites the checkpoint, so CAS#1 refuses."""
    real = w.store.append_restatements

    def lands_then_the_file_moves(domain, rows, fps) -> int:
        n = real(domain, rows, fps)
        w.ckpt(book).write_text(w.ckpt(book).read_text() + "\n")
        return n

    monkeypatch.setattr(w.store, "append_restatements", lands_then_the_file_moves)


def test_f1_a_refusal_after_the_ledger_write_is_resumed_never_healed_away(
    tmp_path, monkeypatch, caplog
) -> None:
    """Round 3, F1, end to end. Before round 4, the refusal text told the operator to
    start the unit; the REAL boot healer then rebuilt the ledger from the unrestated
    checkpoint and quarantined the restatement; the re-plan restated nothing, the deposit
    swallowed the restatement, and --verify PASSED on a wrong book."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    p = plan(w)
    _cas_refuses_after_the_ledger_write(w, book, monkeypatch)
    rc, text = w.run("--apply", "--plan", str(p))
    assert rc == 2 and "changed since it was read" in text, text
    assert f"DO NOT start {book.unit}" in text, "a refusal after a write never invites a start"
    assert w.host.started == []
    monkeypatch.undo()

    # the book is (wrongly) started anyway: the healer must not undo the action
    with caplog.at_level(logging.DEBUG, logger="sibyl.cli.factory"):
        assert _drive_healer(w, book, monkeypatch) == []
    assert any(
        "REFUSED" in r.getMessage() and "venue_restatement" in r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR
    )

    rc, text = w.run()
    assert rc == 0, text
    assert "IN FLIGHT" in text and "(0 pending, 1 already in the ledger)" in text
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [(ACTION_KEY, -100)], "the uninterrupted apply's deposit"
    ck = _assert_clean_end_state(w, book)
    assert "weather_ensemble:s1:venue_restatement" in ck.applied_adjustment_keys


def test_f2_a_second_re_baseline_carries_the_actions_deposit_row(tmp_path, monkeypatch) -> None:
    """Round 3, F2. Killed after the deposit's audit row (S4), and then the ledger gains a
    row the checkpoint lacks, so the re-plan re-baselines AGAIN. Before round 4 that
    re-baseline quarantined the deposit row (the seed carried no _BANKROLL_ rows), booked
    it anyway, and refused at the identity after three writes: STUCK. Now the action's
    own row is carried through the re-seed, and book_rows is read from the simulated
    post-re-baseline log."""
    w = world(tmp_path, gap_book=True, peak=1_680_701)
    (book,) = w.books
    key = f"{book.ledger_domain}:bankroll_reseed:{R.RESEED_ACTION}"
    _kill_after_the_audit_row(w, monkeypatch)
    (deposit,) = _bankroll_rows(w, book)
    assert deposit[0] == key and len(w.store.quarantine) == 1
    w.store.logs[book.ledger_domain].append(
        fill(book.ledger_domain, C3, "yes", 50, 1, f"{book.ledger_domain}:stray")
    )
    rc, text = w.run()
    assert rc == 0, text
    assert "IN FLIGHT" in text and "RE-BASELINE" in text and "(booked from the ledger)" in text
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, book) == [deposit], "carried through the second re-seed, once"
    assert len(w.store.quarantine) == 2, "a resume can make two batches; the runbook quotes both"
    _assert_clean_end_state(w, book)


def test_m2_a_heal_after_the_action_keeps_the_bankroll_row(tmp_path, monkeypatch) -> None:
    """Round 3, M2. Any later boot heal (a drift the action did not cause) re-seeds the
    book. Before round 4 the seed held no _BANKROLL_ rows, so R3's identity failed for
    good. The REAL healer's seed now carries the row, unchanged."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.store.logs[book.ledger_domain].append(_drift_row(book, "x:operator_adjustment"))
    calls = _drive_healer(w, book, monkeypatch)
    assert calls, "vacuous: the drift did not reach the healer"
    (args, _kw), *_ = calls
    seed = args[1]
    carried = [(e.idempotency_key, e.price_cents) for e in seed if e.contract_id == "_BANKROLL_"]
    assert carried == [(ACTION_KEY, -100)]


def test_an_in_flight_refusal_ends_with_do_not_start(tmp_path, monkeypatch) -> None:
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    _kill_after_the_audit_row(w, monkeypatch)
    from sibyl.learning.account_reconciliation import bankroll_reseed_event

    w.store.logs[book.ledger_domain].append(
        bankroll_reseed_event(
            domain=book.ledger_domain, key="someone:else", amount_cents=5, occurred_at=T0
        )
    )
    rc, text = w.run()
    assert rc == 1 and "did not write" in text
    assert text.rstrip().endswith(
        f"DO NOT start {book.unit}: this action is in flight. Fix the cause and re-run --apply."
    ), text
    assert "settle them" not in text


def test_a_complete_book_whose_unit_runs_is_skipped_not_refused(tmp_path) -> None:
    """Round 3: a two-book resume after one book finished refused that book for being
    active. A complete, active book has nothing to do: it is reported and skipped, and
    never started twice."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = "active"
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert f"COMPLETE {book.name}: {book.unit} already running, nothing to do" in text
    assert w.host.started == [book.unit]


def test_verify_reports_an_unreadable_book_as_a_fail_line(tmp_path, monkeypatch) -> None:
    """Round 3: a ReconciliationError escaped --verify, so no FAIL line and the later
    books went unverified. Now it is that book's FAIL line."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = "active"
    real = w.store.venue_verdicts

    def lookup_failed(tickers, *, domain):
        return replace(real(tickers, domain=domain), lookup_failed=True)

    monkeypatch.setattr(w.store, "venue_verdicts", lookup_failed)
    rc, text = w.run("--verify")
    assert rc == 1 and f"VERIFY {book.name}: FAIL: could not verify" in text, text


def test_verify_takes_no_plan(tmp_path) -> None:
    w = world(tmp_path)
    with pytest.raises(SystemExit):
        w.run("--verify", "--plan", str(tmp_path / "plan.json"))


@pytest.mark.parametrize("state", ["active", "activating", "reloading"])
def test_a_complete_running_book_with_problems_is_skipped_with_a_warning(tmp_path, state) -> None:
    """Round 4, A5: a complete book whose unit runs is never told to stop, whatever its
    post-action problems. Told to, the operator stopped it, the plan then refused it, and
    the script never started it again, blocking the other book of a two-book resume. Its
    problems are printed as a WARNING, for --verify to judge."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = state
    w.store.logs[book.ledger_domain].append(fill(book.ledger_domain, C, "yes", 10, 1, "stray"))
    out = w.root / "plan-drifted.json"
    assert w.run("--plan-out", str(out))[0] == 1
    rc, text = w.run("--apply", "--plan", str(out))
    assert rc == 0, text
    assert f"COMPLETE {book.name}: {book.unit} already running, nothing to do" in text
    assert f"WARNING {book.name}: the action is complete but" in text and "does not fold" in text
    assert "the action is complete but the action is complete" not in text, "round 6: doubled"
    assert "stop it first" not in text
    assert w.host.started == [book.unit]


@pytest.mark.parametrize("state", ["deactivating", "unknown", ""])
def test_a_complete_book_neither_running_nor_stopped_is_reported_as_it_is(tmp_path, state):
    """Round 6: a state that is neither running nor stopped is named, never read as
    'already running', and a complete book is still never asked to stop."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.host.state = state
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 2, text
    assert f"{book.unit} is {state!r}, neither running nor stopped" in text
    assert "already running" not in text and "stop it first" not in text
    assert w.host.started == [book.unit]


def test_a_missing_checkpoint_is_a_clean_refusal_naming_the_remedy(tmp_path) -> None:
    """Round 4, A9: the dry run raised FileNotFoundError on a lost checkpoint. It is a
    REFUSED line that names the remedy."""
    w = world(tmp_path)
    (book,) = w.books
    w.ckpt(book).unlink()
    rc, text = w.run()
    assert rc == 2, text
    assert f"REFUSED {book.name}:" in text and "does not exist" in text
    assert "restore the NEWEST checkpoint taken after the action completed" in text
    assert "never a pre-action backup once the book has traded" in text
    assert "data/paper_state_weather_v2.json.bak-wx-cleanup-20260701" in text
    assert "stop and run --verify before anything else" in text
    assert "Never delete the ledger's _BANKROLL_ rows" in text


def test_verify_at_s1_names_the_action_in_flight(tmp_path, monkeypatch) -> None:
    """Round 4, A15: at S1 the ledger holds a restatement the checkpoint has not booked;
    --verify says so in words (the `unapplied = []` mutant survived round 4)."""
    w = world(tmp_path, peak=1_680_701)
    (book,) = w.books
    p = plan(w)
    _cas_refuses_after_the_ledger_write(w, book, monkeypatch)
    assert w.run("--apply", "--plan", str(p))[0] == 2
    monkeypatch.undo()
    w.host.state = "active"
    rc, text = w.run("--verify")
    assert rc == 1, text
    assert (
        "1 restatement(s) in the ledger the checkpoint has not booked (the action is in flight)"
        in text
    )


def test_verify_on_a_missing_checkpoint_carries_the_remedy(tmp_path) -> None:
    """Round 6: --verify's FAIL line for a lost checkpoint names which checkpoint to restore."""
    w = world(tmp_path)
    (book,) = w.books
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    w.ckpt(book).unlink()
    rc, text = w.run("--verify")
    assert rc == 1 and "could not verify: FileNotFoundError" in text
    assert "restore the NEWEST checkpoint taken after the action completed" in text


def test_the_store_decodes_ledger_rows_with_the_one_shared_parser():
    """tau's verify (2026-09-30): the store kept a byte-equivalent copy of the ledger row
    parser. It now decodes through paper_ledger._decode_events, as both ledger readers do."""
    from datetime import UTC, datetime

    import sibyl.learning.paper_ledger as pl

    assert R._decode_events is pl._decode_events
    assert R._EVENTS_SQL is pl._EVENTS_SQL  # the decoder is positional: one query too
    row = ("weather", "paper", "fill", "KXHIGHNY-26SEP25-B80.5", "yes", 2, 40, 1, 1, None,
           datetime(2026, 9, 26, 12, tzinfo=UTC), None, "k1")  # fmt: skip

    later = row[:10] + (datetime(2026, 9, 26, 13, tzinfo=UTC), None, "k0")

    class _Db:
        def fetch_all(self, sql, params):
            assert params == ("weather", "paper") and "ORDER BY seq ASC" in sql
            return [row, later]  # the DB's seq order: a reversal or a key sort reads k0 first

    got = R.PgStore(_Db()).load_events("weather")
    assert got == pl._decode_events([row, later])
    assert [e.idempotency_key for e in got] == ["k1", "k0"]  # the DB's order, kept


# ── the economics book (operator decision 2026-10-12, "Proper: capture econ verdicts") ──
#
# The weather books first: whatever the economics book adds, the two weather books must do
# exactly what they did. GOLDEN is the base tree's own output (origin/main 1d2d6969d), for
# the ensemble fixture and the paper-weather gap fixture: the dry-run text, the plan file,
# the apply text, every ledger row, the written checkpoint, the quarantine batch, the
# re-plan of the completed action and --verify. Only what a run cannot repeat is masked: the
# tmp directory, the checkpoint's sha256 (the checkpoint carries the tracker's start_time)
# and that start_time.

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "restate_weather_books_golden.json"


def _weather_snapshot(root: Path) -> dict[str, Any]:
    import re

    def norm(text: str) -> str:
        text = text.replace(str(root), "<tmp>")
        text = re.sub(r"sha256 [0-9a-f]{16}", "sha256 <sha>", text)
        return re.sub(r'"[0-9a-f]{64}"', '"<sha>"', text)

    snap: dict[str, Any] = {}
    for name, kw in (("ens", {"peak": 1_680_701}), ("gap", {"gap_book": True, "peak": 1_680_701})):
        d = root / name
        d.mkdir()
        w = world(d, **kw)
        (book,) = w.books
        rc, text = w.run("--plan-out", str(d / "plan.json"))
        snap[f"{name}.dry"] = [rc, norm(text)]
        snap[f"{name}.plan"] = json.loads(norm((d / "plan.json").read_text()))
        rc, text = w.run("--apply", "--plan", str(d / "plan.json"))
        snap[f"{name}.apply"] = [rc, norm(text)]
        snap[f"{name}.ledger"] = [
            [e.domain, e.event_type, e.contract_id, e.side, e.quantity, e.price_cents,
             e.realized_pnl_cents, e.idempotency_key]
            for e in w.store.logs[book.ledger_domain]
        ]  # fmt: skip
        ck = json.loads(w.ckpt(book).read_text())
        ck.pop("start_time")
        ck.pop("pnl_history", None)
        snap[f"{name}.checkpoint"] = ck
        snap[f"{name}.quarantine"] = [list(q) for q in w.store.quarantine]
        rc, text = w.run()
        snap[f"{name}.replan"] = [rc, norm(text)]
        w.host.state = "active"
        rc, text = w.run("--verify")
        snap[f"{name}.verify"] = [rc, norm(text)]
        snap[f"{name}.started"] = list(w.host.started)
    return snap


def test_the_weather_books_are_byte_for_byte_unchanged(tmp_path) -> None:
    assert _weather_snapshot(tmp_path) == json.loads(GOLDEN.read_text())


def test_the_weather_book_declarations_are_unchanged() -> None:
    """The real BOOKS rows for weather, field by field: the 2358 action, its deposit to the
    bankroll, and the weather captures."""
    pw, ens = (
        next(b for b in R.BOOKS if b.name == n) for n in ("paper-weather", "paper-weather-ensemble")
    )
    assert R.RESTATE_2358 == R.Action("restate-2358", deposit_to_bankroll=True)
    assert (pw.ledger_domain, pw.venue_domain, pw.unit, pw.config, pw.checkpoint, pw.action) == (
        "weather", "weather", "sibyl-paper-weather.service", "/etc/sibyl/paper_weather.toml",
        "data/paper_state_weather_v2.json", R.RESTATE_2358,
    )  # fmt: skip
    assert pw.rebaseline_ledger and "#2376" in pw.rebaseline_note
    assert (ens.ledger_domain, ens.venue_domain, ens.unit, ens.config, ens.checkpoint) == (
        "weather_ensemble", "weather", "sibyl-paper-weather-ensemble.service",
        "/etc/sibyl/paper_weather_ensemble.toml", "data/paper_weather_ensemble_state.json",
    )  # fmt: skip
    assert ens.action == R.RESTATE_2358 and not ens.rebaseline_ledger


ECON = next((b for b in R.BOOKS if b.name == "paper-economics"), None)
ECON_BANKROLL = 1_000_000
G15, G20, G25 = "KXGDP-26JUL30-T1.5", "KXGDP-26JUL30-T2.0", "KXGDP-26JUL30-T2.5"
#: The venue finalized all three NO (expiration_value 1.5; gmk venue_determination, read
#: 2026-10-14 11:39Z). "More than 1.5" on a print of exactly 1.5 is NO.
ECON_FINAL = {G15: False, G20: False, G25: False}


def econ_history() -> list[LedgerEvent]:
    """The economics ledger's own July GDP rows, read on gmk 2026-10-14 (domain economics,
    account paper): the boot seed's realized row, then NO 29@54 on T2.5, NO 39@34 on T2.0,
    NO 50@11 on T1.5. T1.5 was settled YES (-550c); T2.0 and T2.5 NO (+2,574c, +1,334c)."""
    d = "economics"
    seed = LedgerEvent(
        domain=d,
        event_type="adjustment",
        contract_id="__seed_realized__",
        side="",
        quantity=0,
        price_cents=0,
        occurred_at=T0,
        idempotency_key="seed-realized|economics",
        realized_pnl_cents=-3_170,
    )
    return [
        seed,
        fill(d, G25, "no", 54, 29, "fill|G25"),
        fill(d, G20, "no", 34, 39, "fill|G20"),
        fill(d, G15, "no", 11, 50, "fill|G15"),
        settle(d, G15, True, -550, "settlement|G15"),
        settle(d, G20, False, 2_574, "settlement|G20"),
        settle(d, G25, False, 1_334, "settlement|G25"),
    ]


def econ_world(tmp_path: Path, *, final: dict[str, bool] | None = None) -> World:
    """The REAL economics BOOKS row, its checkpoint the fold of its ledger, on its own
    config's risk numbers (configs/paper_economics.toml: 1,000,000, 5% daily, 8% drawdown)."""
    assert ECON is not None, "BOOKS declares no paper-economics book"
    log = econ_history()
    tracker = fold_to_tracker(log, ECON_BANKROLL)
    tracker.new_trading_day()
    _write_checkpoint(tmp_path / ECON.checkpoint, tracker)
    return World(
        tmp_path,
        (ECON,),
        FakeHost((ECON,)),
        FakeStore({"economics": log}, ECON_FINAL if final is None else final),
        bankroll=ECON_BANKROLL,
        max_daily_loss_pct=0.05,
        max_drawdown_pct=0.08,
        book_args=("--book", "paper-economics"),
    )


def _econ_key() -> str:
    assert ECON is not None
    return f"economics:bankroll_reseed:{ECON.action.key}"


def test_the_economics_book_is_declared_as_its_unit_and_its_config_run_it(
    tmp_path, monkeypatch
) -> None:
    """Read from the repo's own bytes, not from this test's say-so: the unit file's
    ExecStart passes the declared --config, and that config (resolved against the checkout,
    as the unit's WorkingDirectory does, from ANY working directory) writes the declared
    checkpoint and holds the bankroll the action's identity is built on."""
    assert ECON is not None, "BOOKS declares no paper-economics book"
    assert (ECON.ledger_domain, ECON.venue_domain, ECON.unit, ECON.checkpoint) == (
        "economics", "economics", "sibyl-paper-economics.service",
        "data/paper_economics_state.json",
    )  # fmt: skip
    assert ECON.action.deposit_to_bankroll is False
    assert ECON.action.key != R.RESEED_ACTION, "not the weather ruling's action"
    assert not ECON.rebaseline_ledger, "P1 is paper-weather's ruling only"
    unit = (SCRIPT.parents[1] / "deploy" / "systemd-user" / ECON.unit).read_text()
    (exec_start,) = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
    assert R._config_arg(exec_start) == ECON.config
    assert "WorkingDirectory=/home/sibyl/sibyl" in unit.splitlines()
    monkeypatch.chdir(tmp_path)
    risk = R.read_config(ECON.config)
    assert (risk.checkpoint_path, risk.bankroll_cents) == (ECON.checkpoint, ECON_BANKROLL)
    assert (risk.max_daily_loss_pct, risk.max_drawdown_pct) == (0.05, 0.08)


def test_each_book_asks_the_venue_for_its_own_domain(tmp_path) -> None:
    """The module-level VENUE_DOMAIN = "weather" asked the economics book's contracts under
    weather, where no economics capture lives: every settle NO_VERDICT, nothing restated."""
    (tmp_path / "e").mkdir()
    (tmp_path / "w").mkdir()
    e, w = econ_world(tmp_path / "e"), world(tmp_path / "w")
    assert e.run()[0] == 0 and w.run()[0] == 0
    assert e.store.verdict_domains == ["economics"]
    assert w.store.verdict_domains == ["weather"]


def test_the_pg_store_reads_the_captures_of_the_domain_it_is_asked_for() -> None:
    class _VerdictDb:
        def __init__(self) -> None:
            self.params: list[Any] = []

        def fetch_all_dicts(self, sql: str, params: Any) -> list[dict]:
            self.params.append(params)
            return []

    db = _VerdictDb()
    R.PgStore(db).venue_verdicts([G15], domain="economics")
    assert db.params == [("economics", [G15])]


def test_the_economics_dry_run_restates_one_settle_and_books_no_deposit(tmp_path) -> None:
    """The real shape: NO 50 @ 11c settled YES (-550c), the venue finalized NO (+4,450c):
    one DISAGREE, +5,000c; the re-seed is the 0c marker; nothing is written."""
    w = econ_world(tmp_path)
    before = sha(w.ckpt(ECON))
    rc, text = w.run()
    assert rc == 0, text
    assert sha(w.ckpt(ECON)) == before and w.store.writes == 0 and w.host.started == []
    assert "settles: agree 2  disagree 1" in text, text
    assert "restatement: 1 settle(s), sum 5000c (1 pending, 0 already in the ledger)" in text
    assert "equal, no re-baseline" in text
    eq = ECON_BANKROLL - 3_170 - 550 + 2_574 + 1_334
    assert f"equity: now {eq}c -> restated {eq + 5_000}c -> re-seed {_econ_key()} +0c -> " in text
    assert f"after the action: NO DEPOSIT (action {ECON.action.key}" in text
    assert "triggered False" in text
    assert "equity = peak = day_start" not in text
    assert "REFUSALS: none" in text


def test_the_economics_apply_restates_both_stores_and_books_only_the_0c_marker(
    tmp_path, monkeypatch
) -> None:
    import sibyl.learning.paper_ledger as pl

    w = econ_world(tmp_path)
    raw_before = json.loads(w.ckpt(ECON).read_text())
    ck_before = PnLTracker.from_checkpoint(w.ckpt(ECON))
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    new = w.store.logs["economics"][len(econ_history()) :]
    assert [
        (e.event_type, e.contract_id, e.price_cents, e.realized_pnl_cents, e.idempotency_key)
        for e in new
    ] == [
        ("adjustment", G15, 0, 5_000, "settlement|G15:venue_restatement"),
        ("adjustment", "_BANKROLL_", 0, None, _econ_key()),
    ]
    ck = PnLTracker.from_checkpoint(w.ckpt(ECON))
    raw = json.loads(w.ckpt(ECON).read_text())
    assert ck._initial_equity_cents == ECON_BANKROLL  # noqa: SLF001  # no deposit
    assert ck.realized_pnl_cents == ck_before.realized_pnl_cents + 5_000
    assert ck._cash_cents == ck_before._cash_cents + 5_000  # noqa: SLF001
    assert ck.total_equity_cents == ck_before.total_equity_cents + 5_000
    assert ck.applied_adjustment_keys == {"settlement|G15:venue_restatement", _econ_key()}
    # no new epoch: the risk sections and the tracker's own day are written back as read
    assert raw["kill_switch"] == raw_before["kill_switch"]
    assert raw["drawdown"] == raw_before["drawdown"]
    assert raw["day_start_equity_cents"] == raw_before["day_start_equity_cents"]
    # the boot's two in-flight checks both pass, and the healer finds nothing to heal
    log = w.store.load_events("economics")
    assert pl.checkpoint_in_flight(ck) == [] and pl.in_flight_keys(log, ck) == []
    folded = fold_to_tracker(log, ck._initial_equity_cents)  # noqa: SLF001
    assert (folded._cash_cents, folded.realized_pnl_cents) == (
        ck._cash_cents,
        ck.realized_pnl_cents,
    )  # noqa: SLF001
    assert _drive_healer(w, ECON, monkeypatch) == []
    assert w.host.started == [ECON.unit]
    # --verify passes once the unit runs; a re-plan is the completed action's no-op
    w.host.state = "active"
    rc, text = w.run("--verify")
    assert rc == 0 and f"VERIFY {ECON.name}: PASS" in text, text
    w.host.state = "inactive"
    before, writes = sha(w.ckpt(ECON)), w.store.writes
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0 and f"COMPLETE {ECON.name}" in text, text
    assert sha(w.ckpt(ECON)) == before and w.store.writes == writes
    # every lookup (the plans, the apply's re-plans, --verify) asked the economics captures
    assert len(w.store.verdict_domains) == 5, w.store.verdict_domains  # plan, apply x2, verify
    assert set(w.store.verdict_domains) == {"economics"}


def test_the_restated_equity_is_what_the_boot_reads_and_its_gates_stay_monotone(tmp_path) -> None:
    """The boot's desync guard (factory._ledger_baseline_rebase_plan) on the written
    checkpoint: the restatement RAISES equity by 5,000c against the carried kill-switch
    snapshot, so whatever the guard decides can only tighten (never 'would_loosen')."""
    from sibyl.cli.factory import _ledger_baseline_rebase_plan

    w = econ_world(tmp_path)
    assert w.run("--apply", "--plan", str(plan(w)))[0] == 0
    ck = PnLTracker.from_checkpoint(w.ckpt(ECON))
    aux = ck.auxiliary_state
    assert ck.total_equity_cents - aux["kill_switch"]["current_equity_cents"] == 5_000
    zero_tol = _ledger_baseline_rebase_plan(
        paper=True,
        ledger_equity_cents=ck.total_equity_cents,
        kill_switch_snapshot=aux["kill_switch"],
        drawdown_snapshot=aux["drawdown"],
        tolerance_cents=0,
    )
    assert zero_tol is not None and zero_tol.apply and zero_tol.reason == "tightening_rebase"
    assert zero_tol.peak_equity_cents == ck.total_equity_cents


def test_a_killed_economics_apply_resumes_on_its_0c_row_and_never_tops_up(
    tmp_path, monkeypatch
) -> None:
    """The 0c marker landed and the checkpoint never took it; then the book's mark moved.
    A deposit action would top up to the bankroll; this one has no target: the row is
    booked as it stands and nothing else is written."""
    w = econ_world(tmp_path)
    _kill_after_the_audit_row(w, monkeypatch)
    _mark(w, ECON, 250)
    restated = PnLTracker.from_checkpoint(w.ckpt(ECON)).total_equity_cents
    rc, text = w.run()
    assert rc == 0, text
    assert "IN FLIGHT" in text and f"{_econ_key()} +0c (booked from the ledger)" in text, text
    assert "topup" not in text
    rc, text = w.run("--apply", "--plan", str(plan(w)))
    assert rc == 0, text
    assert _bankroll_rows(w, ECON) == [(_econ_key(), 0)]
    ck = PnLTracker.from_checkpoint(w.ckpt(ECON))
    assert ck.total_equity_cents == restated and ck._initial_equity_cents == ECON_BANKROLL  # noqa: SLF001


def test_a_no_deposit_action_refuses_a_row_under_its_key_that_moves_money(tmp_path) -> None:
    from sibyl.learning.account_reconciliation import bankroll_reseed_event

    w = econ_world(tmp_path)
    w.store.logs["economics"].append(
        bankroll_reseed_event(domain="economics", key=_econ_key(), amount_cents=7, occurred_at=T0)
    )
    rc, text = w.run()
    assert rc == 1, text
    assert (
        f"deposits nothing, but the ledger holds re-seed row(s) under its key that move money: [('{_econ_key()}', 7)]"
        in text
    )


def test_the_economics_apply_refuses_an_equity_the_plan_did_not_project(
    tmp_path, monkeypatch
) -> None:
    w = econ_world(tmp_path)
    approved = plan(w)
    projected = PnLTracker.from_checkpoint(w.ckpt(ECON)).total_equity_cents + 5_000
    real = PnLTracker.record_bankroll_reseed

    def one_cent_short(self: PnLTracker, amount_cents: int, *, key: str) -> bool:
        return real(self, amount_cents - 1, key=key)

    monkeypatch.setattr(PnLTracker, "record_bankroll_reseed", one_cent_short)
    rc, text = w.run("--apply", "--plan", str(approved))
    assert rc == 2 and f"equity after the re-seed is {projected - 1}, not {projected}" in text
    assert f"DO NOT start {ECON.unit}" in text and w.host.started == []


def test_the_economics_book_refuses_the_weather_bankroll(tmp_path) -> None:
    """--bankroll is each book's config bankroll: naming the economics book with the
    weather runbook's bankroll cannot plan it (without --book it is not reached at all:
    test_an_economics_world_without_book_is_never_touched)."""
    w = econ_world(tmp_path)
    lines: list[str] = []
    rc = R.run(
        ["--bankroll", str(BANKROLL), "--book", "paper-economics"],
        repo_root=w.root,
        host=w.host,
        store=w.store,
        config_reader=lambda path: R.RiskSettings(ECON.checkpoint, ECON_BANKROLL, 0.05, 0.08),
        books=w.books,
        now=NOW,
        new_batch_id=lambda: "b",
        out=lines.append,
    )
    text = "\n".join(lines)
    assert rc == 1, text
    assert (
        "--bankroll 100000 differs from configs/paper_economics.toml's bankroll_cents 1000000"
        in text
    )


def test_the_script_finds_its_checkout_when_read_from_stdin(tmp_path, monkeypatch) -> None:
    """``python - < script`` (a worktree's bytes on gmk) sets __file__ to '<stdin>'. The
    checkout is then the working directory, never that directory's PARENT (which put the
    checkpoint under /home/sibyl/data and refused the plan)."""
    monkeypatch.chdir(tmp_path)
    assert R._repo_root("<stdin>") == tmp_path.resolve()
    assert R._repo_root(str(SCRIPT)) == SCRIPT.resolve().parents[1]


def test_no_book_means_the_2358_weather_books_only() -> None:
    """The documented weather runbook passes --bankroll 100000 and no --book; it must never
    reach the economics book, whose identity is built on 1,000,000 (#2541 panel)."""
    assert [b.name for b in R.select_books(R.BOOKS, None)] == [
        "paper-weather",
        "paper-weather-ensemble",
    ]
    assert [b.name for b in R.select_books(R.BOOKS, ["paper-economics"])] == ["paper-economics"]


def test_an_economics_world_without_book_is_never_touched(tmp_path) -> None:
    e = econ_world(tmp_path)
    e.book_args = ()
    assert e.run()[0] == 0
    assert e.store.verdict_domains == []


def test_a_no_deposit_restatement_that_lowers_equity_refuses(tmp_path) -> None:
    # T2.0 was settled NO (+2,574c on NO 39 @ 34); a venue YES would take that back:
    # the restatement lowers equity, and the kept kill switch would sit above it.
    e = econ_world(tmp_path, final={G15: True, G20: True, G25: False})
    rc, text = e.run()
    assert rc != 0
    assert "LOWERS equity" in text


@pytest.mark.parametrize("section", ["kill_switch", "drawdown"])
def test_a_checkpoint_without_the_kept_section_refuses(tmp_path, section) -> None:
    e = econ_world(tmp_path)
    assert ECON is not None
    path = e.ckpt(ECON)
    raw = json.loads(path.read_text())
    raw.pop(section, None)
    path.write_text(json.dumps(raw))
    rc, text = e.run()
    assert rc != 0
    assert f"no {section} section" in text


def test_verify_asks_each_weather_book_under_the_venue_domain(tmp_path) -> None:
    # The ensemble book's ledger domain (weather_ensemble) differs from its venue domain
    # (weather): --verify must ask the venue's (a ledger/venue swap in verify_book ships
    # green otherwise, #2541 panel).
    w = world(tmp_path)
    w.run("--verify")
    assert w.store.verdict_domains and set(w.store.verdict_domains) == {"weather"}
