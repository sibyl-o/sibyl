#!/usr/bin/env python3
"""R3/weather: account reconciliation of the paper weather books (ADR-026 §"R3 for a domain
traded only on paper"; ADR-031 form 1).

For a domain traded only on paper, R3 = leg (b) + positions-on-finalized + the all-history
cash identity. Leg (a), reconciliation against the venue's own statement, is NOT APPLICABLE:
no paper order reached Kalshi, so the venue holds no statement for these books. That is a
named limit, printed by name, and never folded into a PASS.

Per book, from its LIVE ledger only (a re-baseline starts a new epoch; history before it is
evidence, never an input):

* **Leg (b), per settle, over the 30 days before the look** (R2's window and floor). Each
  settle is replayed and priced on the venue's determination by the #2358 engine
  (``sibyl.learning.account_reconciliation.reconcile_book``):
  - reconciled: ``AGREE``, or ``DISAGREE`` whose keyed restatement the ledger holds;
  - FAIL: an unrestated ``DISAGREE``, ``UNRECONCILED``, ``NO_VERDICT``, ``CONTRADICTED`` or
    ``UNREADABLE`` (a settle the venue's own record cannot grade is a coverage failure);
  - ``NOT_FINAL`` counts neither way while the venue may still finalize it: up to
    ``VENUE_SETTLEMENT_BOUND`` (10 days) after the END (UTC) of the market's target day, the
    day its ticker names. Past it, it is a named FAIL;
  - ``NON_DISCRIMINATING`` (no open lot) is reported in the population and never counts.
* **The floor:** at least 60 reconciled settles on at least 7 distinct UTC settle dates in
  the window (R2's convention, ``docs/adr/026-r2-weather.sql``). Below it: INSUFFICIENT.
* **Freshness:** a book whose newest settle is older than 72 h at the look is INSUFFICIENT
  ("settler stale"). Weather settles daily across five stations; three days of silence is
  a dead settler or a stranded book.
* **Positions on finalized markets (not windowed):** a position the checkpoint or the ledger
  still holds on a market the venue has finalized is a FAIL. "Finalized" is the
  determination store's word, whichever Kalshi endpoint it was captured from (the live
  /markets 404s an old market; the store's writer then takes it from /historical/markets,
  ``sibyl.reality.kalshi_determination.fetch_determination``). A held
  position with no final determination once the venue's time is up (the bound above, or no
  day in the ticker) is an ADR-031 coverage FAIL, named, never a silent pass.
* **The cash identity, over all history:** the checkpoint's initial equity equals the config
  bankroll plus every ``_BANKROLL_`` row of the ledger, and folding the ledger reproduces
  the checkpoint's cash and realized P&L. It proves the deposit accounting and that ledger
  and checkpoint agree; it proves no settle correct (leg (b) does).

Overall = the WORST of the two books, with both shown.

What R3 cannot see:
* a wrong settle before its window or before the epoch. The cash identity carries an old
  overstatement on both of its sides, so it cannot see one either; an in-window FAIL
  clears itself 30 days after the settle with no remediation (tau's verify, 2026-09-30);
* which positions are open. The fold identity compares cash and realized P&L, not the
  open positions: a ledger holding YES 1@40 where the checkpoint holds YES 2@20 agrees on
  both and grades PASS (OpenAI, round 3; a position-level compare is a follow-up, to be
  measured on gmk before it gates).

    usage (on gmk, ``set -a; . /etc/sibyl/env; set +a`` first, read-only):
        PGOPTIONS='-c default_transaction_read_only=on' .venv/bin/python scripts/check_r3.py \\
            --json /tmp/r3_weather.json

    exit codes:
        0  PASS          both books pass
        2  FAIL          a book fails, or a book could not be resolved or read
        3  INSUFFICIENT  no FAIL, and a book is below the floor, stale, or too busy to read
        1  (reserved)    the script itself failed; never a verdict
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "src"))

from sibyl.civil import Basis, civil_day  # noqa: E402
from sibyl.learning.account_reconciliation import (  # noqa: E402
    ReconciliationError,
    SettleClass,
    reconcile_book,
    restatement_key,
    traded_contracts,
)
from sibyl.learning.paper_ledger import (  # noqa: E402
    BANKROLL_CONTRACT_ID,
    LedgerEvent,
    fold_to_tracker,
)
from sibyl.monitoring.pnl_tracker import PnLTracker  # noqa: E402
from sibyl.reality.determination_store import (  # noqa: E402
    VENUE_SETTLEMENT_BOUND,
    VenueVerdicts,
)

#: R2's window (ADR-026 §R2, Amendment 2026-09-23).
WINDOW = timedelta(days=30)
#: R2's floor: 60 events on 7 dates bounds the failure rate below 5% at 95% (rule of three).
FLOOR_SETTLES = 60
FLOOR_DATES = 7
#: tau's ruling 3 (2026-09-27). R1's stale-SETTLE rule is its own number; this one is R3's.
STALE_SETTLE = timedelta(hours=72)

LEG_A = (
    "NOT APPLICABLE (paper): no paper order reached Kalshi, so the venue holds no statement "
    "for these books. A named limit, never a PASS: nothing checks fill realism, the venue's "
    "fee, or the venue's cash ledger. A live weather book re-arms it."
)

_FAILING_CLASSES = frozenset(
    {
        SettleClass.UNRECONCILED,
        SettleClass.NO_VERDICT,
        SettleClass.CONTRADICTED,
        SettleClass.UNREADABLE,
    }
)


class State(StrEnum):
    PASS = "PASS"
    INSUFFICIENT = "INSUFFICIENT"
    FAIL = "FAIL"


_RANK = {State.PASS: 0, State.INSUFFICIENT: 1, State.FAIL: 2}
EXIT_CODE = {State.PASS: 0, State.FAIL: 2, State.INSUFFICIENT: 3}


@dataclass(frozen=True)
class Book:
    name: str
    ledger_domain: str
    config: str


#: Both weather books, named explicitly: a book the check cannot resolve is a FAIL, never an
#: absence.
BOOKS = (
    Book("paper-weather", "weather", "/etc/sibyl/paper_weather.toml"),
    Book("paper-weather-ensemble", "weather_ensemble", "/etc/sibyl/paper_weather_ensemble.toml"),
)


@dataclass
class BookResult:
    book: str
    state: State
    reasons: list[str] = field(default_factory=list)
    #: the in-window population by class, plus the reconciled count
    counts: dict[str, int] = field(default_factory=dict)
    settle_dates: int = 0
    newest_settle: str | None = None
    #: every failing settle, named
    failing: list[dict[str, Any]] = field(default_factory=list)
    stranded: list[str] = field(default_factory=list)
    #: held positions past the venue's settlement bound with no final determination
    unresolved: list[str] = field(default_factory=list)
    identity: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book,
            "state": self.state.value,
            "reasons": self.reasons,
            "counts": self.counts,
            "settle_dates": self.settle_dates,
            "newest_settle": self.newest_settle,
            "failing": self.failing,
            "stranded": self.stranded,
            "unresolved": self.unresolved,
            "identity": self.identity,
        }


def _target_day_end(ticker: str) -> datetime | None:
    """The END (UTC) of the day a weather ticker names; None when it names none."""
    from sibyl.domains.weather.parser import WeatherContractParser

    meta = WeatherContractParser().parse(ticker)
    target = meta.extra.get("target_date") if meta is not None else None
    if not target:
        return None
    day = datetime.fromisoformat(target).replace(tzinfo=UTC)
    return day + timedelta(days=1)


def _past_the_settlement_bound(ticker: str, look: datetime) -> bool | None:
    """Has the venue's time to finalize this market run out at ``look``? None: the ticker
    names no target day, so no bound can be placed."""
    end = _target_day_end(ticker)
    return None if end is None else look > end + VENUE_SETTLEMENT_BOUND


def _final(cid: str, verdicts: VenueVerdicts) -> bool:
    """The venue has FINALLY decided this market (not on determined captures only, its
    counted captures agree, and its answer is readable)."""
    return (
        cid in verdicts.decided
        and cid not in verdicts.unfinalized
        and cid not in verdicts.contradictory
        and cid not in verdicts.unreadable
    )


def _why_not_final(cid: str, verdicts: VenueVerdicts) -> str:
    """Why the store holds no final determination for ``cid``, in the report's words."""
    if cid in verdicts.contradictory:
        return "its captures contradict each other"
    if cid in verdicts.unreadable:
        return "the venue's answer is unreadable"
    if cid in verdicts.decided:
        return "decided on determined captures only, never finalized"
    return "no determination in the store"


