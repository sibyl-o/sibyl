"""scripts/quarantine_borrowed_ensemble_rows.py (#2357 part (c)): unit tests.

The SQL is pinned on a real database in
tests/integration/test_quarantine_borrowed_ensemble_rows_pg.py; here, the evidence, the
classifier, and the dry-run / refuse / apply control flow, including the re-plan inside
the write transaction.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "quarantine_borrowed_ensemble_rows.py"


def _mod() -> Any:
    name = "quarantine_borrowed_ensemble_rows"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


M = _mod()

# The reviewed identity of the 26 measured rows (#2357, gmk 2026-09-26 10:30:25Z): sha256 of
# the canonical JSON of the (prediction_id, contract_id, gross) list, in order.
EVIDENCE_SHA256 = "b759f941f4e1f5a9abd5b9306ac79efa8a991dce0a8bfc197f63a332737c27b2"


def test_the_evidence_is_the_measured_borrowed_set():
    """26 distinct rows, net 744,489 cents: the #2357 measurement."""
    pids = [p for p, _c, _g in M.EVIDENCE]
    assert len(pids) == 26 and len(set(pids)) == 26
    uuid_re = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    assert all(re.fullmatch(uuid_re, p) for p in pids)
    assert all(c.startswith("KXHIGH") for _p, c, _g in M.EVIDENCE)
    assert sum(g for _p, _c, g in M.EVIDENCE) == 744_489
    assert (M.DOMAIN, M.MODEL_ID) == ("weather", "weather_v2")


def test_the_evidence_identity_is_pinned():
    """Any edit to a tuple, or their order, changes this hash."""
    canon = json.dumps([list(t) for t in M.EVIDENCE], separators=(",", ":"))
    assert hashlib.sha256(canon.encode()).hexdigest() == EVIDENCE_SHA256


def test_the_reason_is_exact():
    assert M.REASON == (
        "#2357: P&L borrowed from sibyl-paper-weather-ensemble "
        "(identity recovery took another book's open row)"
    )


def _row(pid, cid, gross, *, domain="weather", model="weather_v2", quar=False, reason=None):
    return (pid, cid, domain, model, gross, quar, reason)


EV = (("p1", "KXHIGHDEN-A", 100), ("p2", "KXHIGHDEN-B", -50))


def _plan(rows):
    return M.plan(rows, EV, domain="weather", model_id="weather_v2", reason="R")


def test_plan_quarantines_rows_that_match_their_fingerprint():
    p = _plan([_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -50)])
    assert p["quarantine"] == [("p1", "KXHIGHDEN-A", 100), ("p2", "KXHIGHDEN-B", -50)]
    assert p["broken"] == p["already"] == p["other_reason"] == []


@pytest.mark.parametrize(
    ("row", "why"),
    [
        (None, "found 0 rows"),
        (_row("p2", "KXHIGHDEN-OTHER", -50), "contract"),
        (_row("p2", "KXHIGHDEN-B", -50, domain="nfl"), "domain"),
        (_row("p2", "KXHIGHDEN-B", -50, model="weather_ensemble_book"), "model"),
        (_row("p2", "KXHIGHDEN-B", -51), "gross"),
    ],
    ids=["missing", "contract", "domain", "model", "gross"],
)
def test_plan_breaks_on_any_moved_fingerprint_and_only_breaks(row, why):
    """A moved row is ONLY in `broken`, in no other bucket."""
    rows = [_row("p1", "KXHIGHDEN-A", 100)] + ([row] if row else [])
    p = _plan(rows)
    assert [pid for pid, _w in p["broken"]] == ["p2"]
    assert why in p["broken"][0][1]
    assert p["quarantine"] == [("p1", "KXHIGHDEN-A", 100)]
    assert p["already"] == [] and p["other_reason"] == []


def test_a_quarantined_row_whose_fingerprint_moved_is_broken():
    p = _plan(
        [_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -51, quar=True, reason="R")]
    )
    assert [pid for pid, _w in p["broken"]] == ["p2"]
    assert p["already"] == []


