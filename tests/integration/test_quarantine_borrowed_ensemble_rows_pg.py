"""Real Postgres for scripts/quarantine_borrowed_ensemble_rows.py (#2357 part (c)).

The unit fakes match SQL by string; only a server shows that the `ANY(%s)` array binding,
the fingerprinted UPDATE and the rollback do what they say. The script's `run()` is driven
with its evidence built from rows written here, under a fresh model_id.

SAFETY: a LOCAL `*_test` database with no live crypto ledger, fresh model_ids, cleanup after.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "quarantine_borrowed_ensemble_rows.py"
REASON = "#2357 test: borrowed"


def _mod() -> Any:
    name = "quarantine_borrowed_ensemble_rows_pg"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


M = _mod()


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
def model(db):
    mid = f"quarantine_integ_{uuid.uuid4().hex[:8]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/tmp/quarantine-integ', 'experimental')",
        (mid,),
    )
    try:
        yield mid
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (mid,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))


@pytest.fixture
def other_model(db, model):
    """A second registered model a row can move to (alpha_event_ledger.model_id is a FK).
    Depends on `model` so its teardown runs FIRST: a moved row is deleted with this model."""
    mid = f"quarantine_integ_other_{uuid.uuid4().hex[:8]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/tmp/quarantine-integ', 'experimental')",
        (mid,),
    )
    try:
        yield mid
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (mid,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))


def _settled_row(
    db, model: str, cid: str, gross: int, *, predicted_at: datetime | None = None
) -> str:
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "strategy, contract_id, predicted_prob, predicted_at, settled_at, outcome, "
        "gross_pnl_cents, realized_pnl_cents) "
        "VALUES (%s, %s, 1, 'weather', 'weather_baseline', %s, 0.4, %s, %s, FALSE, %s, %s)",
        (
            pid,
            model,
            cid,
            predicted_at or datetime(2026, 9, 20, 14, 0, tzinfo=UTC),
            datetime(2026, 9, 21, 5, 2, 51, tzinfo=UTC),
            gross,
            gross,
        ),
    )
    return pid


def _raw(db, pid: str) -> str:
    return db.fetch_one(
        "SELECT row_to_json(t)::text FROM alpha_event_ledger t WHERE prediction_id = %s", (pid,)
    )[0]


def _quar(db, pid: str) -> tuple[Any, Any]:
    return db.fetch_one(
        "SELECT quarantined, quarantine_reason FROM alpha_event_ledger WHERE prediction_id = %s",
        (pid,),
    )


def _cid() -> str:
    return f"KXHIGHNY-26SEP20-B{uuid.uuid4().int % 10**6}.5"


def _setup(db, model):
    """Three borrowed rows (the evidence) and a bystander on one of their contracts."""
    rows = [(_cid(), g) for g in (247956, -20216, 644)]
    evidence = tuple((_settled_row(db, model, c, g), c, g) for c, g in rows)
    # Paper-weather's own position row on the same contract: a different prediction, so a
    # different predicted_at (the natural key is (model, version, contract, predicted_at)).
    bystander = _settled_row(
        db, model, rows[0][0], 3050, predicted_at=datetime(2026, 9, 20, 15, 0, tzinfo=UTC)
    )
    return evidence, bystander


def _run(db, model, evidence, *, apply: bool) -> int:
    return M.run(
        db, apply=apply, evidence=evidence, domain="weather", model_id=model, reason=REASON
    )


def test_dry_run_writes_nothing(db, model):
    evidence, bystander = _setup(db, model)
    before = {p: _raw(db, p) for p, _c, _g in evidence} | {bystander: _raw(db, bystander)}
    assert _run(db, model, evidence, apply=False) == 0
    assert {p: _raw(db, p) for p in before} == before


def test_apply_quarantines_exactly_the_evidence_and_is_idempotent(db, model):
    evidence, bystander = _setup(db, model)
    before_bystander = _raw(db, bystander)
    assert _run(db, model, evidence, apply=True) == 0
    for pid, _c, _g in evidence:
        assert _quar(db, pid) == (True, REASON)
    assert _raw(db, bystander) == before_bystander
    # Re-run: every row is already quarantined with this reason; nothing is rewritten.
    snap = {p: _raw(db, p) for p, _c, _g in evidence}
    assert _run(db, model, evidence, apply=True) == 0
    assert {p: _raw(db, p) for p in snap} == snap


def test_a_moved_fingerprint_refuses_and_writes_nothing(db, model):
    evidence, _bystander = _setup(db, model)
    stale = (*evidence[:2], (evidence[2][0], evidence[2][1], evidence[2][2] + 1))
    before = {p: _raw(db, p) for p, _c, _g in evidence}
    assert _run(db, model, stale, apply=True) == 1
    assert {p: _raw(db, p) for p in before} == before


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("gross_pnl_cents", 1),
        ("contract_id", "KXHIGHNY-26SEP20-MOVED"),
        ("domain", "nfl"),
        ("model_id", "<other_model>"),
        ("quarantined", True),
    ],
)
def test_a_row_that_moves_between_check_and_write_rolls_back_the_whole_apply(
    db, model, other_model, monkeypatch, column, value
):
    """The UPDATE re-asserts every fingerprint predicate. If a row moves after the plan was
    made (simulated: the column is changed right after planning), its UPDATE touches 0
    rows, the run raises, and the rows it already quarantined IN THE SAME TRANSACTION roll
    back. One case per predicate, so dropping any one of them from the WHERE is caught."""
    evidence, _bystander = _setup(db, model)
    last = evidence[-1][0]
    real_plan = M.plan
    if value == "<other_model>":
        value = other_model

    def _plan_then_move(rows, ev, **kw):
        p = real_plan(rows, ev, **kw)
        db.execute(
            f"UPDATE alpha_event_ledger SET {column} = %s WHERE prediction_id = %s",
            (value, last),
        )
        return p

    monkeypatch.setattr(M, "plan", _plan_then_move)
    before = {p: _raw(db, p) for p, _c, _g in evidence[:-1]}
    with pytest.raises(RuntimeError, match="touched 0 rows"):
        _run(db, model, evidence, apply=True)
    assert {p: _raw(db, p) for p in before} == before


def test_another_quarantine_is_never_overwritten(db, model):
    evidence, _bystander = _setup(db, model)
    pid0 = evidence[0][0]
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s",
        ("#2325: someone else's", pid0),
    )
    assert _run(db, model, evidence, apply=True) == 0
    assert _quar(db, pid0) == (True, "#2325: someone else's")
    for pid, _c, _g in evidence[1:]:
        assert _quar(db, pid) == (True, REASON)