def grade_book(
    book: str,
    *,
    ledger_domain: str,
    events: Sequence[LedgerEvent],
    verdicts: VenueVerdicts,
    checkpoint: PnLTracker,
    bankroll_cents: int,
    look: datetime,
) -> BookResult:
    """R3 for one book, from its live ledger, the venue's verdicts and its checkpoint. Pure."""
    asked = sorted(set(traded_contracts(events)) | checkpoint.open_position_ids)
    initial = checkpoint._initial_equity_cents  # noqa: SLF001
    try:
        rec = reconcile_book(
            ledger_domain, events, verdicts, asked=asked, initial_equity_cents=initial
        )
    except ReconciliationError as exc:
        return BookResult(book, State.FAIL, reasons=[f"the reconciliation refused: {exc}"])

    fails: list[str] = []
    insufficient: list[str] = []
    start = look - WINDOW
    window = [r for r in rec.records if start <= r.occurred_at < look]
    counts = Counter(r.klass.value for r in window)

    def named(r: Any, why: str) -> dict[str, Any]:
        return {
            "ticker": r.contract_id,
            "settle_key": r.settle_key,
            "class": r.klass.value,
            "why": why,
            "settled_at": r.occurred_at.isoformat(),
            "booked_cents": r.booked_cents,
            "recorded_cents": r.recorded_cents,
            "venue_cents": r.venue_cents,
        }

    failing: list[dict[str, Any]] = []
    reconciled = []
    for r in window:
        if r.klass is SettleClass.AGREE:
            reconciled.append(r)
        elif r.klass is SettleClass.DISAGREE:
            if restatement_key(r.settle_key) in rec.applied:
                reconciled.append(r)
            else:
                failing.append(named(r, "booked on the other verdict, not restated"))
        elif r.klass in _FAILING_CLASSES:
            failing.append(named(r, "the venue's record cannot grade it"))
        elif r.klass is SettleClass.NOT_FINAL:
            past = _past_the_settlement_bound(r.contract_id, look)
            if past is None:
                failing.append(named(r, "not final, and its ticker names no day to bound it"))
            elif past:
                failing.append(named(r, "still not final past the venue's settlement bound"))
        elif r.klass is SettleClass.NON_DISCRIMINATING:
            pass  # no open lot: reported in the population, never counted
        else:  # a class the engine grew after this check was written: never silently green
            failing.append(named(r, "a settle class this check does not know"))
    counts["reconciled"] = len(reconciled)
    counts["restated"] = sum(1 for r in reconciled if r.klass is SettleClass.DISAGREE)
    if failing:
        fails.append(f"{len(failing)} settle(s) in the window fail (listed)")

    # R2's convention: distinct UTC calendar dates of the settles (ADR-029: the basis named)
    dates = {civil_day(r.occurred_at, Basis.INTERNAL_UTC) for r in reconciled}
    if len(reconciled) < FLOOR_SETTLES or len(dates) < FLOOR_DATES:
        insufficient.append(
            f"below the floor: {len(reconciled)} reconciled settle(s) on {len(dates)} date(s); "
            f"needs {FLOOR_SETTLES} on {FLOOR_DATES}"
        )
    newest = max((r.occurred_at for r in rec.records), default=None)
    if newest is None:
        insufficient.append("no settle in the live log")
    elif look - newest > STALE_SETTLE:
        insufficient.append(f"settler stale (newest settle {newest.isoformat()})")

    # The positions leg is NOT windowed. "Finalized" is the determination store's word,
    # whichever Kalshi endpoint it was captured from: the live /markets 404s a settled
    # market after about 2-3 months, and the store's writer then takes it from
    # /historical/markets (fetch_determination; tau's ruling, 2026-09-30). A held position
    # whose market the store has not finalized once the venue's time is up
    # (VENUE_SETTLEMENT_BOUND past the target day, or no day in the ticker) is an ADR-031
    # coverage failure, named: never a silent pass, never INSUFFICIENT.
    held = checkpoint.open_position_ids | rec.tracker.open_position_ids
    stranded = sorted({cid for cid in held if _final(cid, verdicts)} | set(rec.stranded))
    if stranded:
        fails.append(
            f"{len(stranded)} position(s) held on a finalized market: {', '.join(stranded)}"
        )
    unresolved = [
        f"{cid} ({_why_not_final(cid, verdicts)})"
        for cid in sorted(held - set(stranded))
        if _past_the_settlement_bound(cid, look) is not False
    ]
    if unresolved:
        fails.append(
            f"{len(unresolved)} position(s) held past the venue's settlement bound on a market "
            f"with no final determination (an ADR-031 coverage failure): {', '.join(unresolved)}"
        )

    reseeded = sum(
        e.price_cents
        for e in events
        if e.event_type == "adjustment" and e.contract_id == BANKROLL_CONTRACT_ID
    )
    fold = fold_to_tracker(list(events), initial)
    identity = {
        "initial_equity_cents": initial,
        "bankroll_cents": bankroll_cents,
        "bankroll_reseeded_cents": reseeded,
        "fold_cash_cents": fold._cash_cents,  # noqa: SLF001
        "checkpoint_cash_cents": checkpoint._cash_cents,  # noqa: SLF001
        "fold_realized_cents": fold.realized_pnl_cents,
        "checkpoint_realized_cents": checkpoint.realized_pnl_cents,
    }
    if initial != bankroll_cents + reseeded:
        fails.append(
            f"the checkpoint's initial equity {initial} is not the bankroll {bankroll_cents} "
            f"plus the ledger's bankroll re-seeds {reseeded}"
        )
    if (fold._cash_cents, fold.realized_pnl_cents) != (  # noqa: SLF001
        checkpoint._cash_cents,  # noqa: SLF001
        checkpoint.realized_pnl_cents,
    ):
        fails.append(
            "the ledger does not fold to the checkpoint: cash "
            f"{fold._cash_cents} vs {checkpoint._cash_cents}, realized "  # noqa: SLF001
            f"{fold.realized_pnl_cents} vs {checkpoint.realized_pnl_cents}"
        )

    state = State.FAIL if fails else State.INSUFFICIENT if insufficient else State.PASS
    return BookResult(
        book,
        state,
        reasons=fails + insufficient,
        counts=dict(counts),
        settle_dates=len(dates),
        newest_settle=newest.isoformat() if newest else None,
        failing=failing,
        stranded=stranded,
        unresolved=unresolved,
        identity=identity,
    )


