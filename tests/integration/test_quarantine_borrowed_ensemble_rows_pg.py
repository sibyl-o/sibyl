"""Real Postgres for scripts/quarantine_borrowed_ensemble_rows.py (#2357 part (c)).

The unit fakes match SQL by string; only a server shows what the `ANY(%s)` binding, the
`FOR UPDATE` re-plan, the fingerprinted UPDATE and the rollback actually do. The script's
`run()` is driven with evidence built from rows written here, under a fresh model_id.

SAFETY: a LOCAL `*_test` database with no live crypto ledger, fresh model_ids, cleanup after.
Every move a test makes happens BEFORE the script's transaction (a move during it would wait
on the FOR UPDATE lock).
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
FOREIGN = "#2325: someone else's"
FLAGS = ("quarantined", "quarantine_reason")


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


def _registry_row(db, mid: str) -> None:
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/tmp/quarantine-integ', 'experimental')",
        (mid,),
    )


def _drop(db, mid: str) -> None:
    db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (mid,))
    db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))


@pytest.fixture
def model(db):
    mid = f"quarantine_integ_{uuid.uuid4().hex[:8]}"
    _registry_row(db, mid)
    try:
        yield mid
    finally:
        _drop(db, mid)


@pytest.fixture
def other_model(db, model):
    """A second registered model a row can move to (alpha_event_ledger.model_id is a FK).
    Depends on `model` so its teardown runs FIRST: a moved row is deleted with this model."""
    mid = f"quarantine_integ_other_{uuid.uuid4().hex[:8]}"
    _registry_row(db, mid)
    try:
        yield mid
    finally:
        _drop(db, mid)


def _row(db, model: str, cid: str, gross: int, *, hour: int) -> str:
    """A fully populated settled row whose realized differs from its gross (a cost), so a
    write that touches ANY column besides the two flags shows up in the full-row diff."""
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "strategy, contract_id, predicted_prob, predicted_at, settled_at, outcome, "
        "settled_price_cents, gross_pnl_cents, cost_cents, realized_pnl_cents, "
        "settle_reason, realized_value) "
        "VALUES (%s, %s, 1, 'weather', 'weather_baseline', %s, 0.4, %s, %s, FALSE, 0, "
        "%s, 88, %s, 'venue_determination', 71.5)",
        (
            pid,
            model,
            cid,
            datetime(2026, 9, 20, hour, 0, tzinfo=UTC),
            datetime(2026, 9, 21, 5, 2, 51, tzinfo=UTC),
            gross,
            gross - 88,
        ),
    )
    return pid


def _cid() -> str:
    return f"KXHIGHNY-26SEP20-B{uuid.uuid4().int % 10**6}.5"


def _setup(db, model):
    """Three borrowed rows (the evidence); a bystander on evidence[0]'s contract; and a TWIN
    sharing evidence[0]'s contract, domain, model AND gross, differing only in prediction_id
    and predicted_at, so the UPDATE's prediction_id predicate is the only thing between it
    and a write."""
    rows = [(_cid(), g) for g in (247956, -20216, 644)]
    evidence = tuple((_row(db, model, c, g, hour=14), c, g) for c, g in rows)
    bystander = _row(db, model, rows[0][0], 3050, hour=15)
    twin = _row(db, model, rows[0][0], rows[0][1], hour=16)
    return evidence, bystander, twin


def _json(db, pid: str) -> dict[str, Any]:
    import json

    return json.loads(
        db.fetch_one(
            "SELECT row_to_json(t)::text FROM alpha_event_ledger t WHERE prediction_id = %s",
            (pid,),
        )[0]
    )


def _strip(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k not in FLAGS}


def _quar(db, pid: str) -> tuple[Any, Any]:
    return db.fetch_one(
        "SELECT quarantined, quarantine_reason FROM alpha_event_ledger WHERE prediction_id = %s",
        (pid,),
    )


def _xmin(db, pid: str) -> str:
    return db.fetch_one(
        "SELECT xmin::text FROM alpha_event_ledger WHERE prediction_id = %s", (pid,)
    )[0]


def _run(db, model, evidence, *, apply: bool) -> int:
    return M.run(
        db, apply=apply, evidence=evidence, domain="weather", model_id=model, reason=REASON
    )


def _snapshot(db, pids):
    return {p: _json(db, p) for p in pids}


def test_dry_run_writes_nothing(db, model):
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence] + [bystander, twin]
    before = _snapshot(db, pids)
    assert _run(db, model, evidence, apply=False) == 0
    assert _snapshot(db, pids) == before


def test_apply_changes_only_the_two_flags_and_only_on_the_evidence(db, model):
    """T1 + T2: every evidence row is unchanged but for the two flag columns (a fixture
    where realized != gross, so `realized = gross` cannot hide); the bystander and the TWIN
    are byte-identical."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    before = _snapshot(db, [*pids, bystander, twin])
    assert _run(db, model, evidence, apply=True) == 0
    for pid in pids:
        after = _json(db, pid)
        assert _strip(after) == _strip(before[pid])
        assert (after["quarantined"], after["quarantine_reason"]) == (True, REASON)
    assert _json(db, bystander) == before[bystander]
    assert _json(db, twin) == before[twin]


def test_a_rerun_rewrites_nothing(db, model):
    """Idempotent, checked by xmin: the second apply issues no UPDATE at all."""
    evidence, _bystander, _twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    assert _run(db, model, evidence, apply=True) == 0
    xmins = {p: _xmin(db, p) for p in pids}
    snap = _snapshot(db, pids)
    assert _run(db, model, evidence, apply=True) == 0
    assert {p: _xmin(db, p) for p in pids} == xmins
    assert _snapshot(db, pids) == snap


