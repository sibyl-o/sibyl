"""Real Postgres for scripts/quarantine_borrowed_ensemble_rows.py (#2357 part (c)).

The unit fakes match SQL by string; only a server shows what the `ANY(%s)` binding, the
`FOR UPDATE` re-plan, the fingerprinted UPDATE and the rollback actually do. The script's
`run()` is driven with evidence built from rows written here, under a fresh model_id.

SAFETY: a LOCAL `*_test` database with no live crypto ledger, fresh model_ids, cleanup after.
Every move a test makes happens BEFORE the script's transaction (a move during it would wait
on the FOR UPDATE lock). The lock tests use a SECOND connection: a NOWAIT probe during the
in-transaction re-plan, and a holder that takes a row lock before the run. Three run the REAL
main() in a subprocess (the timeout, the lock order, a real deadlock), whose connections get
lock_timeout=60000 from PGOPTIONS so that no ambient bound stands in for the script's own.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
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


def _set_state(db, pid: str, quar: bool, reason: str | None) -> None:
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = %s, quarantine_reason = %s "
        "WHERE prediction_id = %s",
        (quar, reason, pid),
    )


def _hook_plan(monkeypatch, *, on_call: int, fn) -> dict[str, int]:
    """Run `fn` once, at plan() call `on_call`: call 1 is the REPORT (before the write
    transaction), call 2 the locked re-plan (inside it, after the lock read)."""
    real_plan = M.plan
    calls = {"n": 0, "fired": 0}

    def _plan(rows, ev, **kw):
        calls["n"] += 1
        if calls["n"] == on_call:
            calls["fired"] += 1
            fn()
        return real_plan(rows, ev, **kw)

    monkeypatch.setattr(M, "plan", _plan)
    return calls


def _connect(db, **settings: str):
    """A SECOND connection, outside the script's pool. Its lock and statement bounds are set
    explicitly (overridable per test), so no ambient bound decides how long it may wait."""
    import psycopg2
    from psycopg2 import sql

    conn = psycopg2.connect(db.dsn, password=db.config.password)
    bounds = {"lock_timeout": "30s", "statement_timeout": "60s", **settings}
    try:
        with conn.cursor() as cur:
            for name, value in bounds.items():
                cur.execute(sql.SQL("SET {} = %s").format(sql.Identifier(name)), (value,))
        conn.commit()
    except BaseException:
        conn.close()  # a SET that fails must not leak the connection
        raise
    return conn


def _probe_locks(db, pids, out: dict[str, str]) -> None:
    """From a separate connection: can each row be locked right now? (NOWAIT)"""
    import psycopg2.errors

    conn = _connect(db)
    try:
        for pid in pids:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        "SELECT 1 FROM alpha_event_ledger WHERE prediction_id = %s "
                        "FOR UPDATE NOWAIT",
                        (pid,),
                    )
                    out[pid] = "free"
                except psycopg2.errors.LockNotAvailable:
                    out[pid] = "locked"
            conn.rollback()
    finally:
        conn.close()


#: The REAL main(["--apply"]) in its own interpreter, with `run` bound to a test's evidence
#: (main() looks `run` up in the module globals at call time). Its own connections are opened
#: there, so PGOPTIONS reaches them, and the test's connections can watch it wait. An optional
#: sixth argument replaces LOCK_TIMEOUT, for a test whose probe must not race the 5 s bound.
#: ELAPSED (the main() call only) goes to stderr last.
_RUNNER = """
import functools, importlib.util, json, sys, time
script, evidence_json, model_id, reason = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("quarantine_borrowed_subprocess", script)
M = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = M
spec.loader.exec_module(M)
if len(sys.argv) > 5:
    M.LOCK_TIMEOUT = sys.argv[5]