def test_plan_breaks_on_a_duplicated_row():
    p = _plan([_row("p1", "KXHIGHDEN-A", 100)] * 2 + [_row("p2", "KXHIGHDEN-B", -50)])
    assert p["broken"] == [("p1", "found 2 rows")]


@pytest.mark.parametrize(
    ("quar", "reason"),
    [
        (True, "#2325: someone else's"),
        (False, "#2325: someone else's"),  # K1: a foreign reason on an UNFLAGGED row
        (True, None),  # a flag without a reason
        (False, "R"),  # our reason on a released row
    ],
    ids=["foreign-flagged", "foreign-unflagged", "flag-no-reason", "ours-released"],
)
def test_plan_never_writes_any_other_quarantine_state(quar, reason):
    p = _plan(
        [
            _row("p1", "KXHIGHDEN-A", 100),
            _row("p2", "KXHIGHDEN-B", -50, quar=quar, reason=reason),
        ]
    )
    assert p["quarantine"] == [("p1", "KXHIGHDEN-A", 100)]
    assert [pid for pid, _w in p["other_reason"]] == ["p2"]
    assert p["already"] == [] and p["broken"] == []


def test_plan_skips_its_own_quarantine():
    p = _plan(
        [_row("p1", "KXHIGHDEN-A", 100, quar=True, reason="R"), _row("p2", "KXHIGHDEN-B", -50)]
    )
    assert p["already"] == ["p1"]
    assert p["quarantine"] == [("p2", "KXHIGHDEN-B", -50)]


class _Cursor:
    def __init__(self, db: _Db) -> None:
        self._db = db
        self.rowcount = 0
        self._fetched: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        if sql is M._LOCK_TIMEOUT_SQL:
            self._db.log.append(("timeout", params))
            return
        if sql is M._LOCK_SQL:
            self._db.locks += 1
            self._db.log.append("lock")
            if self._db.lock_error is not None:
                raise self._db.lock_error
            (pids,) = params
            self._fetched = [r for r in self._db.locked_rows if r[0] in pids]
            return
        assert sql is M._QUARANTINE_SQL, sql
        self._db.log.append("update")
        self._db.updates.append(params)
        self.rowcount = self._db.rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._fetched


class _Conn:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def cursor(self) -> _Cursor:
        return _Cursor(self._db)


class _Db:
    """`rows` answer the check; `locked_rows` (default: the same) answer the in-transaction
    FOR UPDATE read, so a test can make the state move between the two."""

    def __init__(
        self,
        rows: list[tuple[Any, ...]],
        *,
        rowcount: int = 1,
        locked_rows=None,
        lock_error: Exception | None = None,
    ) -> None:
        self.rows = rows
        self.locked_rows = rows if locked_rows is None else locked_rows
        self.rowcount = rowcount
        self.lock_error = lock_error
        self.updates: list[tuple[Any, ...]] = []
        self.log: list[Any] = []
        self.transactions = 0
        self.locks = 0

    def fetch_all(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        assert sql is M._CHECK_SQL
        (pids,) = params
        return [r for r in self.rows if r[0] in pids]

    def transaction(self):
        db = self

        class _Tx:
            def __enter__(self) -> _Conn:
                db.transactions += 1
                return _Conn(db)

            def __exit__(self, *a: Any) -> None:
                return None

        return _Tx()


GOOD = [_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -50)]


def _run(db: _Db, *, apply: bool) -> int:
    return M.run(db, apply=apply, evidence=EV, domain="weather", model_id="weather_v2", reason="R")


def test_dry_run_reads_and_never_opens_a_transaction():
    db = _Db(GOOD)
    assert _run(db, apply=False) == 0
    assert db.transactions == 0 and db.updates == []


def test_a_dry_run_with_a_broken_row_exits_1_and_opens_no_transaction():
    db = _Db([_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -51)])
    assert _run(db, apply=False) == 1
    assert db.transactions == 0 and db.updates == []


