"""Real Postgres: a settling book recovers ITS OWN ledger identity, never another book's (#2357).

When a position settles and the in-memory signal registry has no entry for it (an
ungraceful restart, or a book that never minted a prediction), ``_settle_expired``
recovers the identity from the durable ledger. It used to take the newest OPEN row of
ANY model. The weather-ensemble book mints no identity, so on gmk 26 of its settles
BORROWED paper-weather's open ``weather_v2`` rows and wrote the ensemble's P&L onto them
(744,489¢), and 26 more went UNMATCHED once the sweep had closed those rows.

Driven for real: the REAL ``LiveTrader._settle_expired`` on a REAL ``PnLTracker``, the
REAL ``SettlementBus`` and the REAL ``AlphaEventLedger`` on a real database.

SAFETY: writes only rows under fresh model_ids in a LOCAL ``*_test`` database with no live
crypto ledger, and deletes them after. Anything else is skipped.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy

pytestmark = pytest.mark.integration

OLDER = datetime(2026, 9, 22, 14, 0, tzinfo=UTC)
NEWER = datetime(2026, 9, 22, 15, 0, tzinfo=UTC)


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase

        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — any failure means "no database here"
        pytest.skip(f"devdb unavailable: {exc}")
    config = inst.config
    host, name = str(getattr(config, "host", "")).lower(), str(getattr(config, "dbname", ""))
    if host not in {"localhost", "127.0.0.1", "::1"} or not name.endswith("_test"):
        pytest.skip(f"refusing to write to {host}/{name}: needs a LOCAL *_test database")
    live_crypto = inst.fetch_one(
        "SELECT count(*) FROM alpha_event_ledger "
        "WHERE domain = 'crypto' AND NOT COALESCE(is_backtest, FALSE)"
    )[0]
    if live_crypto:
        pytest.skip(f"{name} holds {live_crypto} live crypto row(s): not a disposable ledger")
    return inst


@pytest.fixture
def models(db):
    """Two fresh registry models: this book's own, and another book's."""
    tag = uuid.uuid4().hex[:8]
    own, other = f"scope_own_{tag}", f"scope_other_{tag}"
    for mid in (own, other):
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'weather', 1, '/tmp/identity-scope', 'experimental')",
            (mid,),
        )
    try:
        yield own, other
    finally:
        for mid in (own, other):
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (mid,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))


def _contract() -> str:
    return f"KXHIGHDEN-26SEP23-B{uuid.uuid4().int % 10**6}.5"


def _open_row(db, model_id: str, cid: str, predicted_at: datetime) -> str:
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "strategy, contract_id, predicted_prob, predicted_at) "
        "VALUES (%s, %s, 1, 'weather', 'directional', %s, 0.6, %s)",
        (pid, model_id, cid, predicted_at),
    )
    return pid


def _raw(db, pid: str) -> str:
    """The WHOLE row as text: "untouched" means byte-identical."""
    return db.fetch_one(
        "SELECT row_to_json(t)::text FROM alpha_event_ledger t WHERE prediction_id = %s",
        (pid,),
    )[0]


def _gross(db, pid: str) -> Any:
    return db.fetch_one(
        "SELECT gross_pnl_cents FROM alpha_event_ledger WHERE prediction_id = %s", (pid,)
    )[0]


class _Recorder:
    def __init__(self) -> None:
        self.events: list[SettlementEvent] = []

    def on_settlement(self, event: SettlementEvent) -> None:
        self.events.append(event)


def _settle(
    db, cid: str, tmp_path: Path, monkeypatch, *, tournament: str = "", production: str = ""
) -> tuple[AlphaEventLedger, SettlementEvent]:
    """One REAL ``_settle_expired`` pass over a held BUY YES 36 @9c that settles NO, with
    the signal registry EMPTY (a lost registry, or a book that never minted)."""
    monkeypatch.chdir(tmp_path)  # the settle path appends to relative log paths
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    tracker = PnLTracker(initial_equity_cents=100_000_000)
    tracker.record_fill(cid, Side.YES, 9, 36)
    trader = LiveTrader(
        config=LiveTraderConfig(
            mode="paper",
            contract_ids=[cid],
            poll_interval_seconds=0.01,
            tournament_model_id=tournament,
            production_model_id=production,
        ),
        client=type("PaperMarketClient", (), {})(),
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk_manager,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=tracker,
    )
    ledger = AlphaEventLedger(db=db)
    recorder = _Recorder()
    bus = SettlementBus()
    bus.subscribe(ledger)  # type: ignore[arg-type]
    bus.subscribe(recorder)  # type: ignore[arg-type]
    trader._settlement_bus = bus
    trader._alpha_ledger = AlphaEventLedger(db=db)  # the recovery read
    trader._contract_settler = lambda ids: [(cid, False)]
    assert cid not in trader._signal_registry
    trader._settle_expired()
    assert tracker.open_position_ids == set(), "the position did not settle"
    assert len(recorder.events) == 1
    return ledger, recorder.events[0]


# ── RED on main ──────────────────────────────────────────────────────────────────


def test_a_book_with_no_identity_never_borrows_another_books_open_row(
    db, models, tmp_path, monkeypatch
):
    """The #2357 case: the ensemble book (no [tournament] id, model_dir a path) settles a
    contract another book holds an OPEN row on. RED on main: it recovered that row's
    identity and wrote its own P&L onto it. Now nothing is recovered, the other book's
    row is untouched, and the settle is counted as by design, not as a miss."""
    _own, other = models
    cid = _contract()
    theirs = _open_row(db, other, cid, NEWER)
    before = _raw(db, theirs)
    ledger, event = _settle(db, cid, tmp_path, monkeypatch)
    assert _raw(db, theirs) == before
    assert event.prediction_id is None and event.model_id is None
    assert ledger.unmatched_no_identity == 1
    assert ledger.unmatched_settlements == 0


def test_a_book_recovers_its_own_row_not_a_newer_row_of_another_model(
    db, models, tmp_path, monkeypatch
):
    """RED on main: recovery took the NEWEST open row of any model, here the other
    book's, so this book's P&L landed on it and its own row stayed open."""
    own, other = models
    cid = _contract()
    mine = _open_row(db, own, cid, OLDER)
    theirs = _open_row(db, other, cid, NEWER)
    before = _raw(db, theirs)
    _ledger, event = _settle(db, cid, tmp_path, monkeypatch, tournament=own)
    assert event.prediction_id == mine and event.model_id == own
    assert _gross(db, mine) == -324
    assert _raw(db, theirs) == before


def test_a_book_that_lost_its_identity_is_a_genuine_miss_not_by_design(
    db, models, tmp_path, monkeypatch
):
    """RED on main (no stamp, no category). A book WITH an identity whose registry entry
    is gone and whose row is no longer open stamps its own model_id, so the ledger counts
    a genuine miss, never the by-design bucket."""
    own, _other = models
    cid = _contract()
    ledger, event = _settle(db, cid, tmp_path, monkeypatch, tournament=own)
    assert event.model_id == own and event.prediction_id is None
    assert ledger.unmatched_settlements == 1
    assert ledger.unmatched_no_identity == 0


# ── CONTROLS: pass before and after ──────────────────────────────────────────────


@pytest.mark.parametrize("shape", ["tournament", "production"])
def test_control_crash_recovery_still_finds_the_books_own_open_row(
    db, models, tmp_path, monkeypatch, shape
):
    """paper-weather's shape ([tournament] model_id) and the sports/economics shape
    (model_dir="@production" → production_model_id): a lost registry still recovers the
    book's own open row, and the P&L lands on it."""
    own, _other = models
    cid = _contract()
    mine = _open_row(db, own, cid, OLDER)
    kwargs = {"tournament": own} if shape == "tournament" else {"production": own}
    _ledger, event = _settle(db, cid, tmp_path, monkeypatch, **kwargs)
    assert event.prediction_id == mine and event.model_version == 1
    assert _gross(db, mine) == -324