ev = tuple(tuple(x) for x in json.loads(evidence_json))
M.run = functools.partial(M.run, evidence=ev, domain="weather", model_id=model_id, reason=reason)
t0 = time.monotonic()
rc = M.main(["--apply"])
print(f"ELAPSED={time.monotonic() - t0:.3f}", file=sys.stderr, flush=True)
sys.exit(rc)
"""


#: For the probes that read the lock ORDER: the apply's lock read gets a sequential scan in
#: heap order, never an index, bitmap or index-only scan (which could hand rows back already
#: sorted, so a read without ORDER BY would pass) or a parallel one (no fixed order at all).
SEQ_SCAN_ONLY = (
    "-c enable_indexscan=off -c enable_bitmapscan=off -c enable_indexonlyscan=off "
    "-c max_parallel_workers_per_gather=0"
)


def _spawn(
    evidence, model: str, *, lock_timeout: str | None = None, pgoptions: str = ""
) -> subprocess.Popen:
    """The apply in a subprocess under `lock_timeout=60000` from PGOPTIONS: a bound far above
    the script's own, so no ambient bound (a harness's, a role's) can stand in for the
    script's SET LOCAL. `statement_timeout` bounds a hang; `pgoptions` adds settings."""
    env = {
        **os.environ,
        "PGOPTIONS": f"-c lock_timeout=60000 -c statement_timeout=120000 {pgoptions}".strip(),
    }
    ev = json.dumps([list(t) for t in evidence])
    extra = [lock_timeout] if lock_timeout else []
    return subprocess.Popen(
        [sys.executable, "-c", _RUNNER, str(SCRIPT), ev, model, REASON, *extra],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _finish(proc: subprocess.Popen, timeout: float = 90.0) -> tuple[int, str, str, float]:
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        pytest.fail(f"the apply hung > {timeout}s\n{out}\n{err}")
    elapsed = float("nan")
    for line in err.splitlines():
        if line.startswith("ELAPSED="):
            elapsed = float(line.split("=", 1)[1])
    return proc.returncode, out, err, elapsed


def _hold(db, pid: str, **settings: str):
    """A second connection holding `pid`'s row lock (its transaction left open)."""
    conn = _connect(db, **settings)
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM alpha_event_ledger WHERE prediction_id = %s FOR UPDATE", (pid,))
    return conn


def _backend_pid(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        return cur.fetchone()[0]


def _wait_blocked_by(db, holder_pid: int, timeout: float = 15.0) -> tuple[int, str]:
    """Poll until some backend waits on a lock the holder owns: (its pid, its query)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = db.fetch_one(
            "SELECT pid, query FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
            (holder_pid,),
        )
        if row:
            return row[0], row[1]
        time.sleep(0.05)
    return 0, ""


def _lock_order(db, pids) -> list[str]:
    """`pids` in the order the script's lock read takes them, computed by the server the same
    way: ORDER BY on the text of prediction_id, under the database's collation."""
    return [r[0] for r in db.fetch_all("SELECT p FROM unnest(%s::text[]) p ORDER BY p", (pids,))]


def _ordered_evidence(db, model):
    """Three evidence rows written by ONE multi-row INSERT in the REVERSE of the lock read's
    order, and their heap order (ctid) asserted to be that reverse before any run. Returns
    (the pids in lock order, the evidence). Each attempt is its own transaction, committed
    only when the placement came out that way and rolled back otherwise (or on any error),
    so a failed attempt leaves nothing behind. Never getting one fails the test as
    inconclusive rather than passing it."""
    for _attempt in range(8):
        pids = [str(uuid.uuid4()) for _ in range(3)]
        asc = _lock_order(db, pids)
        evidence = [(pid, _cid(), (1111, -2222, 3333)[i]) for i, pid in enumerate(reversed(asc))]
        conn = _connect(db)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, "
                    "domain, strategy, contract_id, predicted_prob, predicted_at, settled_at, "
                    "outcome, settled_price_cents, gross_pnl_cents, cost_cents, "
                    "realized_pnl_cents, settle_reason, realized_value) VALUES "
                    + ", ".join(
                        "(%s, %s, 1, 'weather', 'weather_baseline', %s, 0.4, %s, %s, FALSE, 0, "
                        "%s, 88, %s, 'venue_determination', 71.5)"
                        for _ in evidence
                    ),
                    tuple(
                        value
                        for i, (pid, cid, gross) in enumerate(evidence)
                        for value in (
                            pid,
                            model,
                            cid,
                            datetime(2026, 9, 20, 14 + i, 0, tzinfo=UTC),
                            datetime(2026, 9, 21, 5, 2, 51, tzinfo=UTC),
                            gross,
                            gross - 88,
                        )
                    ),
                )
                cur.execute(
                    "SELECT prediction_id::text FROM alpha_event_ledger "
                    "WHERE prediction_id::text = ANY(%s) ORDER BY ctid",
                    (pids,),
                )
                heap = [r[0] for r in cur.fetchall()]
            if heap == list(reversed(asc)):
                conn.commit()
                return asc, tuple(evidence)
            conn.rollback()
        except BaseException:
            with contextlib.suppress(Exception):  # never mask the error that got us here
                conn.rollback()
            raise
        finally:
            conn.close()
    pytest.fail("inconclusive: the heap order never came out as the reverse of the lock order")


def test_dry_run_writes_nothing(db, model):
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence] + [bystander, twin]
    before = _snapshot(db, pids)
    assert _run(db, model, evidence, apply=False) == 0
    assert _snapshot(db, pids) == before


