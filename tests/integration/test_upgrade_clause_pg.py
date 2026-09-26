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

from sibyl.learning.alpha_event_ledger import FORECAST_SETTLE_REASONS, AlphaEventLedger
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
    cid = f"KXHIGHDEN-26SEP23-B{uuid.uuid4().int % 10**6}.5"
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "strategy, contract_id, predicted_prob, predicted_at) "
        "VALUES (%s, %s, 1, %s, 'directional', %s, 0.6, %s)",
        (pid, model_id, domain, cid, PREDICTED_AT),
    )
    return pid, cid


def _state(db, pid: str) -> dict[str, Any]:
    row = db.fetch_one(
        "SELECT settle_reason, gross_pnl_cents, realized_pnl_cents, cost_cents, settled_at, "
        "realized_value FROM alpha_event_ledger WHERE prediction_id = %s",
        (pid,),
    )
    keys = ("settle_reason", "gross", "realized", "cost", "settled_at", "realized_value")
    return dict(zip(keys, row, strict=True))


def _raw(db, pid: str) -> str:
    """The WHOLE row, every column, as text: "unchanged" means byte-identical."""
    return db.fetch_one(
        "SELECT row_to_json(t)::text FROM alpha_event_ledger t WHERE prediction_id = %s",
        (pid,),
    )[0]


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
    pid: str | None,
    model_id: str,
    cid: str,
    *,
    pnl: int = -324,
    at: datetime = POSITION_AT,
    realized_value: float | None = None,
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
        realized_value=realized_value,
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
    """RED on main. A settle that NAMES a reason writes it: after #2349 the weather
    settler's `venue_determination`."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "venue_determination")
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid, model_id, cid), settle_reason=position_reason
    )
    assert _state(db, pid)["settle_reason"] == position_reason


@pytest.mark.parametrize("by_pid", [True, False], ids=["prediction_id", "natural_key"])
@pytest.mark.parametrize("sweep_reason", INHERITED)
def test_a_reasonless_upgrade_keeps_the_venue_label(db, model_id, sweep_reason, by_pid):
    """RED on main (round 1, C1). A position settle that names no reason (every settler but
    weather's) still settles on the venue's verdict the sweep copied. Writing NULL over the
    label would make the determination-agreement check read a venue copy as a verdict we
    DERIVED. Both UPDATEs share the SET clause; both are driven (round 2, T5)."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, sweep_reason)
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid if by_pid else None, model_id, cid)
    )
    after = _state(db, pid)
    assert after["gross"] == -324
    assert after["settle_reason"] == sweep_reason


@pytest.mark.parametrize("by_pid", [True, False], ids=["prediction_id", "natural_key"])
@pytest.mark.parametrize("sweep_reason", ["forecast", "venue_determination"])
def test_a_scalarless_upgrade_keeps_the_scalar_the_sweep_recorded(
    db, model_id, sweep_reason, by_pid
):
    """RED on main (round 1, C1b). The sweep records the observed scalar; a position event
    carries none, and must not erase it. Both UPDATE paths (round 2, T5)."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, sweep_reason)
    assert _state(db, pid)["realized_value"] == 79.0
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid if by_pid else None, model_id, cid),
        settle_reason="venue_determination",
    )
    after = _state(db, pid)
    assert after["gross"] == -324
    assert after["realized_value"] == 79.0


@pytest.mark.parametrize("sweep_reason", ["forecast", "venue_determination"])
@pytest.mark.parametrize("reason", sorted(FORECAST_SETTLE_REASONS))
def test_an_observe_only_settle_never_upgrades(db, model_id, reason, sweep_reason):
    """No position, no upgrade (round 1, C2): a 'forecast' or 'reconciler_*' settle may only
    settle an OPEN row. RED on main for a 'reconciler_*' settle over a 'forecast' row (main
    treated every reason but 'forecast' as a position), and on round 0 over both rows. No
    caller passes a reconciler reason to `mark_settled` today (the reconciler writes through
    the sweep writer), so this is defense-in-depth; 'forecast' is a control."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, sweep_reason)
    before = _raw(db, pid)
    assert (
        AlphaEventLedger(db=db).mark_settled(
            _position_event(pid, model_id, cid, pnl=0), settle_reason=reason
        )
        is False
    )
    assert _raw(db, pid) == before


# ── CONTROLS: pass before and after ──────────────────────────────────────────────