def test_a_moved_fingerprint_refuses_and_writes_nothing(db, model):
    evidence, bystander, twin = _setup(db, model)
    stale = (*evidence[:2], (evidence[2][0], evidence[2][1], evidence[2][2] + 1))
    pids = [p for p, _c, _g in evidence] + [bystander, twin]
    before = _snapshot(db, pids)
    assert _run(db, model, stale, apply=True) == 1
    assert _snapshot(db, pids) == before


@pytest.mark.parametrize("pos", [0, 1, 2], ids=["first", "middle", "last"])
def test_a_row_that_moves_after_the_report_refuses_at_write_time(db, model, monkeypatch, pos):
    """K2: the report is clean, then one row's gross moves before the write. The locked
    re-plan refuses before the first UPDATE: nothing written, at any position. At `first`,
    the twin still holds the OLD fingerprint and must stay untouched."""
    evidence, bystander, twin = _setup(db, model)
    target = evidence[pos][0]
    real_plan = M.plan
    calls = {"n": 0}

    def _plan_then_move_once(rows, ev, **kw):
        p = real_plan(rows, ev, **kw)
        calls["n"] += 1
        if calls["n"] == 1:  # after the REPORT's plan, before the write transaction
            db.execute(
                "UPDATE alpha_event_ledger SET gross_pnl_cents = gross_pnl_cents + 1 "
                "WHERE prediction_id = %s",
                (target,),
            )
        return p

    monkeypatch.setattr(M, "plan", _plan_then_move_once)
    others = [p for p, _c, _g in evidence if p != target] + [bystander, twin]
    before = _snapshot(db, others)
    with pytest.raises(RuntimeError, match="refused at write time"):
        _run(db, model, evidence, apply=True)
    assert calls["n"] == 2
    assert _snapshot(db, others) == before
    assert _quar(db, target) == (False, None)


@pytest.mark.parametrize(
    ("column", "value", "pos"),
    [
        ("gross_pnl_cents", 1, 0),
        ("gross_pnl_cents", 1, 1),
        ("gross_pnl_cents", 1, 2),
        ("contract_id", "KXHIGHNY-26SEP20-MOVED", 2),
        ("domain", "nfl", 2),
        ("model_id", "<other_model>", 2),
        ("quarantined", True, 2),
        ("quarantine_reason", FOREIGN, 2),
    ],
    ids=[
        "gross-first",
        "gross-middle",
        "gross-last",
        "contract",
        "domain",
        "model",
        "flag",
        "reason",
    ],
)
def test_the_update_itself_re_asserts_each_predicate_and_rolls_back(
    db, model, other_model, monkeypatch, column, value, pos
):
    """The last line of defence, isolated from plan(): a planner BUG that says "quarantine
    every evidence row" whatever the database holds. One row carries a changed column; its
    UPDATE must touch 0 rows, the run raises, and the rows written before it IN THE SAME
    TRANSACTION roll back. One case per UPDATE predicate, and the failing row at every
    position."""
    evidence, bystander, twin = _setup(db, model)
    target = evidence[pos][0]
    if value == "<other_model>":
        value = other_model
    db.execute(
        f"UPDATE alpha_event_ledger SET {column} = %s WHERE prediction_id = %s", (value, target)
    )

    def _planner_bug(rows, ev, **kw):
        return {
            "quarantine": [tuple(t) for t in ev],
            "already": [],
            "other_reason": [],
            "broken": [],
        }

    monkeypatch.setattr(M, "plan", _planner_bug)
    pids = [p for p, _c, _g in evidence] + [bystander, twin]
    before = _snapshot(db, pids)
    with pytest.raises(RuntimeError, match="touched 0 rows"):
        _run(db, model, evidence, apply=True)
    assert _snapshot(db, pids) == before


def test_a_mixed_state_writes_exactly_the_open_rows(db, model, capsys):
    """T7: one row already ours, one carrying a FOREIGN reason while unflagged (K1), one
    open. The report counts each, and only the open row is written."""
    evidence, bystander, twin = _setup(db, model)
    ours, foreign, open_ = (p for p, _c, _g in evidence)
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s",
        (REASON, ours),
    )
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = FALSE, quarantine_reason = %s "
        "WHERE prediction_id = %s",
        (FOREIGN, foreign),
    )
    before = _snapshot(db, [ours, foreign, open_, bystander, twin])
    assert _run(db, model, evidence, apply=True) == 0
    out = capsys.readouterr().out
    assert "to quarantine        : 1" in out
    assert "already (this reason): 1" in out
    assert "other quarantine     : 1" in out
    assert _quar(db, open_) == (True, REASON)
    assert _strip(_json(db, open_)) == _strip(before[open_])
    for pid in (ours, foreign, bystander, twin):
        assert _json(db, pid) == before[pid]


def test_another_flagged_quarantine_is_never_overwritten(db, model):
    evidence, _bystander, _twin = _setup(db, model)
    pid0 = evidence[0][0]
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s",
        (FOREIGN, pid0),
    )
    before = _json(db, pid0)
    assert _run(db, model, evidence, apply=True) == 0
    assert _json(db, pid0) == before
    for pid, _c, _g in evidence[1:]:
        assert _quar(db, pid) == (True, REASON)