def test_a_broken_fingerprint_refuses_even_with_apply():
    db = _Db([_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -51)])
    assert _run(db, apply=True) == 1
    assert db.transactions == 0 and db.updates == []


def test_apply_replans_on_the_locked_rows_then_writes_each_with_its_full_fingerprint():
    db = _Db(GOOD)
    assert _run(db, apply=True) == 0
    assert db.transactions == 1 and db.locks == 1
    # The lock wait is bounded BEFORE the lock read, and every write follows it.
    assert db.log == [("timeout", ("5s",)), "lock", "update", "update"]
    assert db.updates == [
        ("R", "p1", "KXHIGHDEN-A", "weather", "weather_v2", 100),
        ("R", "p2", "KXHIGHDEN-B", "weather", "weather_v2", -50),
    ]


def test_a_row_that_moved_before_the_lock_refuses_before_the_first_update():
    """K2: the report said clean, the locked re-plan finds a moved row → nothing written."""
    db = _Db(GOOD, locked_rows=[_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -51)])
    with pytest.raises(
        RuntimeError,
        match=r"changed since the report: now .*'broken': \[\('p2', 'gross -51 != -50'\)\]",
    ):
        _run(db, apply=True)
    assert db.locks == 1 and db.updates == []


def test_an_already_row_that_turned_foreign_before_the_lock_refuses():
    """K4: the set to write is UNCHANGED ([p2]), but p1 went from ours to another reason, so
    the report the operator read ("already: 1") is false. The whole plan is compared."""
    rows = [_row("p1", "KXHIGHDEN-A", 100, quar=True, reason="R"), _row("p2", "KXHIGHDEN-B", -50)]
    locked = [
        _row("p1", "KXHIGHDEN-A", 100, quar=True, reason="#2325: x"),
        _row("p2", "KXHIGHDEN-B", -50),
    ]
    db = _Db(rows, locked_rows=locked)
    with pytest.raises(RuntimeError, match="changed since the report"):
        _run(db, apply=True)
    assert db.updates == []


def test_a_same_size_swap_of_the_write_set_refuses():
    """K4: the report would write [p2, p3]; before the lock p1 is released and p2 gains a
    foreign reason, so the locked plan writes [p1, p3], the same LENGTH, other rows."""
    ev = (*EV, ("p3", "KXHIGHDEN-C", 7))
    rows = [
        _row("p1", "KXHIGHDEN-A", 100, quar=True, reason="R"),
        _row("p2", "KXHIGHDEN-B", -50),
        _row("p3", "KXHIGHDEN-C", 7),
    ]
    locked = [
        _row("p1", "KXHIGHDEN-A", 100),
        _row("p2", "KXHIGHDEN-B", -50, reason="#2325: x"),
        _row("p3", "KXHIGHDEN-C", 7),
    ]
    db = _Db(rows, locked_rows=locked)
    with pytest.raises(RuntimeError, match="changed since the report"):
        M.run(db, apply=True, evidence=ev, domain="weather", model_id="weather_v2", reason="R")
    assert db.updates == []


def test_another_quarantine_that_changed_before_the_lock_refuses():
    """K4: only the OTHER category changes (one foreign reason becomes another); the set to
    write and "already" are the same, but the report's "other" line is false."""
    rows = [
        _row("p1", "KXHIGHDEN-A", 100, quar=True, reason="#2325: x"),
        _row("p2", "KXHIGHDEN-B", -50),
    ]
    locked = [
        _row("p1", "KXHIGHDEN-A", 100, quar=True, reason="#2325: y"),
        _row("p2", "KXHIGHDEN-B", -50),
    ]
    db = _Db(rows, locked_rows=locked)
    with pytest.raises(RuntimeError, match="changed since the report: now {'other_reason'"):
        _run(db, apply=True)
    assert db.updates == []


class _PgError(Exception):
    def __init__(self, pgcode: str) -> None:
        super().__init__(f"pg {pgcode}")
        self.pgcode = pgcode