def overall(results: Sequence[BookResult]) -> State:
    """The WORST book. An INSUFFICIENT book is never hidden behind another's PASS."""
    return max((r.state for r in results), key=_RANK.__getitem__, default=State.FAIL)


# ── the I/O layer ─────────────────────────────────────────────────────────────────────────


class Reader(Protocol):
    def events(self, ledger_domain: str) -> list[LedgerEvent]: ...
    def verdicts(self, tickers: Sequence[str]) -> VenueVerdicts: ...


@dataclass(frozen=True)
class BookConfig:
    checkpoint_path: str
    bankroll_cents: int


def read_config(path: str) -> BookConfig:
    """The book's config exactly as ``sibyl run --config`` loads it."""
    from sibyl.config.loader import load_config

    cfg = load_config(path)
    return BookConfig(cfg.trader.checkpoint_path, int(cfg.risk.bankroll_cents))


class PgReader:
    """The live reads, through ``sibyl.db`` (run under read-only PGOPTIONS)."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def events(self, ledger_domain: str) -> list[LedgerEvent]:
        from sibyl.learning.paper_ledger import load_events_strict

        return load_events_strict(ledger_domain, account="paper", db=self._db)

    def verdicts(self, tickers: Sequence[str]) -> VenueVerdicts:
        from sibyl.reality.determination_store import venue_verdicts

        return venue_verdicts(list(tickers), domain="weather", db=self._db)


class UnstableBook(RuntimeError):
    """The ledger changed during every read of the checkpoint."""


def _fingerprint(events: Sequence[LedgerEvent]) -> tuple[int, str]:
    return len(events), (events[-1].idempotency_key if events else "")


def snapshot(
    book: Book,
    *,
    reader: Reader,
    repo_root: Path,
    config_reader: Callable[[str], BookConfig],
    tries: int = 3,
    pause: Callable[[], None] = lambda: time.sleep(5),
) -> tuple[list[LedgerEvent], PnLTracker, int]:
    """A consistent (ledger, checkpoint) pair of a book that may be running: the ledger is
    read before and after the checkpoint, and only an unchanged pair is graded."""
    cfg = config_reader(book.config)
    path = Path(cfg.checkpoint_path)
    path = path if path.is_absolute() else repo_root / path
    for attempt in range(tries):
        before = reader.events(book.ledger_domain)
        checkpoint = PnLTracker.from_checkpoint(path)
        after = reader.events(book.ledger_domain)
        if _fingerprint(before) == _fingerprint(after):
            return after, checkpoint, cfg.bankroll_cents
        if attempt + 1 < tries:
            pause()
    raise UnstableBook(f"the ledger changed during each of {tries} reads of the checkpoint")


def check(
    books: Sequence[Book],
    *,
    reader: Reader,
    repo_root: Path,
    config_reader: Callable[[str], BookConfig],
    look: datetime,
    pause: Callable[[], None] = lambda: time.sleep(5),
) -> list[BookResult]:
    results = []
    for b in books:
        try:
            events, checkpoint, bankroll = snapshot(
                b, reader=reader, repo_root=repo_root, config_reader=config_reader, pause=pause
            )
            asked = sorted(set(traded_contracts(events)) | checkpoint.open_position_ids)
            verdicts = reader.verdicts(asked)
        except UnstableBook as exc:
            results.append(BookResult(b.name, State.INSUFFICIENT, reasons=[str(exc)]))
            continue
        except Exception as exc:  # noqa: BLE001 — an unreadable book is a named FAIL
            results.append(
                BookResult(
                    b.name,
                    State.FAIL,
                    reasons=[
                        f"the book could not be resolved or read: {type(exc).__name__}: {exc}"
                    ],
                )
            )
            continue
        try:
            results.append(
                grade_book(
                    b.name,
                    ledger_domain=b.ledger_domain,
                    events=events,
                    verdicts=verdicts,
                    checkpoint=checkpoint,
                    bankroll_cents=bankroll,
                    look=look,
                )
            )
        except Exception as exc:  # noqa: BLE001 — one book's bad data never costs the other's verdict
            results.append(
                BookResult(
                    b.name,
                    State.FAIL,
                    reasons=[f"the book could not be graded: {type(exc).__name__}: {exc}"],
                )
            )
    return results


def report(results: Sequence[BookResult], *, look: datetime) -> dict[str, Any]:
    return {
        "check": "R3/weather",
        "look": look.isoformat(),
        "window_start": (look - WINDOW).isoformat(),
        "floor": {"settles": FLOOR_SETTLES, "dates": FLOOR_DATES},
        "state": overall(results).value,
        "books": [r.to_dict() for r in results],
        "leg_a": LEG_A,
    }


def run(
    argv: Sequence[str] | None,
    *,
    reader_factory: Callable[[], Reader],
    repo_root: Path,
    config_reader: Callable[[str], BookConfig],
    now: Callable[[], datetime],
    out: Callable[[str], None] = print,
    pause: Callable[[], None] = lambda: time.sleep(5),
) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--json", dest="json_path", type=Path, help="write the report here")
    args = ap.parse_args(argv)
    look = now()
    results = check(
        BOOKS,
        reader=reader_factory(),
        repo_root=repo_root,
        config_reader=config_reader,
        look=look,
        pause=pause,
    )
    doc = report(results, look=look)
    for r in results:
        out(
            f"R3/weather {r.book}: {r.state.value}"
            + (" — " + "; ".join(r.reasons) if r.reasons else "")
        )
        for f in r.failing:
            out(
                f"  FAIL {f['ticker']} {f['settle_key']} {f['class']}: {f['why']} "
                f"(booked {f['booked_cents']}, venue {f['venue_cents']})"
            )
    out(f"R3/weather leg (a): {LEG_A}")
    out(f"R3/weather: {doc['state']} (the worse of the two books)")
    if args.json_path:
        args.json_path.write_text(json.dumps(doc, indent=2, default=str))
    return EXIT_CODE[overall(results)]


def main() -> int:  # pragma: no cover - the production wiring
    from sibyl.db import get_db

    return run(
        sys.argv[1:],
        reader_factory=lambda: PgReader(get_db()),
        repo_root=_REPO,
        config_reader=read_config,
        now=lambda: datetime.now(UTC),
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