def test_apply_changes_only_the_two_flags_and_only_on_the_evidence(db, model, capsys):
    """T1 + T2: every evidence row is unchanged but for the two flag columns (a fixture
    where realized != gross, so `realized = gross` cannot hide); the bystander and the TWIN
    are byte-identical. The final line reports the rows actually written."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    before = _snapshot(db, [*pids, bystander, twin])
    assert _run(db, model, evidence, apply=True) == 0
    assert "APPLIED: quarantined 3 row(s)." in capsys.readouterr().out
    for pid in pids:
        after = _json(db, pid)
        assert _strip(after) == _strip(before[pid])
        assert (after["quarantined"], after["quarantine_reason"]) == (True, REASON)
    assert _json(db, bystander) == before[bystander]
    assert _json(db, twin) == before[twin]


def test_a_rerun_rewrites_nothing(db, model, capsys):
    """Idempotent, checked by xmin: the second apply issues no UPDATE at all."""
    evidence, _bystander, _twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    assert _run(db, model, evidence, apply=True) == 0
    xmins = {p: _xmin(db, p) for p in pids}
    snap = _snapshot(db, pids)
    capsys.readouterr()
    assert _run(db, model, evidence, apply=True) == 0
    assert "APPLIED: quarantined 0 row(s)." in capsys.readouterr().out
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
    assert "APPLIED: quarantined 1 row(s)." in out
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


def test_an_already_row_that_turns_foreign_after_the_report_refuses(db, model, monkeypatch):
    """K4: the set to write is UNCHANGED, but a row the report counted as ALREADY ours now
    carries another reason, so the report the operator approved is false. Nothing is
    written, and the foreign state stays."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    _set_state(db, pids[0], True, REASON)
    calls = _hook_plan(monkeypatch, on_call=1, fn=lambda: _set_state(db, pids[0], True, FOREIGN))
    before = _snapshot(db, [pids[1], pids[2], bystander, twin])
    with pytest.raises(RuntimeError, match="changed since the report"):
        _run(db, model, evidence, apply=True)
    assert calls["fired"] == 1
    assert _snapshot(db, [pids[1], pids[2], bystander, twin]) == before
    assert _quar(db, pids[0]) == (True, FOREIGN)


