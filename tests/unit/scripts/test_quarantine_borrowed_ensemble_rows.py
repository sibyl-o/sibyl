"""scripts/quarantine_borrowed_ensemble_rows.py (#2357 part (c)): unit tests.

The SQL is pinned on a real database in
tests/integration/test_quarantine_borrowed_ensemble_rows_pg.py; here, the evidence, the
classifier, and the dry-run / refuse / apply control flow.
"""

from __future__ import annotations

import importlib.util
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


def test_the_evidence_is_the_measured_borrowed_set():
    """26 distinct rows, net 744,489 cents: the #2357 measurement (gmk, 10:30:25Z)."""
    pids = [p for p, _c, _g in M.EVIDENCE]
    assert len(pids) == 26 and len(set(pids)) == 26
    assert all(
        re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", p)
        for p in pids
    )
    assert all(c.startswith("KXHIGH") for _p, c, _g in M.EVIDENCE)
    assert sum(g for _p, _c, g in M.EVIDENCE) == 744_489
    assert (M.DOMAIN, M.MODEL_ID) == ("weather", "weather_v2")
    assert "#2357" in M.REASON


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
def test_plan_breaks_on_any_moved_fingerprint(row, why):
    rows = [_row("p1", "KXHIGHDEN-A", 100)] + ([row] if row else [])
    p = _plan(rows)
    assert [pid for pid, _w in p["broken"]] == ["p2"]
    assert why in p["broken"][0][1]


def test_plan_breaks_on_a_duplicated_row():
    p = _plan([_row("p1", "KXHIGHDEN-A", 100)] * 2 + [_row("p2", "KXHIGHDEN-B", -50)])
    assert p["broken"] == [("p1", "found 2 rows")]


def test_plan_skips_its_own_quarantine_and_never_overwrites_another():
    p = _plan(
        [
            _row("p1", "KXHIGHDEN-A", 100, quar=True, reason="R"),
            _row("p2", "KXHIGHDEN-B", -50, quar=True, reason="#2325: someone else's"),
        ]
    )
    assert p["already"] == ["p1"]
    assert p["other_reason"] == [("p2", "#2325: someone else's")]
    assert p["quarantine"] == []


class _Cursor:
    def __init__(self, db: _Db) -> None:
        self._db = db
        self.rowcount = 0

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        self._db.updates.append(params)
        self.rowcount = self._db.rowcount


class _Conn:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def cursor(self) -> _Cursor:
        return _Cursor(self._db)


class _Db:
    def __init__(self, rows: list[tuple[Any, ...]], *, rowcount: int = 1) -> None:
        self.rows = rows
        self.rowcount = rowcount
        self.updates: list[tuple[Any, ...]] = []
        self.transactions = 0

    def fetch_all(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        assert "FROM alpha_event_ledger" in sql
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


def _good_db(**kw: Any) -> _Db:
    return _Db([_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -50)], **kw)


def _run(db: _Db, *, apply: bool) -> int:
    return M.run(db, apply=apply, evidence=EV, domain="weather", model_id="weather_v2", reason="R")


def test_dry_run_reads_and_never_opens_a_transaction():
    db = _good_db()
    assert _run(db, apply=False) == 0
    assert db.transactions == 0 and db.updates == []


def test_a_broken_fingerprint_refuses_even_with_apply():
    db = _Db([_row("p1", "KXHIGHDEN-A", 100), _row("p2", "KXHIGHDEN-B", -51)])
    assert _run(db, apply=True) == 1
    assert db.transactions == 0 and db.updates == []


def test_apply_writes_each_row_with_its_full_fingerprint():
    db = _good_db()
    assert _run(db, apply=True) == 0
    assert db.transactions == 1
    assert db.updates == [
        ("R", "p1", "KXHIGHDEN-A", "weather", "weather_v2", 100),
        ("R", "p2", "KXHIGHDEN-B", "weather", "weather_v2", -50),
    ]


@pytest.mark.parametrize("rowcount", [0, 2])
def test_apply_raises_when_an_update_touches_other_than_one_row(rowcount):
    """0: the row moved under the run; 2: a broadened WHERE. Either rolls the whole
    transaction back (`SibylDatabase.transaction` rolls back on the raise)."""
    with pytest.raises(RuntimeError, match=f"touched {rowcount} rows"):
        _run(_good_db(rowcount=rowcount), apply=True)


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