@pytest.mark.parametrize("theirs_at", [OLDER, NEWER], ids=["theirs-older", "theirs-newer"])
def test_a_cohort_book_finds_only_its_own(db, models, tmp_path, monkeypatch, theirs_at):
    """A cohort book (its own tournament id) beside another model's open row on the same
    contract, in BOTH orders: it recovers its own row, and the other stays untouched.
    theirs-older passes on main too; theirs-newer is red on main (the unscoped lookup took
    the newest row of any model)."""
    own, other = models
    cid = _contract()
    theirs = _open_row(db, other, cid, theirs_at)
    mine = _open_row(db, own, cid, NEWER if theirs_at == OLDER else OLDER)
    before = _raw(db, theirs)
    _ledger, event = _settle(db, cid, tmp_path, monkeypatch, tournament=own)
    assert event.prediction_id == mine
    assert _gross(db, mine) == -324
    assert _raw(db, theirs) == before


def test_recovery_takes_the_newest_open_row_of_the_books_own_model(
    db, models, tmp_path, monkeypatch
):
    """Two OPEN rows of the SAME model on one contract (a re-opened contract): recovery
    returns the NEWEST (`ORDER BY predicted_at DESC`), and the older one stays open."""
    own, _other = models
    cid = _contract()
    older = _open_row(db, own, cid, OLDER)
    newer = _open_row(db, own, cid, NEWER)
    before = _raw(db, older)
    _ledger, event = _settle(db, cid, tmp_path, monkeypatch, tournament=own)
    assert event.prediction_id == newer
    assert _gross(db, newer) == -324
    assert _raw(db, older) == before
