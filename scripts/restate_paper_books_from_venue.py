#!/usr/bin/env python3
"""Restate a paper book on the venue's verdict, under the operator action declared for it (#2358).

Before #2313 both weather paper books settled on the NWS reading instead of the venue's
determination, so their booked P&L (and the kill switch's peak) describe a different event
than the one the venue settled. This is the operator action dro ruled on 2026-09-26:

  * (A) restate each settle the venue's FINAL verdict disagrees with, then re-seed the
    bankroll so each book ends at exactly ``--bankroll`` (a signed deposit: the ensemble's
    is a withdrawal, ruling 2);
  * A2: the re-seed raises (or lowers) the checkpoint's initial equity and cash, never
    realized; its ledger record is an ``adjustment`` on ``_BANKROLL_`` with no realized P&L;
  * P1 (paper-weather only): its ledger does not fold to its checkpoint (#2376), so after
    the restatement the ledger is re-baselined to the checkpoint in ONE quarantine batch.

The paper-economics book settled on FRED, not on the venue. Its action is the operator
decision of 2026-10-12 ("Proper: capture econ verdicts"; the captures since #2538), and it
is the same protocol with NO deposit: there is no bankroll ruling for that book, so it ends
exactly where the restatement leaves it. Its re-seed row is booked at 0c, only as the
completion marker the boot reads (``paper_ledger.checkpoint_in_flight``), never topped up;
its kill switch and drawdown sections are written back as they are (no new epoch), so the
book's first equity update adopts the restated equity as it adopts any settle. Each book
declares the action it is restated under (:class:`Action`); ``--bankroll`` is checked
against each selected book's config, so economics (1,000,000) runs alone, ``--book
paper-economics``.

The apply order: ledger restatement -> checkpoint restatement -> [ledger re-baseline] ->
bankroll re-seed (audit row, then the checkpoint) with the kill switch and drawdown monitor
rebased in the SAME checkpoint write -> start the unit.

A DRY RUN is the default. It writes nothing anywhere and prints, per book: the settle
classes, the restatement, the fold-vs-checkpoint gap before and after, the equity path,
whether the restated book would trip (and whether the next-day reset would refuse), what
stops recording while a book is tripped, stranded positions, and every refusal. With
``--plan-out`` it also writes the plan file ``--apply`` requires.

``--apply --plan FILE`` re-plans from fresh reads and refuses unless the plan is identical
to the one approved (checkpoint sha256 included), the unit is stopped, and nothing refuses.
The ledger write locks the settles it restates (``FOR UPDATE``, ``lock_timeout``) and
re-checks their fingerprints; each checkpoint write is a compare-and-swap on the file's
sha256. A refused or aborted apply is re-planned, never forced; every step is keyed, so a
re-plan after a partial apply resumes where it stopped.

The bankroll re-seed is keyed by the ACTION (``<book>:bankroll_reseed:restate-2358``; for
economics ``economics:bankroll_reseed:restate-econ-venue``), and it resumes. A deposit row
the ledger holds but the checkpoint never booked is booked at the row's own amount; drift
since then is closed by a counted top-up row (``...:topup-<n>``), and only while the action
is incomplete (an action with no deposit has no target, so it never writes a top-up). A
COMPLETE action (the deposit booked, the identity holding) is a no-op: the apply writes
nothing, checks what was written, and starts the unit.
A settle that disagrees only after completion is reported as outstanding, never restated
here: the book has traded since, and a top-up then would erase real P&L.

``--verify`` is READ-ONLY, the positive post-start check: fold == checkpoint, the identity,
the deposit booked, every live-log restatement applied, and the unit active.

Usage (on gmk; ``set -a; . /etc/sibyl/env; set +a`` first, for the DB):
  systemctl --user disable --now sibyl-paper-weather sibyl-paper-weather-ensemble
  systemctl --user stop sibyl-halt-scrubber.timer
  scripts/restate_paper_books_from_venue.py --bankroll 100000 --plan-out /tmp/restate_plan.json
  scripts/restate_paper_books_from_venue.py --bankroll 100000 --apply --plan /tmp/restate_plan.json
  systemctl --user enable --now sibyl-paper-weather sibyl-paper-weather-ensemble
  systemctl --user start sibyl-halt-scrubber.timer
  scripts/restate_paper_books_from_venue.py --bankroll 100000 --verify

The economics book, alone (its config's bankroll is 1,000,000; the action deposits nothing):
  systemctl --user disable --now sibyl-paper-economics
  systemctl --user stop sibyl-halt-scrubber.timer
  scripts/restate_paper_books_from_venue.py --book paper-economics --bankroll 1000000 \\
      --plan-out /tmp/restate_econ_plan.json
  scripts/restate_paper_books_from_venue.py --book paper-economics --bankroll 1000000 \\
      --apply --plan /tmp/restate_econ_plan.json
  systemctl --user enable --now sibyl-paper-economics
  systemctl --user start sibyl-halt-scrubber.timer
  scripts/restate_paper_books_from_venue.py --book paper-economics --bankroll 1000000 --verify

``disable --now``, not ``stop``: a stopped but enabled unit starts again on a reboot. To
resume one book alone, add ``--book <name>`` to both the dry run and the apply. A plan that
says IN FLIGHT means: never start that unit until ``--apply`` finishes the action. Its boot
refuses, except while the ledger is unreadable before the action's first checkpoint write.
If a checkpoint is lost or reset after the action: restore the NEWEST checkpoint taken after the
action completed, never a pre-action backup once the book has traded (e.g.
``data/paper_state_weather_v2.json.bak-wx-cleanup-20260701``); if none exists, stop and run
``--verify`` before anything else. Never delete the ledger's ``_BANKROLL_`` rows. (This script
writes no backup of its own.)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol


def _repo_root(script: str) -> Path:
    """The checkout this script restates. Read from stdin (``python - < script``: a dry run
    from a worktree's bytes on gmk) there is no script file, and ``__file__`` is ``<stdin>``;
    the working directory is the checkout then, as it is the units' WorkingDirectory."""
    here = Path(script).resolve()
    return here.parent.parent if here.is_file() else Path.cwd()


_REPO = _repo_root(__file__)
sys.path.insert(0, str(_REPO / "src"))

from sibyl.civil import Basis, civil_day  # noqa: E402
from sibyl.learning.account_reconciliation import (  # noqa: E402
    BANKROLL_CONTRACT_ID,
    Reconciliation,
    SettleClass,
    bankroll_reseed_event,
    bankroll_reseed_key,
    reconcile_book,
    traded_contracts,
)
from sibyl.learning.paper_ledger import (  # noqa: E402
    _EVENTS_SQL,
    RESTATEMENT_KEY_SUFFIX,
    InFlightAction,
    LedgerEvent,
    _decode_events,
    fold_to_tracker,
    reseed_events,
    seed_events_from_tracker,
)
from sibyl.monitoring.pnl_tracker import PnLTracker  # noqa: E402
from sibyl.reality.determination_store import VenueVerdicts, venue_verdicts  # noqa: E402
from sibyl.risk.drawdown_monitor import DrawdownMonitor  # noqa: E402
from sibyl.risk.kill_switch import _DOMAIN_BASIS, KillSwitch  # noqa: E402

logger = logging.getLogger("restate_paper_books")

ACCOUNT = "paper"
#: Unit states in which the book's process is not running.
STOPPED_STATES = frozenset({"inactive", "failed"})
#: Unit states in which the book's process is running, or about to (round 6).
RUNNING_STATES = frozenset({"active", "activating", "reloading"})
#: 2 since round 4: the plan identity carries ``in_flight``.
PLAN_VERSION = 2
#: The operator action the bankroll re-seed belongs to. Its key names this, never a
#: date, so re-planning the same action can never mint a second deposit (round 1, E2).
RESEED_ACTION = "restate-2358"


@dataclass(frozen=True)
class Action:
    """The operator action a book is restated under. Its ``key`` names the action in the
    re-seed row's key (``<ledger domain>:bankroll_reseed:<key>``), never a date."""

    key: str
    #: True: re-seed the bankroll so the book ends at exactly ``--bankroll`` (the
    #: 2026-09-26 ruling, A2). False: no deposit was decided, so the book ends where the
    #: restatement leaves it; the re-seed row is booked at 0c as the completion marker
    #: only, never topped up, and the kill switch and drawdown sections are not rebased.
    deposit_to_bankroll: bool


#: The weather books' action: dro's ruling of 2026-09-26 (#2358).
RESTATE_2358 = Action(RESEED_ACTION, deposit_to_bankroll=True)
#: The economics book's action: the operator decision of 2026-10-12 ("Proper: capture econ
#: verdicts"). Its own key: it is not the weather ruling, and it deposits nothing.
RESTATE_ECON = Action("restate-econ-venue", deposit_to_bankroll=False)


@dataclass(frozen=True)
class Book:
    """One paper book, DECLARED, never inferred from a file name (#2374, #2376)."""

    name: str
    ledger_domain: str
    #: ``venue_determination.domain`` of this book's markets (the captures' own domain).
    venue_domain: str
    unit: str
    config: str
    checkpoint: str
    action: Action
    #: P1: re-baseline the ledger to the checkpoint when it does not fold to it.
    rebaseline_ledger: bool = False
    #: Recorded in the quarantine batch's reason (P1 condition 1).
    rebaseline_note: str = ""


BOOKS: tuple[Book, ...] = (
    Book(
        name="paper-weather",
        ledger_domain="weather",
        venue_domain="weather",
        unit="sibyl-paper-weather.service",
        config="/etc/sibyl/paper_weather.toml",
        checkpoint="data/paper_state_weather_v2.json",
        action=RESTATE_2358,
        rebaseline_ledger=True,
        rebaseline_note=(
            "#2358 ruling P1; the gap is recorded in #2376; the equal cash/realized shift "
            "has an [UNVERIFIED cause], see "
            "data/paper_state_weather_v2.json.bak-wx-cleanup-20260701"
        ),
    ),
    Book(
        name="paper-weather-ensemble",
        ledger_domain="weather_ensemble",
        venue_domain="weather",
        unit="sibyl-paper-weather-ensemble.service",
        config="/etc/sibyl/paper_weather_ensemble.toml",
        checkpoint="data/paper_weather_ensemble_state.json",
        action=RESTATE_2358,
    ),
    Book(
        name="paper-economics",
        ledger_domain="economics",
        venue_domain="economics",
        unit="sibyl-paper-economics.service",
        # RELATIVE, exactly as the unit's ExecStart passes it; the unit's WorkingDirectory
        # is the checkout (deploy/systemd-user/sibyl-paper-economics.service).
        config="configs/paper_economics.toml",
        checkpoint="data/paper_economics_state.json",
        action=RESTATE_ECON,
    ),
)

# What a trip stops, proven from code at c12fd5f77 (restate-weather/DESIGN.md, Q1).
TRIP_STOPS = (
    "while tripped the per-contract loop breaks at its first statement "
    "(live_trader.py:2187-2188): no market data, model pricing, decision rows "
    "(_record_alpha_prediction) or new orders; the weather_baseline pass records nothing "
    "(empty ladder index, :6594-6606). Settlement, the forecast sweep and venue capture "
    "continue, and open positions are still marked from the paper book (:2282-2287), but "
    "the kill switch's own equity stays frozen (kill_switch.py:442-443). No automatic reset "
    "reaches this book (#2374)."
)


#: What to do about a checkpoint lost or reset after the action (round 6). A PRE-action backup
#: restored after the book traded passes every check (the dry run, the apply, --verify) while
#: the restatement is booked as a bankroll withdrawal and a real post-action settle is
#: quarantined; so the remedy names which checkpoint, and the one backup not to use. This
#: script writes no backup of its own.
LOST_CHECKPOINT_REMEDY = (
    "If the checkpoint was lost or reset after this action completed, restore the NEWEST "
    "checkpoint taken after the action completed; never a pre-action backup once the book has "
    "traded (e.g. data/paper_state_weather_v2.json.bak-wx-cleanup-20260701). If no such "
    "checkpoint exists, stop and run --verify before anything else. Never delete the ledger's "
    "_BANKROLL_ rows."
)


class Refused(RuntimeError):
    """The action cannot proceed; re-plan (never force)."""


# ── seams: every side effect goes through one of these ────────────────────────────


class Host(Protocol):
    def exec_start(self, unit: str) -> str: ...
    def is_active(self, unit: str) -> str: ...
    def start(self, unit: str) -> None: ...


class Store(Protocol):
    def load_events(self, domain: str) -> list[LedgerEvent]: ...
    def venue_verdicts(self, tickers: Sequence[str], *, domain: str) -> VenueVerdicts: ...
    def append_restatements(
        self,
        domain: str,
        rows: Sequence[LedgerEvent],
        fingerprints: dict[str, tuple[str, int, int | None]],
    ) -> int: ...
    def rebaseline(
        self, domain: str, events: list[LedgerEvent], *, reason: str, batch_id: str
    ) -> int: ...
    def append_event(self, ev: LedgerEvent) -> int: ...


@dataclass(frozen=True)
class RiskSettings:
    checkpoint_path: str
    bankroll_cents: int
    max_daily_loss_pct: float
    max_drawdown_pct: float


ConfigReader = Callable[[str], RiskSettings]


def read_config(path: str) -> RiskSettings:
    """The book's config exactly as ``sibyl run --config`` loads it. A relative path is
    the unit's, so it resolves against the checkout (the units' WorkingDirectory), never
    against wherever this script happens to run."""
    from sibyl.config.loader import load_config

    cfg = load_config(path if Path(path).is_absolute() else _REPO / path)
    return RiskSettings(
        checkpoint_path=cfg.trader.checkpoint_path,
        bankroll_cents=int(cfg.risk.bankroll_cents),
        max_daily_loss_pct=float(cfg.risk.max_daily_loss_pct),
        max_drawdown_pct=float(cfg.risk.max_drawdown_pct),
    )


class SystemdHost:
    """User-scope systemd (every book's unit is a user unit, deploy/systemd-user/)."""

    def _run(self, *args: str) -> str:
        return subprocess.run(
            ["systemctl", "--user", *args], check=False, capture_output=True, text=True
        ).stdout.strip()

    def exec_start(self, unit: str) -> str:
        return self._run("show", "-p", "ExecStart", unit)

    def is_active(self, unit: str) -> str:
        return self._run("is-active", unit)

    def start(self, unit: str) -> None:
        subprocess.run(["systemctl", "--user", "start", unit], check=True)


_INSERT_SQL = """
INSERT INTO paper_ledger_events (
    domain, account, event_type, contract_id, side, quantity, price_cents, fee_cents,
    multiplier, realized_pnl_cents, occurred_at, trace_id, idempotency_key
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (domain, account, idempotency_key) DO NOTHING
"""


def _row(ev: LedgerEvent) -> tuple[Any, ...]:
    return (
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
    )


class PgStore:
    """The ledger and the venue captures in PG. Reads RAISE (unlike ``load_events``,
    which returns ``[]`` on error: an empty log would read as an empty plan)."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def load_events(self, domain: str) -> list[LedgerEvent]:
        # One query and one row parser for every reader of the ledger: the decoder is
        # positional, so it reads paper_ledger's own _EVENTS_SQL, never a copy.
        return _decode_events(self._db.fetch_all(_EVENTS_SQL, (domain, ACCOUNT)))

    def venue_verdicts(self, tickers: Sequence[str], *, domain: str) -> VenueVerdicts:
        return venue_verdicts(tickers, domain=domain, db=self._db)

    def append_restatements(
        self,
        domain: str,
        rows: Sequence[LedgerEvent],
        fingerprints: dict[str, tuple[str, int, int | None]],
    ) -> int:
        """Insert the restatement rows, under a lock on the settles they restate."""
        inserted = 0
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(
                "SELECT idempotency_key, contract_id, price_cents, realized_pnl_cents "
                "FROM paper_ledger_events WHERE domain = %s AND account = %s "
                "AND event_type = 'settlement' AND idempotency_key = ANY(%s) FOR UPDATE",
                (domain, ACCOUNT, list(fingerprints)),
            )
            locked = {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}
            if locked != fingerprints:
                raise Refused(
                    f"{domain}: the settles to restate no longer match the plan's fingerprints "
                    f"({len(locked)} locked vs {len(fingerprints)} planned); re-plan"
                )
            for ev in rows:
                cur.execute(_INSERT_SQL, _row(ev))
                inserted += cur.rowcount or 0
            # Every row is pending (the plan excluded the keys the ledger holds), so each
            # must insert. Raising here, inside the transaction, rolls the batch back.
            if inserted != len(rows):
                raise Refused(
                    f"{domain}: {inserted} of {len(rows)} restatement rows inserted; "
                    "rolled back, re-plan"
                )
        return inserted

    def rebaseline(
        self, domain: str, events: list[LedgerEvent], *, reason: str, batch_id: str
    ) -> int:
        return reseed_events(
            domain, events, account=ACCOUNT, reason=reason, db=self._db, batch_id=batch_id
        )

    def append_event(self, ev: LedgerEvent) -> int:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(_INSERT_SQL, _row(ev))
            return int(cur.rowcount or 0)


# ── the plan ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Gap:
    """fold(ledger) − checkpoint."""

    cash_cents: int
    realized_cents: int
    log_only_open: tuple[tuple[str, int], ...]  # (contract, open cost)
    checkpoint_only_open: tuple[tuple[str, int], ...]

    @property
    def zero(self) -> bool:
        return (
            self.cash_cents == 0
            and self.realized_cents == 0
            and not self.log_only_open
            and not self.checkpoint_only_open
        )


def _open_costs(t: PnLTracker) -> dict[str, int]:
    return {cid: sum(p * q for p, q in t.position_fill_lots(cid)) for cid in t.open_position_ids}


def gap(fold: PnLTracker, checkpoint: PnLTracker) -> Gap:
    f, c = _open_costs(fold), _open_costs(checkpoint)
    return Gap(
        cash_cents=fold._cash_cents - checkpoint._cash_cents,  # noqa: SLF001
        realized_cents=fold.realized_pnl_cents - checkpoint.realized_pnl_cents,
        log_only_open=tuple(sorted((k, f[k]) for k in f.keys() - c.keys())),
        checkpoint_only_open=tuple(sorted((k, c[k]) for k in c.keys() - f.keys())),
    )


@dataclass(frozen=True)
class TripView:
    peak_cents: int
    day_start_cents: int
    equity_cents: int
    drawdown_pct: float
    daily_pnl_pct: float
    trips_drawdown: bool
    trips_daily_loss: bool
    next_day_reset_refuses: bool


def trip_view(snapshot: dict, equity_cents: int, risk: RiskSettings) -> TripView:
    """The kill switch's two equity checks (kill_switch.py:449-492) at ``equity_cents``,
    computed, not triggered: a triggered switch logs CRITICAL and reads PG."""
    peak = max(int(snapshot.get("peak_equity_cents") or 0), equity_cents)
    day_start = int(snapshot.get("day_start_equity_cents") or 0)
    dd = (peak - equity_cents) / peak if peak else 0.0
    daily = (equity_cents - day_start) / day_start if day_start else 0.0
    return TripView(
        peak_cents=peak,
        day_start_cents=day_start,
        equity_cents=equity_cents,
        drawdown_pct=dd,
        daily_pnl_pct=daily,
        trips_drawdown=dd >= risk.max_drawdown_pct,
        trips_daily_loss=daily <= -risk.max_daily_loss_pct,
        # rebase_for_paper_reset raises on a non-positive equity (kill_switch.py:659-663)
        next_day_reset_refuses=equity_cents <= 0,
    )


@dataclass
class BookPlan:
    book: Book
    checkpoint_path: Path
    checkpoint_sha256: str
    risk: RiskSettings
    rec: Reconciliation
    gap_before: Gap
    gap_after_restatement: Gap
    rebaseline_needed: bool
    rebaseline_reason: str
    batch_id: str
    equity_now_cents: int
    restated_equity_cents: int
    deposit_key: str
    #: The action's deposit is booked in the checkpoint and the identity holds: the apply
    #: writes nothing (a re-plan after a completed action is a no-op, round 2).
    complete: bool
    #: This action's ledger rows the checkpoint has not booked: the apply books them at
    #: the ROW's amount, never re-sized (round 2, STUCK-K4).
    book_rows: tuple[tuple[str, int], ...]
    #: The rows this apply writes: the deposit, or a top-up closing drift while incomplete.
    new_rows: tuple[tuple[str, int], ...]
    projected_equity_cents: int
    #: A complete action: settles that now disagree and that it did not restate.
    outstanding: tuple[str, ...]
    trip_now: TripView
    trip_restated_only: TripView
    stranded_checkpoint: tuple[str, ...]
    refusals: list[str] = field(default_factory=list)
    #: Incomplete, and the action has written something (its restatement rows in the
    #: ledger, its keys booked in the checkpoint, or its re-seed rows): no unit may
    #: run, and no message may tell the operator to start one (round 4).
    in_flight: bool = False
    #: Printed, never refusing: e.g. positions on a FINAL verdict while in flight.
    warnings: list[str] = field(default_factory=list)
    #: The checkpoint's kill-switch section as read (a no-deposit action writes it back).
    kill_switch: dict[str, Any] = field(default_factory=dict)

    def identity(self) -> dict[str, Any]:
        """What ``--apply`` compares whole against the approved plan."""
        return {
            "book": self.book.name,
            "ledger_domain": self.book.ledger_domain,
            "checkpoint": str(self.checkpoint_path),
            "checkpoint_sha256": self.checkpoint_sha256,
            "restatements": [list(r) for r in self.rec.plan_rows()],
            "rebaseline_needed": self.rebaseline_needed,
            "batch_id": self.batch_id,
            "deposit_key": self.deposit_key,
            "complete": self.complete,
            "in_flight": self.in_flight,
            "book_rows": [list(r) for r in self.book_rows],
            "new_rows": [list(r) for r in self.new_rows],
            "bankroll_cents": self.risk.bankroll_cents,
        }


def _is_this_actions(key: str, action_key: str) -> bool:
    """Is ``key`` one of this action's re-seed rows: its deposit, or a derived top-up."""
    return key == action_key or key.startswith(f"{action_key}:topup-")


def _do_not_start(unit: str) -> str:
    return f"DO NOT start {unit}: this action is in flight. Fix the cause and re-run --apply."


def _stranded_equity_move(
    path: Path, rec: Reconciliation, verdicts: VenueVerdicts, stranded: Sequence[str]
) -> int:
    """How far equity moves when the book settles ``stranded`` on the venue's verdict,
    from the restated checkpoint, on a throwaway tracker."""
    sim = PnLTracker.from_checkpoint(path)
    for r in rec.restatements:
        sim.record_adjustment(r.amount_cents, key=r.key)
    before = sim.total_equity_cents
    for cid in stranded:
        if cid in verdicts.fractional:  # a "last fair price" settle (#2393): at that price
            sim.settle_contract_at(cid, verdicts.fractional[cid])
        else:
            sim.settle_contract(cid, verdicts.decided[cid])
    return sim.total_equity_cents - before


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _config_arg(exec_start: str) -> str | None:
    """The ``--config`` value of the unit's live ExecStart (``systemctl show -p ExecStart``)."""
    toks = exec_start.replace(";", " ").split()
    for i, tok in enumerate(toks):
        if tok == "--config" and i + 1 < len(toks):
            return toks[i + 1]
        if tok.startswith("--config="):
            return tok.split("=", 1)[1]
    return None


def select_books(books: Sequence[Book], names: Sequence[str] | None) -> list[Book]:
    """The books a run acts on. Named books when ``--book`` is given; otherwise only the
    books under the 2358 ruling, so the documented weather runbook (``--bankroll 100000``
    with no ``--book``) never reaches a book with another bankroll and another action
    (#2541 panel: economics' identity is built on 1,000,000)."""
    if names:
        return [b for b in books if b.name in names]
    return [b for b in books if b.action == RESTATE_2358]


def plan_book(
    book: Book,
    *,
    repo_root: Path,
    host: Host,
    store: Store,
    config_reader: ConfigReader,
    bankroll_cents: int,
    batch_id: str,
) -> BookPlan:
    """Everything the dry run reports and the apply needs. Writes nothing."""
    refusals: list[str] = []
    live_config = _config_arg(host.exec_start(book.unit))
    if live_config != book.config:
        refusals.append(
            f"{book.unit} runs --config {live_config!r}, not the declared {book.config!r}"
        )
    risk = config_reader(book.config)
    if risk.checkpoint_path != book.checkpoint:
        refusals.append(
            f"{book.config} writes checkpoint {risk.checkpoint_path!r}, "
            f"not the declared {book.checkpoint!r}"
        )
    if risk.bankroll_cents != bankroll_cents:
        refusals.append(
            f"--bankroll {bankroll_cents} differs from {book.config}'s "
            f"bankroll_cents {risk.bankroll_cents}"
        )

    path = repo_root / book.checkpoint
    if not path.exists():
        raise Refused(
            f"{book.name}: {book.checkpoint} does not exist. No plan can be made without it; "
            f"the book's boot refuses until it is back. {LOST_CHECKPOINT_REMEDY}"
        )
    sha = _sha256(path)
    raw = json.loads(path.read_text())
    checkpoint = PnLTracker.from_checkpoint(path)
    events = store.load_events(book.ledger_domain)
    asked = sorted(set(traded_contracts(events)) | checkpoint.open_position_ids)
    verdicts = store.venue_verdicts(asked, domain=book.venue_domain)
    rec = reconcile_book(
        book.ledger_domain,
        events,
        verdicts,
        asked=asked,
        initial_equity_cents=checkpoint._initial_equity_cents,  # noqa: SLF001
    )
    gap_before = gap(rec.tracker, checkpoint)

    restated = PnLTracker.from_checkpoint(path)
    for r in rec.restatements:
        restated.record_adjustment(r.amount_cents, key=r.key)
    after_events = [
        *events,
        *(
            r.ledger_event(domain=book.ledger_domain, occurred_at=datetime.now(UTC))
            for r in rec.pending
        ),
    ]
    gap_after = gap(fold_to_tracker(after_events, restated._initial_equity_cents), restated)  # noqa: SLF001

    rebaseline_needed = not gap_after.zero
    # This action's rows. The key names the action, never a date (round 1, E2).
    key = bankroll_reseed_key(book.ledger_domain, book.action.key)
    restated_equity = restated.total_equity_cents
    applied = restated.applied_adjustment_keys
    ours = [rs for rs in rec.reseeds if _is_this_actions(rs.key, key)]
    ledger_keys = {rs.key for rs in ours}
    reason = ""
    seed: list[LedgerEvent] | None = None
    # Refusals about STARTING the epoch; a completed action has started it already.
    epoch_refusals: list[str] = []
    if rebaseline_needed:
        if not book.rebaseline_ledger:
            epoch_refusals.append(
                f"the {book.ledger_domain} ledger does not fold to its checkpoint after the "
                f"restatement ({gap_after}); this book is not declared for a re-baseline"
            )
        else:
            # The re-seed replaces the log it is built from, so it gets that log: booked
            # bankroll rows are carried forward, and THIS action's own unbooked ones too
            # (round 4, F2: a re-baseline must not quarantine the action's deposit row).
            # Any other unbooked checkpoint-keyed row is an action this one cannot see
            # through, and the seed builder refuses it.
            try:
                seed = seed_events_from_tracker(
                    book.ledger_domain,
                    restated,
                    datetime.now(UTC),
                    account=ACCOUNT,
                    log=after_events,
                    carry_unbooked=frozenset(k for k in ledger_keys if k not in applied),
                )
            except InFlightAction as exc:
                epoch_refusals.append(f"the re-baseline cannot re-seed over the log: {exc}")
            if (
                seed is not None
                and not gap(
                    fold_to_tracker(seed, restated._initial_equity_cents),  # noqa: SLF001
                    restated,
                ).zero
            ):
                epoch_refusals.append(
                    "a re-seed of the restated checkpoint does not fold back to it"
                )
            reason = rebaseline_reason(book, gap_after, verdicts, rec)

    stranded = tuple(
        cid
        for cid in sorted(restated.open_position_ids)
        if (
            cid in verdicts.decided
            and cid not in verdicts.unfinalized
            and cid not in verdicts.contradictory
        )
        or cid in verdicts.fractional  # finalized at a price (#2393): final too
    )

    # THE DEPOSIT, RESUMABLE (round 2). This action's rows are its key and derived top-ups.
    # A row the ledger holds but the checkpoint never took (a kill between the two) is
    # BOOKED at the row's amount, never re-sized; any drift since is closed by a top-up
    # row, and only while the action is incomplete. Once the checkpoint has taken the
    # deposit and the identity holds, the action is COMPLETE and a re-plan writes
    # nothing: the book has traded since, and a top-up then would erase real P&L.
    # A 0c deposit row is written on purpose when no deposit is needed: its booked key
    # is the completion marker that makes a later re-plan a no-op.
    #
    # The R3 identity (initial equity == config bankroll + the ledger's re-seeds) must be
    # reconcilable after the action. A re-seed this action did not write, or a checkpoint
    # re-seeded outside it, is history this action cannot account for: refuse, never guess.
    foreign = sorted(rs.key for rs in rec.reseeds if not _is_this_actions(rs.key, key))
    if foreign:
        refusals.append(
            f"the ledger holds bankroll re-seed row(s) this action did not write: {foreign}"
        )
    # An action that deposits nothing writes only its 0c marker. A row under its key that
    # moves money is not this action's, whatever its key says: booked, it would pass the
    # identity below as a deposit nobody decided.
    moving = sorted((rs.key, rs.amount_cents) for rs in ours if rs.amount_cents)
    if moving and not book.action.deposit_to_bankroll:
        refusals.append(
            f"this action deposits nothing, but the ledger holds re-seed row(s) under its key "
            f"that move money: {moving}"
        )
    lost = sorted(k for k in applied if _is_this_actions(k, key) and k not in ledger_keys)
    if lost:
        refusals.append(f"the checkpoint booked re-seed(s) the ledger does not hold: {lost}")
    initial = checkpoint._initial_equity_cents  # noqa: SLF001
    booked = sum(rs.amount_cents for rs in ours if rs.key in applied)
    if initial != bankroll_cents + booked:
        refusals.append(
            f"the checkpoint's initial equity is {initial}, not the bankroll {bankroll_cents} "
            f"plus this action's booked re-seeds {booked}: it was re-seeded outside this action"
        )
    complete = (
        key in applied
        and not foreign
        and not lost
        and initial == bankroll_cents + sum(rs.amount_cents for rs in rec.reseeds)
    )
    # In flight: incomplete, and the action has already written something. Read from the
    # CHECKPOINT as it is (not the simulated restatement) and the ledger as it is.
    in_flight = not complete and (
        bool(rec.applied)
        or bool(ours)
        or any(
            k.endswith(RESTATEMENT_KEY_SUFFIX) or _is_this_actions(k, key)
            for k in checkpoint.applied_adjustment_keys
        )
    )
    warnings: list[str] = []
    book_rows: tuple[tuple[str, int], ...] = ()
    new_rows: tuple[tuple[str, int], ...] = ()
    outstanding: tuple[str, ...] = ()
    if complete:
        projected = checkpoint.total_equity_cents
        outstanding = tuple(r.settle_key for r in rec.pending)
        # the SAME checks the no-op apply makes before it starts the unit (round 3): a
        # dry run never says "none" for an apply that will refuse
        refusals.extend(
            f"the action is complete but {problem}"
            for problem in post_action_problems(book, path, store, bankroll_cents)
        )
    else:
        refusals.extend(epoch_refusals)
        ledger_stranded = rec.stranded if not rebaseline_needed else ()
        if stranded or ledger_stranded:
            if in_flight:
                # Mid-action a stranded position is NOT a refusal (round 4, b): the fix
                # would be to run the book, which must not happen now. Since #2313 it
                # settles on the venue's verdict when the book runs after completion.
                move = _stranded_equity_move(path, rec, verdicts, stranded)
                on_final = sorted({*stranded, *ledger_stranded})
                warnings.append(
                    f"{len(on_final)} open position(s) sit on a FINAL "
                    f"venue verdict ({', '.join(on_final)}); the action is "
                    "in flight, so they do not refuse it. When the book runs after completion "
                    "they settle on the venue's verdict; the checkpoint's positions among them "
                    + (
                        "move equity off the bankroll"
                        if book.action.deposit_to_bankroll
                        else "move equity from the restated equity"
                    )
                    + f" by {move:+d}c"
                )
            else:
                if stranded:
                    refusals.append(
                        f"{len(stranded)} open position(s) sit on a FINAL venue verdict "
                        f"({', '.join(stranded)}); the new epoch would start stranded. Nothing "
                        "is written yet: let the book settle them, then re-plan."
                    )
                if ledger_stranded:
                    refusals.append(
                        "the ledger holds open lots on a FINAL verdict: "
                        f"{', '.join(ledger_stranded)}"
                    )
        book_rows = tuple((rs.key, rs.amount_cents) for rs in ours if rs.key not in applied)
        if seed is not None:
            # computed from the SIMULATED post-re-baseline log (round 4, c); the carry
            # makes it equal the pre-re-baseline set, and this refuses if it does not
            after = tuple(
                (ev.idempotency_key, ev.price_cents)
                for ev in seed
                if ev.event_type == "adjustment"
                and ev.contract_id == BANKROLL_CONTRACT_ID
                and _is_this_actions(ev.idempotency_key, key)
                and ev.idempotency_key not in applied
            )
            if sorted(after) != sorted(book_rows):
                refusals.append(
                    "the re-baseline would change this action's unbooked re-seed rows: "
                    f"{list(book_rows)} before, {list(after)} after"
                )
            book_rows = after
        after_booking = restated_equity + sum(a for _, a in book_rows)
        # The equity the action ends at: the bankroll (the 2358 ruling), or, for an action
        # that deposits nothing, wherever the restatement leaves the book. Then the
        # remainder is 0: the deposit row is the 0c completion marker, and no top-up is
        # ever written (there is no target for drift to miss).
        target = bankroll_cents if book.action.deposit_to_bankroll else after_booking
        remainder = target - after_booking
        if key not in ledger_keys:
            new_rows = ((key, remainder),)
        elif remainder:
            n = 1 + sum(1 for rs in ours if rs.key != key)
            new_rows = ((f"{key}:topup-{n}", remainder),)
        projected = after_booking + sum(a for _, a in new_rows)
        # the SAME check the apply makes before the rebase: no dry run says "none" for an
        # apply that will refuse
        if projected != target:
            refusals.append(f"the re-seed would leave equity {projected}, not {target}")

    # a fresh load: a save appends to the tracker's pnl_history
    dropped = keys_a_save_would_drop(PnLTracker.from_checkpoint(path), raw)
    if dropped:
        refusals.append(
            f"{book.checkpoint} holds key(s) the tracker cannot write back: {sorted(dropped)}"
        )
    if in_flight and refusals:
        refusals.append(_do_not_start(book.unit))

    if not book.action.deposit_to_bankroll:
        # A no-deposit action writes the kill switch and drawdown sections back AS READ
        # (no new epoch). Two inputs that makes unsafe refuse here, not at apply (#2541
        # panel): a missing section (there is nothing to write back, and a None would be
        # written), and a restatement that LOWERS equity (the kept kill switch would then
        # sit above the book's equity, which the boot's desync guard reads as loosening).
        for section in ("kill_switch", "drawdown"):
            if not isinstance(raw.get(section), dict):
                refusals.append(
                    f"{book.checkpoint} has no {section} section; a no-deposit action "
                    "writes it back as read and cannot invent one"
                )
        if restated_equity < checkpoint.total_equity_cents:
            refusals.append(
                f"the restatement LOWERS equity ({checkpoint.total_equity_cents}c -> "
                f"{restated_equity}c); a no-deposit action keeps the kill switch as read, "
                "which would then sit above the equity: that needs an operator ruling on "
                "the book's risk state, not this action"
            )

    ks_snap = raw.get("kill_switch") or {}
    return BookPlan(
        book=book,
        checkpoint_path=path,
        checkpoint_sha256=sha,
        risk=risk,
        rec=rec,
        gap_before=gap_before,
        gap_after_restatement=gap_after,
        rebaseline_needed=rebaseline_needed,
        rebaseline_reason=reason,
        batch_id=batch_id if rebaseline_needed else "",
        equity_now_cents=checkpoint.total_equity_cents,
        restated_equity_cents=restated_equity,
        deposit_key=key,
        complete=complete,
        book_rows=book_rows,
        new_rows=new_rows,
        projected_equity_cents=projected,
        outstanding=outstanding,
        trip_now=trip_view(ks_snap, checkpoint.total_equity_cents, risk),
        trip_restated_only=trip_view(ks_snap, restated_equity, risk),
        stranded_checkpoint=stranded,
        refusals=refusals,
        in_flight=in_flight,
        warnings=warnings,
        kill_switch=dict(ks_snap),
    )


def keys_a_save_would_drop(tracker: PnLTracker, raw: dict[str, Any]) -> set[str]:
    """Top-level checkpoint keys a save (as :func:`_cas_save` makes it) would not write.

    A trial save into a throwaway directory, never the book's own path; the apply
    re-checks the real candidate before it replaces anything.
    """
    import tempfile

    aux = tracker.auxiliary_state
    with tempfile.TemporaryDirectory() as d:
        trial = Path(d) / "trial.json"
        tracker.save_checkpoint(
            trial,
            kill_switch_state=aux.get("kill_switch"),
            drawdown_state=aux.get("drawdown"),
            tracked_orders=aux.get("tracked_orders"),
            signal_settle_skips=raw.get("signal_settle_skips"),
        )
        return set(raw) - set(json.loads(trial.read_text()))


def rebaseline_reason(book: Book, g: Gap, verdicts: VenueVerdicts, rec: Reconciliation) -> str:
    """The quarantine batch's reason: what the batch absorbed, measured (P1 condition 1)."""
    unrec = [r for r in rec.records if r.klass is SettleClass.UNRECONCILED]
    if unrec:
        no_lot = sum(r.booked_cents is None for r in unrec)
        # A label for the reason text only; the day is a declared UTC choice (ADR-029).
        first = civil_day(min(r.occurred_at for r in unrec), Basis.INTERNAL_UTC)
        last = civil_day(max(r.occurred_at for r in unrec), Basis.INTERNAL_UTC)
        span = f"{first}..{last}"
        unrec_text = (
            f"{len(unrec)} of {len(rec.records)} settles unreconciled ({no_lot} with no lot in "
            f"the log, {len(unrec) - no_lot} recording other P&L than the fold), {span}"
        )
    else:
        unrec_text = f"0 of {len(rec.records)} settles unreconciled"
    lots = []
    for cid, cost in g.log_only_open:
        v = verdicts.decided.get(cid)
        if cid in verdicts.fractional:  # finalized at a price (#2393)
            verdict = f"venue last fair price {verdicts.fractional[cid]}c"
        else:
            verdict = "no venue verdict" if v is None else ("YES" if v else "NO")
        lots.append(f"{cid} (cost {cost}c, {verdict})")
    shift = (
        g.realized_cents
        - sum(c for _, c in g.log_only_open)
        + sum(c for _, c in g.checkpoint_only_open)
    )
    return (
        f"restatement_rebaseline {book.name}: fold-checkpoint dcash={g.cash_cents}c "
        f"dreal={g.realized_cents}c; open in the log only: {', '.join(lots) or 'none'}; "
        f"open in the checkpoint only: "
        f"{', '.join(c for c, _ in g.checkpoint_only_open) or 'none'}; "
        f"equal cash/realized shift (fold-checkpoint) {shift}c; {unrec_text}. "
        f"{book.rebaseline_note}"
    )


# ── the report ────────────────────────────────────────────────────────────────────


def _pct(x: float) -> str:
    return f"{100 * x:.2f}%"


def report(p: BookPlan) -> str:
    rec, b = p.rec, p.book
    counts = rec.counts()
    lines = [
        f"== {b.name}  (ledger {b.ledger_domain}, unit {b.unit}, checkpoint {b.checkpoint}, "
        f"sha256 {p.checkpoint_sha256[:16]})",
        "settles: " + "  ".join(f"{k.value} {n}" for k, n in counts.items() if n),
        f"restatement: {len(rec.restatements)} settle(s), sum {rec.restatement_cents}c "
        f"({len(rec.pending)} pending, {len(rec.applied)} already in the ledger)",
        f"fold - checkpoint BEFORE: dcash {p.gap_before.cash_cents}c "
        f"dreal {p.gap_before.realized_cents}c "
        f"open log-only {len(p.gap_before.log_only_open)} "
        f"checkpoint-only {len(p.gap_before.checkpoint_only_open)}",
        f"fold - checkpoint AFTER the restatement: dcash {p.gap_after_restatement.cash_cents}c "
        f"dreal {p.gap_after_restatement.realized_cents}c -> "
        + (
            f"RE-BASELINE the ledger (batch {p.batch_id})"
            if p.rebaseline_needed
            else "equal, no re-baseline"
        ),
    ]
    if p.rebaseline_needed:
        lines.append(f"  quarantine reason: {p.rebaseline_reason}")
    if p.complete:
        dep = f"{p.deposit_key} COMPLETE (booked), nothing to write"
    else:
        steps = [f"{k} {a:+d}c (booked from the ledger)" for k, a in p.book_rows]
        steps += [f"{k} {a:+d}c" for k, a in p.new_rows]
        dep = ", ".join(steps) or "nothing to write"
    lines += [
        f"equity: now {p.equity_now_cents}c -> restated {p.restated_equity_cents}c -> "
        f"re-seed {dep} -> {p.projected_equity_cents}c",
        _trip_line("kill switch NOW", p.trip_now, p.risk),
        _trip_line("RESTATED ONLY (no re-seed)", p.trip_restated_only, p.risk),
    ]
    if p.trip_restated_only.trips_drawdown or p.trip_restated_only.trips_daily_loss:
        lines.append(f"  {TRIP_STOPS}")
    if p.complete:
        lines.append(
            "after the action: ACTION COMPLETE, nothing to write. --apply starts the unit "
            "only after checking fold == checkpoint and the identity"
        )
        if p.outstanding:
            lines.append(
                f"  outstanding: {len(p.outstanding)} settle(s) now disagree that this completed "
                f"action did not restate ({', '.join(p.outstanding[:5])}); a new operator "
                "action, not this one"
            )
    elif b.action.deposit_to_bankroll:
        lines.append(
            f"after the action: equity = peak = day_start = {p.projected_equity_cents}c; "
            "drawdown 0, daily 0: no trip"
        )
    else:
        ks = p.kill_switch
        lines.append(
            f"after the action: NO DEPOSIT (action {b.action.key}: the re-seed row is the 0c "
            f"completion marker); equity {p.projected_equity_cents}c. The kill switch "
            f"(triggered {bool(ks.get('triggered'))}, reason {ks.get('trigger_reason')}, "
            f"equity {ks.get('current_equity_cents')}c) and the drawdown monitor are written "
            "back as they are; the book's first equity update adopts the restated equity, as "
            "it would a settle: the RESTATED ONLY line above"
        )
    if p.in_flight:
        lines.append(
            "IN FLIGHT: this action has written and is not complete. The unit must stay "
            "stopped until --apply finishes it (its boot refuses; the one exception is an "
            "unreadable ledger before the action's first checkpoint write)"
        )
    lines += [
        "stranded (checkpoint open on a FINAL verdict): "
        + (", ".join(p.stranded_checkpoint) or "none"),
        *(f"WARNING: {w}" for w in p.warnings),
        "REFUSALS: " + ("; ".join(p.refusals) if p.refusals else "none"),
    ]
    return "\n".join(lines)


def _trip_line(label: str, t: TripView, risk: RiskSettings) -> str:
    return (
        f"{label}: equity {t.equity_cents}c, peak {t.peak_cents}c, day_start {t.day_start_cents}c; "
        f"drawdown {_pct(t.drawdown_pct)} (trips at {_pct(risk.max_drawdown_pct)}: "
        f"{'YES' if t.trips_drawdown else 'no'}), daily {_pct(t.daily_pnl_pct)} "
        f"(trips at -{_pct(risk.max_daily_loss_pct)}: {'YES' if t.trips_daily_loss else 'no'}); "
        f"next-day reset {'REFUSES (equity <= 0)' if t.next_day_reset_refuses else 'would rebase'}"
    )


# ── the apply ─────────────────────────────────────────────────────────────────────


def _cas_save(
    tracker: PnLTracker,
    path: Path,
    expected_sha: str,
    *,
    ks: dict | None,
    dd: dict | None,
    tracked: Any,
) -> str:
    """Replace the checkpoint only if it is still the file we planned from, and only with
    one that keeps every key it had.

    The new state is written to a candidate file first. It must keep every top-level key
    of the current file (``signal_settle_skips`` is carried through explicitly: the
    tracker writes it but never restores it), and the current file's sha256 must still be
    ``expected_sha`` (another writer, e.g. the halt scrubber's ``clear_halt``, may have
    rewritten it). Only then does the candidate replace it, atomically.
    """
    current = json.loads(path.read_text())
    candidate = path.with_name(f"{path.stem}.restate-candidate.json")
    tracker.save_checkpoint(
        candidate,
        kill_switch_state=ks,
        drawdown_state=dd,
        tracked_orders=tracked,
        signal_settle_skips=current.get("signal_settle_skips"),
    )
    lost = set(current) - set(json.loads(candidate.read_text()))
    if lost:
        candidate.unlink()
        raise Refused(f"{path}: the new checkpoint would drop key(s) {sorted(lost)}")
    now = _sha256(path)
    if now != expected_sha:
        candidate.unlink()
        raise Refused(
            f"{path} changed since it was read (sha256 {now[:16]} != {expected_sha[:16]}); re-plan"
        )
    os.replace(candidate, path)
    return _sha256(path)


def apply_book(p: BookPlan, *, host: Host, store: Store, now: datetime) -> str:
    """Carry out one book's approved plan, and say what it did.

    ``"applied"``: the action's writes, its checks, then the unit started.
    ``"complete"``: the action was already complete; nothing written, checked, started.
    ``"complete-active"``: complete, and its unit already runs. Nothing to do: a two-book
    resume after one book finished must not refuse that book for being active, nor start
    it twice (round 3); ``--verify`` checks it.

    Otherwise the unit must be stopped. Once anything is written, every refusal and every
    failure says not to start the unit (round 4): it would refuse to boot anyway.
    """
    b = p.book
    state = host.is_active(b.unit)
    if p.complete and state in RUNNING_STATES:
        # never "stop it first" for a COMPLETE book (round 4, A5): its problems, if any, are
        # printed by the caller as a WARNING, and --verify is where they are judged
        return "complete-active"
    if p.complete and state not in STOPPED_STATES:
        # neither running nor stopped (deactivating, unknown, unreadable): say what it IS,
        # and still never ask for a stop (round 6)
        raise Refused(
            f"{b.unit} is {state!r}, neither running nor stopped. The action is complete, so "
            "nothing will be written: let the unit settle (systemctl --user status) and re-run."
        )
    if state not in STOPPED_STATES:
        raise Refused(f"{b.unit} is {state!r}; stop it first")
    if p.refusals:
        raise Refused(f"{b.name}: the plan refuses: {'; '.join(p.refusals)}")
    if p.complete:
        # A completed action (a kill after its last write, say) writes NOTHING: it checks
        # what it wrote, then starts the unit.
        problems = post_action_problems(p.book, p.checkpoint_path, store, p.risk.bankroll_cents)
        if problems:
            raise Refused(f"{b.name}: the action is complete but {'; '.join(problems)}")
        host.start(b.unit)
        return "complete"

    wrote = [p.in_flight]
    try:
        _write_the_action(p, store=store, now=now, wrote=wrote)
    except Exception as exc:
        if not wrote[0]:
            raise
        detail = str(exc) if isinstance(exc, Refused) else f"{type(exc).__name__}: {exc}"
        raise Refused(f"{detail}. {_do_not_start(b.unit)}") from exc
    host.start(b.unit)
    return "applied"


def _write_the_action(p: BookPlan, *, store: Store, now: datetime, wrote: list[bool]) -> None:
    """Steps 1-5 of the apply. ``wrote[0]`` turns True after the first durable write."""
    b = p.book
    # 1. ledger restatement, under a lock on the settles it restates; each settle row
    #    must still be exactly the row the plan priced (contract, encoded outcome, P&L)
    settle_rows = {r.settle_key: r for r in p.rec.records}
    fp: dict[str, tuple[str, int, int | None]] = {}
    for rs in p.rec.pending:
        rec = settle_rows[rs.settle_key]
        fp[rs.settle_key] = (rec.contract_id, rec.price_cents, rec.recorded_cents)
    if fp:
        store.append_restatements(
            b.ledger_domain,
            [rs.ledger_event(domain=b.ledger_domain, occurred_at=now) for rs in p.rec.pending],
            fp,
        )
        wrote[0] = True

    # 2. checkpoint restatement (keyed: an adjustment already applied books nothing)
    tracker = PnLTracker.from_checkpoint(p.checkpoint_path)
    aux = tracker.auxiliary_state
    for rs in p.rec.restatements:
        tracker.record_adjustment(rs.amount_cents, key=rs.key)
    sha = _cas_save(
        tracker,
        p.checkpoint_path,
        p.checkpoint_sha256,
        ks=aux.get("kill_switch"),
        dd=aux.get("drawdown"),
        tracked=aux.get("tracked_orders"),
    )
    wrote[0] = True

    # 3. P1: re-baseline the ledger to the restated checkpoint, in ONE quarantine batch
    if p.rebaseline_needed:
        # the log it replaces, with THIS action's unbooked re-seed rows carried (round 4)
        try:
            seed = seed_events_from_tracker(
                b.ledger_domain,
                tracker,
                now,
                account=ACCOUNT,
                log=store.load_events(b.ledger_domain),
                carry_unbooked=frozenset(k for k, _ in p.book_rows),
            )
        except InFlightAction as exc:
            raise Refused(f"{b.name}: the re-baseline cannot re-seed over the log: {exc}") from exc
        # reseed_events' contract: the caller verifies the fold BEFORE the write
        if not gap(fold_to_tracker(seed, tracker._initial_equity_cents), tracker).zero:  # noqa: SLF001
            raise Refused(f"{b.name}: the re-seed does not fold back to the restated checkpoint")
        store.rebaseline(b.ledger_domain, seed, reason=p.rebaseline_reason, batch_id=p.batch_id)
        wrote[0] = True

    # 4. bankroll re-seed: the audit row, then the checkpoint, with the kill switch and
    #    drawdown monitor rebased in the SAME write (else the boot guard reads the old
    #    equity scale as a loss: factory.py:2745, 'would_loosen')
    #    Rows the ledger already holds are booked at THEIR amount (the audit row landed,
    #    the checkpoint did not); only the plan's new row (the deposit, or a top-up) is
    #    written, and always before the checkpoint takes it.
    for k, amount in p.book_rows:
        tracker.record_bankroll_reseed(amount, key=k)
    for k, amount in p.new_rows:
        store.append_event(
            bankroll_reseed_event(
                domain=b.ledger_domain, key=k, amount_cents=amount, occurred_at=now
            )
        )
        wrote[0] = True
        tracker.record_bankroll_reseed(amount, key=k)
    equity = tracker.total_equity_cents
    # The 2358 ruling ends at the bankroll whatever the plan said; an action with no deposit
    # ends at the equity the approved plan projected (its re-seed rows are all 0c).
    target = p.risk.bankroll_cents if b.action.deposit_to_bankroll else p.projected_equity_cents
    if equity != target:
        raise Refused(f"{b.name}: equity after the re-seed is {equity}, not {target}")
    ks_state: dict | None
    dd_state: dict | None
    if b.action.deposit_to_bankroll:
        tracker.new_trading_day()
        basis = _DOMAIN_BASIS["weather"]
        ks = KillSwitch(initial_equity_cents=equity, basis=basis)
        ks.rebase_for_paper_reset(
            equity, basis_day=f"{civil_day(now, basis).isoformat()}@{basis.name}"
        )
        dm = DrawdownMonitor(initial_equity_cents=equity)
        dm.restore_state(aux.get("drawdown") or {})
        dm.record_equity(equity)
        dm.reset()
        ks_state, dd_state = ks.snapshot_state(), dm.snapshot_state()
    else:
        # No deposit, so no new epoch: nothing was ruled about this book's peak, trip or
        # day anchor, and a reset here would hand it a fresh budget (#2250). The sections
        # go back as they are; the book's first update_equity adopts the restated equity
        # as it adopts any settle, and the boot's desync guard may only tighten.
        ks_state, dd_state = aux.get("kill_switch"), aux.get("drawdown")
    _cas_save(
        tracker,
        p.checkpoint_path,
        sha,
        ks=ks_state,
        dd=dd_state,
        tracked=aux.get("tracked_orders"),
    )

    # 5. the invariants the design rests on, read back from what was WRITTEN
    problems = post_action_problems(p.book, p.checkpoint_path, store, p.risk.bankroll_cents)
    if problems:
        raise Refused(f"{b.name}: after the action {'; '.join(problems)}")


def post_action_problems(
    book: Book, checkpoint_path: Path, store: Store, bankroll_cents: int
) -> list[str]:
    """What is wrong with a book after the action, read from the checkpoint FILE and
    the ledger; empty when nothing is. Shared by the apply's last step and ``--verify``.

    * the ledger folds to the checkpoint (the boot healer's condition, and stricter);
    * R3's identity: the checkpoint's initial equity is the config bankroll plus EVERY
      re-seed row the ledger records. A second deposit row, which the fold cannot see
      (its realized P&L is NULL), breaks it (round 1, E2);
    * this action's deposit is booked in the checkpoint.
    """
    problems: list[str] = []
    written = PnLTracker.from_checkpoint(checkpoint_path)
    events = store.load_events(book.ledger_domain)
    g = gap(fold_to_tracker(events, written._initial_equity_cents), written)  # noqa: SLF001
    if not g.zero:
        problems.append(f"the ledger does not fold to the checkpoint: {g}")
    reseeded = sum(
        e.price_cents
        for e in events
        if e.event_type == "adjustment" and e.contract_id == BANKROLL_CONTRACT_ID
    )
    initial = written._initial_equity_cents  # noqa: SLF001
    if initial != bankroll_cents + reseeded:
        problems.append(
            f"the checkpoint's initial equity {initial} is not the bankroll "
            f"{bankroll_cents} plus the ledger's re-seeds {reseeded}"
        )
    key = bankroll_reseed_key(book.ledger_domain, book.action.key)
    if key not in written.applied_adjustment_keys:
        problems.append(f"the checkpoint has not booked {key}")
    return problems


def verify_book(
    book: Book,
    *,
    repo_root: Path,
    host: Host,
    store: Store,
    config_reader: ConfigReader,
    bankroll_cents: int,
) -> tuple[list[str], list[str]]:
    """``--verify``, READ-ONLY: is the action complete and the book running?

    Returns ``(problems, outstanding)``. Empty ``problems`` is a PASS.

    The POSITIVE post-start check. A journal grep for the healer is only a silence check:
    the healer runs only when ``SIBYL_PAPER_LEDGER_SHADOW=1``, returns before logging for
    a checkpoint whose name yields no ledger domain (paper-weather's), and logs its
    fail-soft path at DEBUG. This reads the facts instead: the post-action invariants,
    every restatement in the live log applied, and the unit active.

    ``outstanding`` is its own category, never a failure (round 3): a settle that
    disagrees only AFTER the action completed is one the completed action deliberately
    does not top up over (the book has traded since). It is reported, for a new action.
    """
    path = repo_root / config_reader(book.config).checkpoint_path
    problems = post_action_problems(book, path, store, bankroll_cents)
    events = store.load_events(book.ledger_domain)
    asked = sorted(
        set(traded_contracts(events)) | PnLTracker.from_checkpoint(path).open_position_ids
    )
    rec = reconcile_book(
        book.ledger_domain,
        events,
        store.venue_verdicts(asked, domain=book.venue_domain),
        asked=asked,
        initial_equity_cents=PnLTracker.from_checkpoint(path)._initial_equity_cents,  # noqa: SLF001
    )
    applied = PnLTracker.from_checkpoint(path).applied_adjustment_keys
    unapplied = sorted(k for k in rec.applied if k not in applied)
    if unapplied:
        problems.append(
            f"{len(unapplied)} restatement(s) in the ledger the checkpoint has not booked "
            "(the action is in flight)"
        )
    outstanding: list[str] = []
    if rec.pending:
        if problems:
            problems.append(f"{len(rec.pending)} restatement(s) missing from the ledger")
        else:
            outstanding = [r.settle_key for r in rec.pending]
    state = host.is_active(book.unit)
    if state != "active":
        problems.append(f"{book.unit} is {state!r}, not active")
    return problems, outstanding


# ── the plan file and main ────────────────────────────────────────────────────────


def plan_document(plans: Iterable[BookPlan]) -> dict[str, Any]:
    return {"version": PLAN_VERSION, "books": {p.book.name: p.identity() for p in plans}}


def run(
    argv: Sequence[str] | None,
    *,
    repo_root: Path,
    host: Host,
    store: Store,
    config_reader: ConfigReader,
    books: Sequence[Book],
    now: datetime,
    new_batch_id: Callable[[], str],
    out: Callable[[str], None] = print,
) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--bankroll",
        type=int,
        required=True,
        help=(
            "each selected book's config bankroll_cents, which the action's identity is built "
            "on; a book under the 2358 ruling ends at exactly this equity, in cents"
        ),
    )
    ap.add_argument(
        "--book",
        action="append",
        choices=[b.name for b in books],
        help="default: the books under the 2358 ruling (the two weather books); name any "
        "other book, e.g. paper-economics, explicitly",
    )
    ap.add_argument("--plan-out", type=Path, help="dry run: write the plan file here")
    ap.add_argument("--apply", action="store_true", help="carry out --plan (units must be stopped)")
    ap.add_argument("--plan", type=Path, help="the approved plan file (required with --apply)")
    ap.add_argument(
        "--verify",
        action="store_true",
        help="READ-ONLY: check the action is complete and the units are running",
    )
    args = ap.parse_args(argv)
    if args.apply and not args.plan:
        ap.error("--apply requires --plan")
    if args.verify and (args.apply or args.plan_out or args.plan):
        ap.error("--verify is read-only; it takes none of --apply, --plan, --plan-out")

    selected = select_books(books, args.book)
    if args.verify:
        failed = 0
        for b in selected:
            # each book is verified on its own: one that cannot be read is a FAIL line,
            # never a crash that leaves the next book unverified (round 3)
            try:
                problems, outstanding = verify_book(
                    b, repo_root=repo_root, host=host, store=store,
                    config_reader=config_reader, bankroll_cents=args.bankroll,
                )  # fmt: skip
            except Exception as exc:  # noqa: BLE001 — read-only; report it, verify the next
                # a ReconciliationError (the venue lookup failed, ...) or an unreadable store
                problems, outstanding = [f"could not verify: {type(exc).__name__}: {exc}"], []
                if isinstance(exc, FileNotFoundError):
                    problems.append(LOST_CHECKPOINT_REMEDY)
            failed += bool(problems)
            out(f"VERIFY {b.name}: " + ("PASS" if not problems else "FAIL: " + "; ".join(problems)))
            if outstanding:
                out(
                    f"OUTSTANDING {b.name}: {len(outstanding)} settle(s) disagree with the venue "
                    "after the action completed; the action does not top up over traded P&L "
                    f"(a new operator action): {', '.join(outstanding[:5])}"
                )
        return 1 if failed else 0
    approved: dict[str, Any] = {}
    if args.apply:
        doc = json.loads(args.plan.read_text())
        if doc.get("version") != PLAN_VERSION:
            out(f"REFUSED: plan version {doc.get('version')!r}, expected {PLAN_VERSION}")
            return 2
        approved = doc["books"]

    plans = []
    for b in selected:
        batch = approved.get(b.name, {}).get("batch_id") or new_batch_id()
        try:
            p = plan_book(
                b,
                repo_root=repo_root,
                host=host,
                store=store,
                config_reader=config_reader,
                bankroll_cents=args.bankroll,
                batch_id=batch,
            )
        except Refused as exc:
            out(f"REFUSED {b.name}: {exc}")
            return 2
        plans.append(p)
        out(report(p))

    if not args.apply:
        if args.plan_out:
            args.plan_out.write_text(json.dumps(plan_document(plans), indent=2, sort_keys=True))
            out(f"plan written: {args.plan_out}")
        return 1 if any(p.refusals for p in plans) else 0

    for p in plans:
        want = approved.get(p.book.name)
        if want != p.identity():
            out(f"REFUSED {p.book.name}: the fresh plan differs from the approved one; re-plan")
            return 2
    for p in plans:
        try:
            status = apply_book(p, host=host, store=store, now=now)
        except Refused as exc:
            out(f"REFUSED {p.book.name}: {exc}")
            return 2
        out(
            {
                "applied": f"APPLIED {p.book.name}",
                "complete": f"COMPLETE {p.book.name}: nothing written; checked, started "
                f"{p.book.unit}",
                "complete-active": f"COMPLETE {p.book.name}: {p.book.unit} already running, "
                "nothing to do (run --verify)",
            }[status]
        )
        if status == "complete-active" and p.refusals:
            out(
                f"WARNING {p.book.name}: "
                + "; ".join(p.refusals)
                + ". The unit was left running; run --verify, which judges these."
            )
    return 0


def main() -> int:  # pragma: no cover - the production wiring
    import uuid

    from sibyl.db import get_db

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    return run(
        None,
        repo_root=_REPO,
        host=SystemdHost(),
        store=PgStore(get_db()),
        config_reader=read_config,
        books=BOOKS,
        now=datetime.now(UTC),
        new_batch_id=lambda: uuid.uuid4().hex,
    )


if __name__ == "__main__":
    sys.exit(main())