@pytest.mark.parametrize("sweep_reason", ["forecast", *INHERITED])
def test_control_the_sweep_writes_zero_gross_and_null_cost(db, model_id, sweep_reason):
    """The upgrade fragment's premise (round 2, T6): the sweep writes gross 0, NOT NULL, and
    cost NULL. `gross_pnl_cents = 0` is NULL, not true, on a NULL gross, so a sweep that
    wrote NULL would make every sweep-settled row un-upgradeable. Measured on gmk
    2026-09-26 10:42:45Z: 0 NULL-gross rows among forecast/venue-settled rows."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, sweep_reason)
    after = _state(db, pid)
    assert after["gross"] == 0
    assert after["realized"] == 0
    assert after["cost"] is None
    assert after["settle_reason"] == sweep_reason
    assert after["settled_at"] == SWEPT_AT


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_control_a_forecast_row_still_upgrades_as_today(db, model_id, domain):
    """And, reasonless, writes NULL over 'forecast' as today (round 1, C1): 'forecast' means
    "never traded, no fee", and measurement_health's cost cohort excludes it, so an
    EXECUTED row must not keep it."""
    pid, cid = _open_row(db, model_id, domain=domain)
    _sweep(db, model_id, cid, "forecast")
    AlphaEventLedger(db=db).on_settlement(_position_event(pid, model_id, cid))
    after = _state(db, pid)
    assert after["realized"] == -324
    assert after["settle_reason"] is None


def test_control_a_position_settle_with_a_scalar_writes_its_own(db, model_id):
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "forecast")
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid, model_id, cid, realized_value=81.0),
        settle_reason="venue_determination",
    )
    assert _state(db, pid)["realized_value"] == 81.0


@pytest.mark.parametrize("first_gross", [-324, 900], ids=["loss", "win"])
@pytest.mark.parametrize("first_reason", [None, "venue_determination"], ids=["null", "venue"])
def test_control_a_row_a_position_already_settled_is_not_re_upgraded(
    db, model_id, first_reason, first_gross
):
    """A second book's position settle never overwrites the first book's executed P&L.
    After #2349 the first settle writes `venue_determination`, a reason the clause admits,
    so the ZERO-GROSS guard is the only thing stopping the second book: pinned for a loss
    AND a win (a `>= 0` or `<= 0` guard lets one of them through)."""
    pid, cid = _open_row(db, model_id)
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid, model_id, cid, pnl=first_gross), settle_reason=first_reason
    )
    assert _state(db, pid)["gross"] == first_gross
    assert _state(db, pid)["settle_reason"] == first_reason
    # A scalarless settle of an OPEN row leaves the scalar NULL: the COALESCE falls back to
    # the row's own value, never to a literal (round 2, T4).
    assert _state(db, pid)["realized_value"] is None
    before = _raw(db, pid)
    second = _position_event(
        pid, model_id, cid, pnl=17, at=datetime(2026, 9, 24, 15, 0, tzinfo=UTC)
    )
    assert (
        AlphaEventLedger(db=db).mark_settled(second, settle_reason="venue_determination") is False
    )
    assert _raw(db, pid) == before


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


@pytest.mark.parametrize("backfill_reason", ["reconciler_api", "reconciler_cache"])
def test_control_a_reconciler_backfilled_row_is_not_upgraded(db, model_id, backfill_reason):
    """`reconciler_*` rows are observe-only too, but were never upgradeable: unchanged."""
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, backfill_reason)
    before = _raw(db, pid)
    AlphaEventLedger(db=db).on_settlement(_position_event(pid, model_id, cid))
    assert _raw(db, pid) == before


@pytest.mark.parametrize("by_pid", [True, False], ids=["prediction_id", "natural_key"])
def test_control_an_upgrade_touches_only_its_own_row(db, model_id, by_pid):
    """The open clause's outer parentheses are load-bearing: `... AND settled_at IS NULL OR
    <fragment>` would UPDATE every sweep-settled row in the table. One bystander per
    upgradeable reason, other contracts of the same model, stays byte-identical. (The
    upgraded row is a 'forecast' one, so this passes on main too.)"""
    bystanders = []
    for reason in ("forecast", *INHERITED):
        bpid, bcid = _open_row(db, model_id)
        _sweep(db, model_id, bcid, reason)
        bystanders.append(bpid)
    before = {b: _raw(db, b) for b in bystanders}
    pid, cid = _open_row(db, model_id)
    _sweep(db, model_id, cid, "forecast")
    assert AlphaEventLedger(db=db).mark_settled(
        _position_event(pid if by_pid else None, model_id, cid),
        settle_reason="venue_determination",
    )
    assert _state(db, pid)["gross"] == -324
    assert {b: _raw(db, b) for b in bystanders} == before