def test_a_same_size_swap_of_the_write_set_after_the_report_refuses(db, model, monkeypatch):
    """K4: the report writes [row1, row2]; before the lock row0 (ours) is released and row1
    gains a foreign reason, so the locked plan would write [row0, row2]: the same LENGTH,
    other rows. Refused, and no row is written."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    _set_state(db, pids[0], True, REASON)
    before = _snapshot(db, [*pids, bystander, twin])

    def _swap() -> None:
        _set_state(db, pids[0], False, None)
        _set_state(db, pids[1], False, FOREIGN)

    _hook_plan(monkeypatch, on_call=1, fn=_swap)
    with pytest.raises(RuntimeError, match="changed since the report"):
        _run(db, model, evidence, apply=True)
    assert [_quar(db, p) for p in pids] == [(False, None), (False, FOREIGN), (False, None)]
    for pid in pids:
        assert _strip(_json(db, pid)) == _strip(before[pid])
    assert _snapshot(db, [bystander, twin]) == {k: before[k] for k in (bystander, twin)}


def test_the_locked_replan_holds_a_row_lock_on_every_evidence_row(db, model, monkeypatch):
    """The lock, behaviourally: during the in-transaction re-plan a second connection
    cannot lock ANY evidence row (open, already ours, another reason), and the bystander
    and the twin stay free."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    _set_state(db, pids[0], True, REASON)
    _set_state(db, pids[1], True, FOREIGN)
    seen: dict[str, str] = {}
    calls = _hook_plan(
        monkeypatch, on_call=2, fn=lambda: _probe_locks(db, [*pids, bystander, twin], seen)
    )
    assert _run(db, model, evidence, apply=True) == 0
    assert calls["fired"] == 1
    assert {p: seen[p] for p in pids} == dict.fromkeys(pids, "locked")
    assert (seen[bystander], seen[twin]) == ("free", "free")