@pytest.mark.parametrize("code", ["55P03", "40P01"], ids=["lock-timeout", "deadlock"])
def test_a_lock_it_cannot_take_refuses_and_writes_nothing(code):
    db = _Db(GOOD, lock_error=_PgError(code))
    with pytest.raises(RuntimeError, match=f"could not lock .*SQLSTATE {code}.*re-run the dry run"):
        _run(db, apply=True)
    assert db.updates == []


def test_control_any_other_database_error_is_not_called_a_lock_failure():
    """Only the two lock SQLSTATEs are mapped; anything else propagates as itself."""
    db = _Db(GOOD, lock_error=_PgError("23505"))
    with pytest.raises(_PgError):
        _run(db, apply=True)
    assert db.updates == []


def test_a_write_set_that_changed_before_the_lock_refuses_before_the_first_update():
    """K2: a row the report would quarantine gained a quarantine state before the lock."""
    locked = [_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -50, quar=True, reason="X")]
    db = _Db(GOOD, locked_rows=locked)
    with pytest.raises(RuntimeError, match="changed since the report"):
        _run(db, apply=True)
    assert db.updates == []


@pytest.mark.parametrize("rowcount", [0, 2])
def test_apply_raises_when_an_update_touches_other_than_one_row(rowcount):
    """0: the row moved under the run; 2: a broadened WHERE. Either rolls the whole
    transaction back (`SibylDatabase.transaction` rolls back on the raise)."""
    with pytest.raises(RuntimeError, match=f"touched {rowcount} rows"):
        _run(_Db(GOOD, rowcount=rowcount), apply=True)


def test_the_report_counts_a_mixed_state(capsys):
    rows = [
        _row("p1", "KXHIGHDEN-A", 100, quar=True, reason="R"),
        _row("p2", "KXHIGHDEN-B", -50, quar=False, reason="#2325: x"),
        _row("p3", "KXHIGHDEN-C", 7),
    ]
    ev = (*EV, ("p3", "KXHIGHDEN-C", 7))
    db = _Db(rows)
    assert (
        M.run(db, apply=True, evidence=ev, domain="weather", model_id="weather_v2", reason="R") == 0
    )
    out = capsys.readouterr().out
    assert "to quarantine        : 1" in out
    assert "already (this reason): 1" in out
    assert "other quarantine     : 1" in out
    assert "BROKEN               : 0" in out
    assert [u[1] for u in db.updates] == ["p3"]


def test_main_is_a_dry_run_by_default(monkeypatch):
    import sibyl.db as db_mod

    db = _Db([_row(p, c, g) for p, c, g in M.EVIDENCE])
    monkeypatch.setattr(db_mod.SibylDatabase, "from_env", classmethod(lambda cls: db))
    assert M.main([]) == 0
    assert db.transactions == 0
    assert M.main(["--apply"]) == 0
    assert db.transactions == 1 and len(db.updates) == 26


def test_main_reports_a_failed_apply_as_exit_1(monkeypatch):
    import sibyl.db as db_mod

    db = _Db([_row(p, c, g) for p, c, g in M.EVIDENCE], rowcount=0)
    monkeypatch.setattr(db_mod.SibylDatabase, "from_env", classmethod(lambda cls: db))
    assert M.main(["--apply"]) == 1


def test_the_write_time_read_is_the_check_read_under_a_row_lock():
    """A SPEC pin for the lock ORDER (a deadlock between two concurrent runs is not
    reproducible here); that the rows ARE locked, and that a held lock times out, is driven
    against a real server in the integration tests. The lock read must be exactly the check
    read, ordered by prediction_id, plus FOR UPDATE, and the wait is bounded to THIS
    transaction (`set_config(..., true)` is SET LOCAL)."""
    assert M._LOCK_SQL == M._CHECK_SQL.rstrip() + "\n ORDER BY prediction_id\n   FOR UPDATE\n"
    assert M.LOCK_TIMEOUT == "5s"
    assert M._LOCK_TIMEOUT_SQL == "SELECT set_config('lock_timeout', %s, true)"
