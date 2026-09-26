#!/usr/bin/env python3
"""Restate the weather paper books on the venue's verdict and re-seed their bankroll (#2358).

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

Usage (on gmk; ``set -a; . /etc/sibyl/env; set +a`` first, for the DB):
  scripts/restate_paper_books_from_venue.py --bankroll 100000 --plan-out /tmp/restate_plan.json
  systemctl --user stop sibyl-paper-weather sibyl-paper-weather-ensemble
  scripts/restate_paper_books_from_venue.py --bankroll 100000 --apply --plan /tmp/restate_plan.json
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

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "src"))

from sibyl.civil import civil_day  # noqa: E402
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
    LedgerEvent,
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
#: ``venue_determination.domain`` for both books' markets.
VENUE_DOMAIN = "weather"
#: Unit states in which the book's process is not running.
STOPPED_STATES = frozenset({"inactive", "failed"})
PLAN_VERSION = 1
#: The operator action the bankroll re-seed belongs to. Its key names this, never a
#: date, so re-planning the same action can never mint a second deposit (round 1, E2).
RESEED_ACTION = "restate-2358"


@dataclass(frozen=True)
class Book:
    """One paper book, DECLARED, never inferred from a file name (#2374, #2376)."""

    name: str
    ledger_domain: str
    unit: str
    config: str
    checkpoint: str
    #: P1: re-baseline the ledger to the checkpoint when it does not fold to it.
    rebaseline_ledger: bool = False
    #: Recorded in the quarantine batch's reason (P1 condition 1).
    rebaseline_note: str = ""


BOOKS: tuple[Book, ...] = (
    Book(
        name="paper-weather",
        ledger_domain="weather",
        unit="sibyl-paper-weather.service",
        config="/etc/sibyl/paper_weather.toml",
        checkpoint="data/paper_state_weather_v2.json",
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
        unit="sibyl-paper-weather-ensemble.service",
        config="/etc/sibyl/paper_weather_ensemble.toml",
        checkpoint="data/paper_weather_ensemble_state.json",
    ),
)

# What a trip stops, proven from code at c12fd5f77 (restate-weather/DESIGN.md, Q1).
TRIP_STOPS = (
    "while tripped the per-contract loop breaks at its first statement "
    "(live_trader.py:2187-2188): no market data, model pricing, decision rows "
    "(_record_alpha_prediction), orders or mark-to-market; the weather_baseline pass records "
    "nothing (empty ladder index, :6594-6606). Settlement, the forecast sweep and venue "
    "capture continue. No automatic reset reaches this book (#2374)."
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
    def venue_verdicts(self, tickers: Sequence[str]) -> VenueVerdicts: ...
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
    """The book's config exactly as ``sibyl run --config`` loads it."""
    from sibyl.config.loader import load_config

    cfg = load_config(path)
    return RiskSettings(
        checkpoint_path=cfg.trader.checkpoint_path,
        bankroll_cents=int(cfg.risk.bankroll_cents),
        max_daily_loss_pct=float(cfg.risk.max_daily_loss_pct),
        max_drawdown_pct=float(cfg.risk.max_drawdown_pct),
    )


class SystemdHost:
    """User-scope systemd (the weather units are user units)."""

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


_EVENTS_SQL = """
SELECT domain, account, event_type, contract_id, side, quantity, price_cents, fee_cents,
       multiplier, realized_pnl_cents, occurred_at, trace_id, idempotency_key
  FROM paper_ledger_events
 WHERE domain = %s AND account = %s
 ORDER BY seq ASC
"""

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
        rows = self._db.fetch_all(_EVENTS_SQL, (domain, ACCOUNT))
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

    def venue_verdicts(self, tickers: Sequence[str]) -> VenueVerdicts:
        return venue_verdicts(tickers, domain=VENUE_DOMAIN, db=self._db)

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
    deposit_cents: int | None  # None: this key is already applied to the checkpoint
    trip_now: TripView
    trip_restated_only: TripView
    stranded_checkpoint: tuple[str, ...]
    refusals: list[str] = field(default_factory=list)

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
            "deposit_cents": self.deposit_cents,
            "bankroll_cents": self.risk.bankroll_cents,
        }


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
    sha = _sha256(path)
    raw = json.loads(path.read_text())
    checkpoint = PnLTracker.from_checkpoint(path)
    events = store.load_events(book.ledger_domain)
    asked = sorted(set(traded_contracts(events)) | checkpoint.open_position_ids)
    verdicts = store.venue_verdicts(asked)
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
    reason = ""
    if rebaseline_needed:
        if not book.rebaseline_ledger:
            refusals.append(
                f"the {book.ledger_domain} ledger does not fold to its checkpoint after the "
                f"restatement ({gap_after}); this book is not declared for a re-baseline"
            )
        else:
            seed = seed_events_from_tracker(
                book.ledger_domain, restated, datetime.now(UTC), account=ACCOUNT
            )
            if not gap(fold_to_tracker(seed, restated._initial_equity_cents), restated).zero:  # noqa: SLF001
                refusals.append("a re-seed of the restated checkpoint does not fold back to it")
            reason = rebaseline_reason(book, gap_after, verdicts, rec)

    stranded = tuple(
        cid
        for cid in sorted(restated.open_position_ids)
        if cid in verdicts.decided
        and cid not in verdicts.unfinalized
        and cid not in verdicts.contradictory
    )
    if stranded:
        refusals.append(
            f"{len(stranded)} open position(s) sit on a FINAL venue verdict "
            f"({', '.join(stranded)}); "
            "the new epoch would start stranded. Let the book settle them, then re-plan."
        )
    if rec.stranded and not rebaseline_needed:
        refusals.append(f"the ledger holds open lots on a FINAL verdict: {', '.join(rec.stranded)}")

    key = bankroll_reseed_key(book.ledger_domain, RESEED_ACTION)
    restated_equity = restated.total_equity_cents
    deposit: int | None = (
        None if key in restated.applied_adjustment_keys else bankroll_cents - restated_equity
    )
    for rs in rec.reseeds:
        if rs.key == key and deposit is not None and rs.amount_cents != deposit:
            refusals.append(
                f"the ledger's {key} row holds {rs.amount_cents}, this plan deposits {deposit}"
            )
    # The R3 identity (initial equity == config bankroll + the ledger's re-seeds) must be
    # reconcilable after the action. A re-seed this action did not write, or a checkpoint
    # re-seeded before it, is history this action cannot account for: refuse, never guess.
    foreign = sorted(rs.key for rs in rec.reseeds if rs.key != key)
    if foreign:
        refusals.append(
            f"the ledger holds bankroll re-seed row(s) this action did not write: {foreign}"
        )
    if deposit is not None and checkpoint._initial_equity_cents != bankroll_cents:  # noqa: SLF001
        refusals.append(
            f"the checkpoint's initial equity is {checkpoint._initial_equity_cents}, "  # noqa: SLF001
            f"not the bankroll {bankroll_cents}: it was re-seeded outside this action"
        )
    after_deposit = restated_equity + (deposit or 0)
    if deposit is not None and after_deposit != bankroll_cents:
        refusals.append(f"the re-seed would leave equity {after_deposit}, not {bankroll_cents}")

    # a fresh load: a save appends to the tracker's pnl_history
    dropped = keys_a_save_would_drop(PnLTracker.from_checkpoint(path), raw)
    if dropped:
        refusals.append(
            f"{book.checkpoint} holds key(s) the tracker cannot write back: {sorted(dropped)}"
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
        deposit_cents=deposit,
        trip_now=trip_view(ks_snap, checkpoint.total_equity_cents, risk),
        trip_restated_only=trip_view(ks_snap, restated_equity, risk),
        stranded_checkpoint=stranded,
        refusals=refusals,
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
        first = min(r.occurred_at for r in unrec).date()
        last = max(r.occurred_at for r in unrec).date()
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
    dep = "already applied" if p.deposit_cents is None else f"{p.deposit_cents:+d}c"
    lines += [
        f"equity: now {p.equity_now_cents}c -> restated {p.restated_equity_cents}c -> "
        f"re-seed {p.deposit_key} {dep} -> {p.risk.bankroll_cents}c",
        _trip_line("kill switch NOW", p.trip_now, p.risk),
        _trip_line("RESTATED ONLY (no re-seed)", p.trip_restated_only, p.risk),
    ]
    if p.trip_restated_only.trips_drawdown or p.trip_restated_only.trips_daily_loss:
        lines.append(f"  {TRIP_STOPS}")
    lines += [
        f"after the action: equity = peak = day_start = {p.risk.bankroll_cents}c; "
        "drawdown 0, daily 0: no trip",
        "stranded (checkpoint open on a FINAL verdict): "
        + (", ".join(p.stranded_checkpoint) or "none"),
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


def apply_book(p: BookPlan, *, host: Host, store: Store, now: datetime) -> None:
    """Carry out one book's approved plan. The unit must be stopped."""
    b = p.book
    state = host.is_active(b.unit)
    if state not in STOPPED_STATES:
        raise Refused(f"{b.unit} is {state!r}; stop it first")
    if p.refusals:
        raise Refused(f"{b.name}: the plan refuses: {'; '.join(p.refusals)}")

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

    # 3. P1: re-baseline the ledger to the restated checkpoint, in ONE quarantine batch
    if p.rebaseline_needed:
        seed = seed_events_from_tracker(b.ledger_domain, tracker, now, account=ACCOUNT)
        # reseed_events' contract: the caller verifies the fold BEFORE the write
        if not gap(fold_to_tracker(seed, tracker._initial_equity_cents), tracker).zero:  # noqa: SLF001
            raise Refused(f"{b.name}: the re-seed does not fold back to the restated checkpoint")
        store.rebaseline(b.ledger_domain, seed, reason=p.rebaseline_reason, batch_id=p.batch_id)

    # 4. bankroll re-seed: the audit row, then the checkpoint, with the kill switch and
    #    drawdown monitor rebased in the SAME write (else the boot guard reads the old
    #    equity scale as a loss: factory.py:2745, 'would_loosen')
    if p.deposit_cents is not None:
        store.append_event(
            bankroll_reseed_event(
                domain=b.ledger_domain,
                key=p.deposit_key,
                amount_cents=p.deposit_cents,
                occurred_at=now,
            )
        )
        tracker.record_bankroll_reseed(p.deposit_cents, key=p.deposit_key)
    equity = tracker.total_equity_cents
    if equity != p.risk.bankroll_cents:
        raise Refused(
            f"{b.name}: equity after the re-seed is {equity}, not {p.risk.bankroll_cents}"
        )
    tracker.new_trading_day()
    basis = _DOMAIN_BASIS["weather"]
    ks = KillSwitch(initial_equity_cents=equity, basis=basis)
    ks.rebase_for_paper_reset(equity, basis_day=f"{civil_day(now, basis).isoformat()}@{basis.name}")
    dm = DrawdownMonitor(initial_equity_cents=equity)
    dm.restore_state(aux.get("drawdown") or {})
    dm.record_equity(equity)
    dm.reset()
    _cas_save(
        tracker,
        p.checkpoint_path,
        sha,
        ks=ks.snapshot_state(),
        dd=dm.snapshot_state(),
        tracked=aux.get("tracked_orders"),
    )

    # 5. the invariant the design rests on: the ledger folds to the checkpoint
    written = PnLTracker.from_checkpoint(p.checkpoint_path)
    events = store.load_events(b.ledger_domain)
    g = gap(fold_to_tracker(events, written._initial_equity_cents), written)  # noqa: SLF001
    if not g.zero:
        raise Refused(f"{b.name}: after the action the ledger does not fold to the checkpoint: {g}")
    # ... and R3's identity holds: the checkpoint's initial equity is the config bankroll
    # plus every re-seed the ledger records. A second deposit row, which the fold cannot
    # see (its realized P&L is NULL), breaks it (round 1, E2).
    reseeded = sum(
        e.price_cents
        for e in events
        if e.event_type == "adjustment" and e.contract_id == BANKROLL_CONTRACT_ID
    )
    if written._initial_equity_cents != p.risk.bankroll_cents + reseeded:  # noqa: SLF001
        raise Refused(
            f"{b.name}: the checkpoint's initial equity {written._initial_equity_cents} is not "  # noqa: SLF001
            f"the bankroll {p.risk.bankroll_cents} plus the ledger's re-seeds {reseeded}"
        )

    host.start(b.unit)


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
        "--bankroll", type=int, required=True, help="each book's equity after the action, in cents"
    )
    ap.add_argument(
        "--book", action="append", choices=[b.name for b in books], help="default: every book"
    )
    ap.add_argument("--plan-out", type=Path, help="dry run: write the plan file here")
    ap.add_argument("--apply", action="store_true", help="carry out --plan (units must be stopped)")
    ap.add_argument("--plan", type=Path, help="the approved plan file (required with --apply)")
    args = ap.parse_args(argv)
    if args.apply and not args.plan:
        ap.error("--apply requires --plan")

    selected = [b for b in books if not args.book or b.name in args.book]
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
        p = plan_book(
            b,
            repo_root=repo_root,
            host=host,
            store=store,
            config_reader=config_reader,
            bankroll_cents=args.bankroll,
            batch_id=batch,
        )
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
            apply_book(p, host=host, store=store, now=now)
        except Refused as exc:
            out(f"REFUSED {p.book.name}: {exc}")
            return 2
        out(f"APPLIED {p.book.name}")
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
