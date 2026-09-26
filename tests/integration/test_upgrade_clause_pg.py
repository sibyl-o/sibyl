"""Real Postgres for the position-settle UPGRADE clause (#2353).

A genuine position settle may UPGRADE a row the settle sweep already settled
observe-only (gross 0, cost NULL), so executed P&L is never blocked by first-writer-
wins. The clause admitted only ``settle_reason = 'forecast'``. Since #2313 the weather
sweep settles as ``venue_determination`` / ``venue_determined_unfinalized`` instead, so a
position that settled after another book's sweep matched NO row and was dropped as
UNMATCHED: 7 of 7 ensemble position settles on gmk since 09-24 (#2349 phase 1).

The clause is SQL, so its semantics are pinned here, on a real database, through the
REAL ``AlphaEventLedger`` (the unit FakeDb only mirrors it).

SAFETY: writes only rows under a fresh ``model_id`` in a LOCAL ``*_test`` database with
no live crypto ledger, and deletes them after. Anything else is skipped.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.settlement_bus import SettlementEvent

pytestmark = pytest.mark.integration

PREDICTED_AT = datetime(2026, 9, 22, 14, 0, tzinfo=UTC)
SWEPT_AT = datetime(2026, 9, 24, 13, 54, tzinfo=UTC)
POSITION_AT = datetime(2026, 9, 24, 13, 59, tzinfo=UTC)
INHERITED = ["venue_determination", "venue_determined_unfinalized"]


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
def model_id(db):
    mid = f"upgrade_integ_{uuid.uuid4().hex[:8]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/tmp/upgrade-integ', 'candidate')",
        (mid,),
    )
    try:
        yield mid
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (mid,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))


def _open_row(db, model_id: str, *, domain: str = "weather") -> tuple[str, str]:
    """One OPEN ledger row, as the recorder writes it. Returns (prediction_id, contract)."""
    pid = str(uuid.uuid4())
    cid = f"KXHIGHDEN-26SEP23-B{uuid.uuid4().int % 90}.5"
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "strategy, contract_id, predicted_prob, predicted_at) "
        "VALUES (%s, %s, 1, %s, 'directional', %s, 0.6, %s)",
        (pid, model_id, domain, cid, PREDICTED_AT),
    )
    return pid, cid


def _state(db, pid: str) -> dict[str, Any]:
    row = db.fetch_one(
        "SELECT settle_reason, gross_pnl_cents, realized_pnl_cents, cost_cents, settled_at "
        "FROM alpha_event_ledger WHERE prediction_id = %s",
        (pid,),
    )
    keys = ("settle_reason", "gross", "realized", "cost", "settled_at")
    return dict(zip(keys, row, strict=True))


def _sweep(db, model_id: str, cid: str, reason: str) -> None:
    """The REAL sweep writer: observe-only, gross 0, cost NULL."""
    n = AlphaEventLedger(db=db).mark_settled_forecasts(
        contract_id=cid,
        model_id=model_id,
        model_version=1,
        outcome=False,
        realized_value=79.0,
        settled_at=SWEPT_AT,
        settle_reason=reason,
    )
    assert n == 1


def _position_event(
    pid: str | None, model_id: str, cid: str, *, pnl: int = -324, at: datetime = POSITION_AT
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=cid,
        predicted_prob=0.6,
        outcome=False,
        realized_pnl_cents=pnl,
        side="yes",
        domain="weather",
        settled_at=at,
        prediction_id=pid,
        model_id=model_id,
        model_version=1,
        opened_at=PREDICTED_AT,
    )


@pytest.mark.parametrize("sweep_reason", INHERITED)
def test_a_position_settle_upgrades_a_row_the_sweep_settled_from_the_venue(
    db, model_id, sweep_reason
):
    """RED on main: the clause admitted only 'forecast', so the executed P&L of a position
    that settled after the weather sweep matched no row and was dropped (UNMATCHED)."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, sweep_reason)
    AlphaEventLedger(db=db).on_settlement(_position_event(pid, model_id, cid))
    after = _state(db, pid)
    assert after["gross"] == -324 and after["realized"] == -324
    assert after["settled_at"] == POSITION_AT


def test_the_natural_key_path_upgrades_it_too(db, model_id):
    """RED on main. A position whose signal lost its prediction_id (an ungraceful restart)
    matches on (model_id, model_version, contract, predicted_at): the same clause."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "venue_determination")
    AlphaEventLedger(db=db).on_settlement(_position_event(None, model_id, cid))
    assert _state(db, pid)["realized"] == -324


@pytest.mark.parametrize("position_reason", ["venue_determination", "expiry"])
def test_the_upgraded_row_takes_the_position_settles_reason(db, model_id, position_reason):
    """RED on main. The row's reason becomes the POSITION settle's: after #2349 that is the
    weather settler's `venue_determination`. (Before #2349 the position path names no
    reason, so an upgrade would write NULL: this PR merges after #2349.)"""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "venue_determination")
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid, model_id, cid), settle_reason=position_reason
    )
    assert _state(db, pid)["settle_reason"] == position_reason


# ── CONTROLS: pass before and after ──────────────────────────────────────────────


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_control_a_forecast_row_still_upgrades_as_today(db, model_id, domain):
    pid, cid = _open_row(db, model_id, domain=domain)
    _sweep(db, model_id, cid, "forecast")
    AlphaEventLedger(db=db).on_settlement(_position_event(pid, model_id, cid))
    assert _state(db, pid)["realized"] == -324


@pytest.mark.parametrize("first_reason", [None, "venue_determination"], ids=["null", "venue"])
def test_control_a_row_a_position_already_settled_is_not_re_upgraded(db, model_id, first_reason):
    """A second book's position settle never overwrites the first book's executed P&L.
    After #2349 the first settle writes `venue_determination`, a reason the clause admits,
    so the ZERO-GROSS guard is the only thing stopping the second book: pinned both ways."""
    pid, cid = _open_row(db, model_id)
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid, model_id, cid), settle_reason=first_reason
    )
    assert _state(db, pid)["gross"] == -324
    assert _state(db, pid)["settle_reason"] == first_reason
    second = _position_event(
        pid, model_id, cid, pnl=900, at=datetime(2026, 9, 24, 15, 0, tzinfo=UTC)
    )
    assert (
        AlphaEventLedger(db=db).mark_settled(second, settle_reason="venue_determination") is False
    )
    assert _state(db, pid)["gross"] == -324


def test_control_a_row_that_carries_a_cost_is_not_upgraded(db, model_id):
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "venue_determination")
    db.execute("UPDATE alpha_event_ledger SET cost_cents = 7 WHERE prediction_id = %s", (pid,))
    assert (
        AlphaEventLedger(db=db).mark_settled(
            _position_event(pid, model_id, cid), settle_reason="venue_determination"
        )
        is False
    )
    assert _state(db, pid)["gross"] == 0


def test_control_a_reconciler_backfilled_row_is_not_upgraded(db, model_id):
    """`reconciler_*` rows are observe-only too, but were never upgradeable: unchanged."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "reconciler_api")
    AlphaEventLedger(db=db).on_settlement(_position_event(pid, model_id, cid))
    assert _state(db, pid)["gross"] == 0


def test_control_a_forecast_flavoured_settle_never_upgrades(db, model_id):
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "venue_determination")
    assert (
        AlphaEventLedger(db=db).mark_settled(
            _position_event(pid, model_id, cid, pnl=0), settle_reason="forecast"
        )
        is False
    )
    assert _state(db, pid)["settle_reason"] == "venue_determination"