def test_a_row_another_writer_holds_refuses_within_the_timeout(db, model):
    """K3, through the real main() in a subprocess whose connections carry lock_timeout=60000
    (PGOPTIONS), so only the script's own SET LOCAL can make it give up within seconds: an
    ambient bound of a few seconds would otherwise pass a run that sets none. A second
    connection holds the LAST evidence row in lock order. The apply gives up after
    LOCK_TIMEOUT, exits 1 with the message, writes nothing, and releases every lock it took.
    The holder lets go after 20 s, so a run with no bound of its own gets the lock and writes
    (and fails here) instead of hanging."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    held = _lock_order(db, pids)[-1]
    watch = [*pids, bystander, twin]
    before = {p: (_json(db, p), _xmin(db, p)) for p in watch}
    holder = _hold(db, held)
    release = threading.Timer(20.0, holder.rollback)
    release.start()
    try:
        rc, out, err, elapsed = _finish(_spawn(evidence, model))
    finally:
        release.cancel()
        holder.rollback()
        holder.close()
    # FIRST, and on timing alone: a run with no bound of its own waits out the holder's 20 s
    # release (and then writes), whatever it prints. NaN (no ELAPSED line) fails here too.
    assert elapsed < 20.0, f"the apply waited {elapsed} s: no lock bound of its own gave up"
    assert rc == 1, (rc, out, err)
    assert "could not lock the evidence rows within 5s (SQLSTATE 55P03)" in err, err
    assert "nothing written, re-run the dry run" in err, err
    assert "APPLIED" not in out, out
    assert 4.5 <= elapsed < 12.0, elapsed
    assert {p: (_json(db, p), _xmin(db, p)) for p in watch} == before
    seen: dict[str, str] = {}
    _probe_locks(db, pids, seen)
    assert set(seen.values()) == {"free"}, seen


def test_the_rows_are_locked_in_prediction_id_order(db, model):
    """The lock ORDER, behaviourally (a literal pin on ORDER BY is not a behaviour). The rows'
    heap order is asserted to be the REVERSE of the lock read's order, and a second connection
    holds the MIDDLE row (in the order the server sorts, as the script does). While the apply
    waits on it, with its bound raised to 60 s so the probe cannot race it giving up, the
    FIRST row in lock order is already locked and the LAST is still free; a read without
    ORDER BY takes them in heap order, the opposite. Then the holder lets go and the apply
    completes: all three quarantined."""
    asc, evidence = _ordered_evidence(db, model)
    first, middle, last = asc
    holder = _hold(db, middle)
    holder_pid = _backend_pid(holder)
    proc = None
    try:
        # A 60 s bound in place of 5 s: the probe below cannot race the apply giving up.
        proc = _spawn(evidence, model, lock_timeout="60s", pgoptions=SEQ_SCAN_ONLY)
        waiter, query = _wait_blocked_by(db, holder_pid)
        assert waiter, "the apply never waited on the held row"
        seen: dict[str, str] = {}
        _probe_locks(db, [first, last], seen)
        holder.rollback()  # let the apply through: it completes normally
        rc, out, err, _elapsed = _finish(proc)
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate()
        holder.rollback()
        holder.close()
    assert "FOR UPDATE" in query, query
    assert (seen[first], seen[last]) == ("locked", "free"), seen
    assert rc == 0 and "APPLIED: quarantined 3 row(s)." in out, (rc, out, err)
    assert [_quar(db, p) for p in asc] == [(True, REASON)] * 3


def test_a_real_deadlock_is_refused_as_40P01_and_writes_nothing(db, model):
    """A REAL deadlock (the unit fake only raises the code): a second connection holds the
    LAST row in lock order; once the apply waits on it, that connection asks for the FIRST,
    which the apply holds. The victim is made deterministic: Postgres checks a wait for a
    deadlock ONCE, after that backend's deadlock_timeout, and the apply's is 10 s against the
    holder's 60 s. So the apply finds the cycle first (10 s is the margin for the holder's
    request to land before that single check; the measured spawn-to-request latency is in
    every failure message), exits 1 with SQLSTATE 40P01, writes nothing, and its rollback
    lets the holder through. The apply's lock bound is raised to 60 s so the 5 s bound
    cannot pre-empt the deadlock, and its lock read is a sequential scan (SEQ_SCAN_ONLY)."""
    asc, evidence = _ordered_evidence(db, model)
    first, _middle, last = asc
    before = _snapshot(db, asc)
    holder = _hold(db, last, deadlock_timeout="60s")
    holder_pid = _backend_pid(holder)
    got: dict[str, Any] = {}
    t: dict[str, float] = {}

    def holder_asks_for_first() -> None:
        try:
            with holder.cursor() as cur:
                t["asked"] = time.monotonic()
                cur.execute(
                    "SELECT 1 FROM alpha_event_ledger WHERE prediction_id = %s FOR UPDATE",
                    (first,),
                )
            got["holder"] = "granted"
        except Exception as exc:  # noqa: BLE001 — recorded, and asserted on below
            got["holder"] = f"{type(exc).__name__}: {getattr(exc, 'pgcode', None)}"

    proc = None
    asker = None
    try:
        t["spawned"] = time.monotonic()
        proc = _spawn(
            evidence,
            model,
            lock_timeout="60s",
            pgoptions=f"-c deadlock_timeout=10s {SEQ_SCAN_ONLY}",
        )
        waiter, _query = _wait_blocked_by(db, holder_pid)
        assert waiter, "the apply never waited on the held row"
        asker = threading.Thread(target=holder_asks_for_first)
        asker.start()
        rc, out, err, elapsed = _finish(proc)
        asker.join(30)
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate()
        with contextlib.suppress(Exception):
            holder.rollback()
        holder.close()
    latency = t.get("asked", float("nan")) - t["spawned"]
    why = f"spawn->asker latency {latency:.3f} s against the apply's 10 s deadlock_timeout"
    assert rc == 1, (rc, out, err, got, why)
    assert "could not lock the evidence rows within 60s (SQLSTATE 40P01)" in err, (err, got, why)
    assert got.get("holder") == "granted", (got, why)
    assert elapsed < 40.0, (elapsed, why)  # ~10 s (its deadlock_timeout), never the 60 s bounds
    assert _snapshot(db, asc) == before


def test_another_quarantine_that_changes_after_the_report_refuses(db, model, monkeypatch):
    """K4, the one transition that changes a SINGLE category: a row under another reason
    gets a different other reason. The write set and every other category are unchanged,
    but the report's "other" line is false. Refused, and nothing is written."""
    evidence, bystander, twin = _setup(db, model)
    pids = [p for p, _c, _g in evidence]
    _set_state(db, pids[0], True, FOREIGN)
    calls = _hook_plan(
        monkeypatch, on_call=1, fn=lambda: _set_state(db, pids[0], True, FOREIGN + " (revised)")
    )
    before = _snapshot(db, [pids[1], pids[2], bystander, twin])
    with pytest.raises(RuntimeError, match="changed since the report: now {'other_reason'"):
        _run(db, model, evidence, apply=True)
    assert calls["fired"] == 1
    assert _snapshot(db, [pids[1], pids[2], bystander, twin]) == before
