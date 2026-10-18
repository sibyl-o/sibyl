"""scripts/quarantine_economics_cpi_fed_2593_2594.py: the committed baseline, the pins, the
classifier, the dry-run / refuse / apply / restore control flow, and the re-plan inside
the write transaction. The SQL itself is driven against a real server in
``tests/integration/test_quarantine_economics_cpi_fed_2593_2594_pg.py``."""

from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "quarantine_economics_cpi_fed_2593_2594.py"
)


def _mod() -> Any:
    name = "quarantine_economics_cpi_fed_2593_2594"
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

CUTOFF = datetime(2026, 10, 18, 21, 19, 29, tzinfo=UTC)
BEFORE = CUTOFF - timedelta(hours=1)
AFTER = CUTOFF + timedelta(seconds=1)
CPI = "KXCPI-26OCT-T0.1"
FED = "KXFEDDECISION-26OCT-H0"


def _row(pid, cid, *, created=BEFORE, quar=False, reason=None, open_=True):
    return (pid, cid, created, quar, reason, open_)


def _rows(cid, n, **kw):
    return [_row(f"{cid}-{i:04d}", cid, **kw) for i in range(n)]


def _pins(rows, cutoff=CUTOFF):
    by: dict[str, set[str]] = {}
    for r in rows:
        if r[2] <= cutoff:
            by.setdefault(r[1], set()).add(r[0])
    return M.Pins(cutoff=cutoff, contracts={c: frozenset(v) for c, v in by.items()})


def _clean():
    return _rows(CPI, 3) + _rows(FED, 4, open_=False)


# --- the committed baseline -------------------------------------------------------------


def test_the_committed_baseline_is_the_2026_10_18_measurement():
    b = M.load_pins(M.BASELINE_PATH)
    assert b.cutoff == CUTOFF
    counts = {c: len(v) for c, v in b.contracts.items()}
    assert counts == {
        "KXCPI-26AUG-T0.1": 6,
        "KXCPI-26AUG-T0.2": 34,
        "KXCPI-26AUG-T0.3": 33,
        "KXCPI-26OCT-T0.1": 1,
        "KXCPI-26OCT-T0.2": 1,
        "KXFEDDECISION-26DEC-H25": 14,
        "KXFEDDECISION-26JUL-H0": 16,
        "KXFEDDECISION-26OCT-H0": 14,
        "KXFEDDECISION-26SEP-H0": 24,
        "KXFEDDECISION-26SEP-H25": 21,
    }
    assert b.rows == 164
    assert sum(n for c, n in counts.items() if c.startswith("KXCPI-")) == 75
    # The SQL digest measure_c.sh printed on gmk (string_agg ... COLLATE "C"), spelled out.
    doc = json.loads(M.BASELINE_PATH.read_text())
    assert doc["contracts"]["KXCPI-26AUG-T0.2"]["digest"] == (
        "340bda2abd925020fd7188a9ac0c5f310127b60cd401983a418500c79b69b002"
    )
    assert doc["contracts"]["KXFEDDECISION-26DEC-H25"]["digest"] == (
        "fa87e4254e94994d18bc6d7266478cca373ce1bbd9edfe131a3d120ff82de9cd"
    )


# --- scope (over-capture controls) ------------------------------------------------------


@pytest.mark.parametrize(
    "cid",
    [
        "KXCPI-26AUG-T0.2",
        "KXCPI-26OCT-T0.1",
        "KXFEDDECISION-26OCT-H0",
        "KXFEDDECISION-26DEC-H25",
        "KXFEDDECISION-26DEC-C25",
    ],
)
def test_in_scope(cid):
    assert M.reason_for(cid) in M.REASONS


@pytest.mark.parametrize(
    "cid",
    [
        "KXGDP-26JUL30-T1.5",
        "KXPAYROLLS-26JUL-T50000",
        "KXCPIYOY-26AUG-T2.9",
        "KXCPICORE-26AUG-T0.3",
        "KXCPI-26AUG",
        "KXCPI-26AUG-B0.2",
        "KXRATECUTCOUNT-26DEC31-T2",
        "KXFED-26DEC-T3.75",
        "KXHIGHCHI-26OCT18-B75.5",
    ],
)
def test_out_of_scope(cid):
    assert M.reason_for(cid) is None


def test_each_group_gets_its_own_reason_and_both_cite_both_issues():
    assert M.reason_for(CPI) == M.REASON_CPI and M.reason_for(FED) == M.REASON_FED
    for reason in M.REASONS:
        assert reason.startswith("economics #2593/#2594: ")
    assert "H0 included" in M.REASON_FED


def test_the_check_sql_excludes_backtest_and_names_the_scope():
    sql = " ".join(M._CHECK_SQL.split())
    assert "NOT COALESCE(is_backtest, FALSE)" in sql
    assert "contract_id ~ %s OR contract_id ~ %s" in sql
    assert M._SCOPE_PARAMS == ("economics", M.CPI_PATTERN, M.FED_PATTERN)


def test_a_row_outside_the_scope_refuses():
    rows = _clean() + [_row("gdp", "KXGDP-26JUL30-T1.5")]
    p = M.plan(rows, _pins(_clean()))
    assert any("outside the scope" in w for _c, w in p["broken"])


# --- the classifier ---------------------------------------------------------------------


def test_a_clean_database_plans_every_row_settled_and_open():
    p = M.plan(_clean(), _pins(_clean()))
    assert p["broken"] == [] and p["other_reason"] == [] and p["already"] == []
    assert [(c, r, len(t)) for c, r, t in p["quarantine"]] == [
        (CPI, M.REASON_CPI, 3),
        (FED, M.REASON_FED, 4),
    ]


def test_a_row_created_after_the_cutoff_is_reported_and_refuses():
    rows = _clean() + [_row("late", FED, created=AFTER)]
    p = M.plan(rows, _pins(_clean()))
    assert p["after_cutoff"] == [("late", FED, AFTER.isoformat())]
    assert ("*", "1 scope row(s) created after the cutoff") in p["broken"]


def test_a_row_at_the_cutoff_instant_is_pinned_not_late():
    rows = _clean() + [_row("edge", FED, created=CUTOFF)]
    p = M.plan(rows, _pins(rows))
    assert p["after_cutoff"] == [] and p["broken"] == []


def test_a_count_that_moved_refuses_the_contract():
    pins = _pins(_clean())
    p = M.plan(_clean()[1:], pins)
    assert p["broken"] == [(CPI, "found 2 rows, pinned 3")]
    assert [c for c, _r, _t in p["quarantine"]] == [FED]


def test_a_pinned_contract_missing_from_the_database_refuses():
    p = M.plan(_rows(CPI, 3), _pins(_clean()))
    assert p["broken"] == [(FED, "found 0 rows, pinned 4")]


def test_an_unpinned_contract_in_the_database_refuses():
    rows = _clean() + _rows("KXFEDDECISION-26DEC-C25", 1)
    p = M.plan(rows, _pins(_clean()))
    assert p["broken"] == [("KXFEDDECISION-26DEC-C25", "found 1 rows, pinned 0")]


def test_an_equal_count_swap_refuses_the_contract():
    rows = _clean()
    rows[0] = _row("not-measured", CPI)
    p = M.plan(rows, _pins(_clean()))
    assert p["broken"] == [(CPI, "the rows are not the pinned rows (id digest moved)")]


def test_a_row_that_settles_while_planned_is_not_drift():
    # The forecast sweep settles open rows; the refute (C-a) says that must not refuse.
    pins = _pins(_clean())
    settled = [r[:5] + (False,) for r in _clean()]
    assert M.plan(settled, pins) == M.plan(_clean(), pins)


def test_ours_is_skipped_and_any_other_state_is_left_alone():
    rows = (
        _rows(CPI, 2)
        + [_row("a", CPI, quar=True, reason=M.REASON_CPI)]
        + [_row("b", CPI, quar=True, reason="another reason")]
        + [_row("c", CPI, quar=True, reason=M.REASON_FED)]  # the other group's reason
        + [_row("d", CPI, quar=False, reason="stale reason")]
    )
    p = M.plan(rows, _pins(rows))
    assert p["already"] == ["a"]
    assert [pid for pid, _w in p["other_reason"]] == ["b", "c", "d"]
    assert p["quarantine"] == [(CPI, M.REASON_CPI, [f"{CPI}-0000", f"{CPI}-0001"])]


# --- pin files --------------------------------------------------------------------------


def _write(tmp_path, doc, name="p.json"):
    path = tmp_path / name
    path.write_text(json.dumps(doc))
    return path


def _doc(contracts, cutoff="2026-10-18T21:19:29Z"):
    return {
        "cutoff": cutoff,
        "contracts": {
            c: {"count": len(ids), "digest": M.ids_digest(ids), "ids": sorted(ids)}
            for c, ids in contracts.items()
        },
    }


def test_a_valid_pin_file_loads(tmp_path):
    pins = M.load_pins(_write(tmp_path, _doc({CPI: ["x", "y"]})))
    assert pins.cutoff == CUTOFF and pins.contracts == {CPI: frozenset({"x", "y"})}


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda d: d["contracts"][CPI].update(count=3), "count"),
        (lambda d: d["contracts"][CPI].update(digest="0" * 64), "digest"),
        (lambda d: d["contracts"][CPI].update(ids=["x", "x"], count=2), "count"),
        (lambda d: d.update(cutoff="2026-10-18T21:19:29"), "timezone"),
        (lambda d: d.update(contracts={"KXGDP-26JUL30-T1.5": d["contracts"][CPI]}), "scope"),
        (lambda d: d.update(contracts={}), "no contracts"),
        (lambda d: d.pop("cutoff"), "not a pin file"),
    ],
)
def test_an_invalid_pin_file_refuses(tmp_path, mutate, match):
    doc = _doc({CPI: ["x", "y"]})
    mutate(doc)
    with pytest.raises(M.PinError, match=match):
        M.load_pins(_write(tmp_path, doc))


def test_a_re_pin_may_only_add_rows_at_a_later_cutoff():
    base = M.Pins(CUTOFF, {CPI: frozenset({"a", "b"})})
    later = CUTOFF + timedelta(hours=3)
    assert M.baseline_problems(M.Pins(later, {CPI: frozenset({"a", "b", "c"})}), base) == []
    assert M.baseline_problems(M.Pins(later, {CPI: frozenset({"a"})}), base) == [
        f"{CPI}: 1 baseline row(s) not pinned"
    ]
    assert M.baseline_problems(M.Pins(BEFORE, {CPI: frozenset({"a", "b"})}), base) == [
        f"cutoff {BEFORE.isoformat()} is before the baseline's"
    ]


# --- control flow -----------------------------------------------------------------------


def _step(sql):
    if "set_config" in sql:
        return "timeout"
    if sql.lstrip().startswith("LOCK TABLE"):
        return "table_lock"
    if "pg_stat_activity" in sql:
        return "old_xacts"
    if "FOR UPDATE" in sql:
        return "row_lock"
    return sql.split()[0].lower()


class _Cursor:
    def __init__(self, db):
        self.db, self.rowcount, self._rows = db, 0, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.db.calls.append(sql.split()[0])
        self.db.steps.append(_step(sql))
        self.db.params.append(params)
        if sql.lstrip().startswith("LOCK TABLE"):
            if self.db.table_lock_error is not None:
                raise self.db.table_lock_error
        elif "pg_stat_activity" in sql:
            self._rows = self.db.old_xacts
        elif "FOR UPDATE" in sql:
            if self.db.lock_error is not None:
                raise self.db.lock_error
            self._rows = self.db.locked_rows
        elif sql.lstrip().startswith("UPDATE"):
            ids = params[1] if "quarantined = TRUE" in sql else params[0]
            self.rowcount = len(ids) - self.db.short_by
            self.db.updated.append(("q" if "quarantined = TRUE" in sql else "r", len(ids)))

    def fetchall(self):
        return self._rows


class _DB:
    def __init__(self, rows, locked_rows=None):
        self.rows = rows
        self.locked_rows = rows if locked_rows is None else locked_rows
        self.calls: list[str] = []
        self.updated: list[tuple[str, int]] = []
        self.short_by = 0
        self.lock_error: Exception | None = None
        self.table_lock_error: Exception | None = None
        self.old_xacts: list[tuple[Any, ...]] = []
        self.steps: list[str] = []
        self.params: list[Any] = []

    def fetch_all(self, _sql, _params):
        return self.rows

    @contextmanager
    def transaction(self):
        class _Conn:
            def cursor(inner):  # noqa: N805
                return _Cursor(self)

        yield _Conn()


def _run(db, *, apply, pins=None, baseline=None):
    pins = pins or _pins(_clean())
    return M.run(db, apply=apply, pins=pins, baseline=baseline or pins)


def test_the_dry_run_writes_nothing():
    db = _DB(_clean())
    assert _run(db, apply=False) == 0
    assert db.calls == [] and db.updated == []


def test_apply_writes_each_contract_once():
    db = _DB(_clean())
    assert _run(db, apply=True) == 0
    assert db.updated == [("q", 3), ("q", 4)]


def test_an_idempotent_rerun_writes_nothing():
    pins = _pins(_clean())
    done = [r[:3] + (True, M.reason_for(r[1])) + r[5:] for r in _clean()]
    db = _DB(done)
    assert M.plan(done, pins)["already"] and not M.plan(done, pins)["quarantine"]
    assert _run(db, apply=True, pins=pins) == 0
    assert db.updated == [] and "UPDATE" not in db.calls


def test_a_late_row_refuses_before_any_write(capsys):
    db = _DB(_clean() + [_row("late", FED, created=AFTER)])
    assert _run(db, apply=True) == 1
    assert db.updated == [] and db.calls == []
    assert "after cutoff  late" in capsys.readouterr().out


def test_pins_that_drop_a_baseline_row_refuse_before_reading_the_database():
    db = _DB(_clean())
    base = _pins(_clean())
    fewer = M.Pins(CUTOFF, {**base.contracts, CPI: frozenset(list(base.contracts[CPI])[:2])})
    assert _run(db, apply=True, pins=fewer, baseline=base) == 1
    assert db.updated == []


def test_apply_refuses_when_an_update_touches_fewer_rows_than_planned():
    db = _DB(_clean())
    db.short_by = 1
    with pytest.raises(RuntimeError, match="touched 2 rows, planned 3"):
        _run(db, apply=True)


def test_apply_refuses_when_the_locked_plan_differs():
    db = _DB(_clean(), locked_rows=_clean() + [_row("late", FED, created=AFTER)])
    with pytest.raises(RuntimeError, match="plan changed"):
        _run(db, apply=True)
    assert db.updated == []


def test_a_lock_timeout_is_a_refusal():
    class _Locked(Exception):
        pgcode = "55P03"

    db = _DB(_clean())
    db.lock_error = _Locked()
    with pytest.raises(RuntimeError, match="could not lock"):
        _run(db, apply=True)
    assert db.updated == []


def test_apply_blocks_writers_and_checks_old_transactions_before_the_re_plan():
    # F1 (verify 2026-10-18): created_at is the WRITER's transaction start and a FOR UPDATE
    # cannot see an uncommitted insert, so the re-plan alone missed a row whose transaction
    # began before the cutoff and committed after the apply.
    db = _DB(_clean())
    assert _run(db, apply=True) == 0
    assert db.steps == ["timeout", "table_lock", "old_xacts", "row_lock", "update", "update"]
    assert db.params[db.steps.index("old_xacts")] == (CUTOFF,)


def test_an_open_transaction_from_before_the_cutoff_refuses_before_the_re_plan():
    db = _DB(_clean())
    db.old_xacts = [(4242, BEFORE, "idle in transaction")]
    with pytest.raises(RuntimeError, match="began at or before the cutoff.*pid 4242"):
        _run(db, apply=True)
    assert db.updated == [] and "row_lock" not in db.steps


def test_a_table_lock_timeout_is_a_refusal():
    class _Locked(Exception):
        pgcode = "55P03"

    db = _DB(_clean())
    db.table_lock_error = _Locked()
    with pytest.raises(RuntimeError, match="could not lock"):
        _run(db, apply=True)
    assert db.updated == [] and "row_lock" not in db.steps


def test_the_write_time_sql_waits_out_writers_and_names_every_old_transaction():
    assert " ".join(M._TABLE_LOCK_SQL.split()) == "LOCK TABLE alpha_event_ledger IN SHARE MODE"
    sql = " ".join(M._OLD_XACT_SQL.split())
    for clause in (
        "FROM pg_stat_activity",
        "pid <> pg_backend_pid()",
        "datname = current_database()",
        "backend_type = 'client backend'",
        "xact_start <= %s",
        "state IS NULL",  # a session this role may not see is not proven idle
    ):
        assert clause in sql, clause


def test_the_procedure_makes_the_rerun_and_verify_required_steps():
    doc = " ".join(M.__doc__.split())
    assert "REQUIRED" in doc and "verify_quar.sh" in doc
    assert "the FOR UPDATE re-plan catches the rest" not in SCRIPT.read_text()


# --- restore ----------------------------------------------------------------------------


def _ours():
    return [(r[0], r[1], True, M.reason_for(r[1])) for r in _clean()]


def test_restore_dry_run_writes_nothing():
    db = _DB(_ours())
    assert M.restore(db, apply=False) == 0
    assert db.calls == [] and db.updated == []


def test_restore_reverses_every_row_by_reason_settled_or_not():
    db = _DB(_ours())
    assert M.restore(db, apply=True) == 0
    assert db.updated == [("r", 3), ("r", 4)]


def test_restore_refuses_a_reason_on_the_wrong_series():
    rows = _ours() + [("x", CPI, True, M.REASON_FED)]
    db = _DB(rows)
    assert M.restore(db, apply=True) == 1
    assert db.updated == []


def test_restore_refuses_when_the_locked_plan_differs():
    db = _DB(_ours(), locked_rows=_ours()[1:])
    with pytest.raises(RuntimeError, match="plan changed"):
        M.restore(db, apply=True)
    assert db.updated == []


def test_the_restore_sql_is_keyed_on_ids_and_reason_and_never_on_open_state():
    sql = " ".join(M._RESTORE_SQL.split())
    assert "prediction_id::text = ANY(%s)" in sql and "quarantine_reason = %s" in sql
    assert "settled_at" not in sql and "outcome" not in sql


def test_the_quarantine_sql_re_asserts_scope_cutoff_and_empty_state():
    sql = " ".join(M._QUARANTINE_SQL.split())
    for clause in (
        "prediction_id::text = ANY(%s)",
        "contract_id = %s",
        "NOT COALESCE(is_backtest, FALSE)",
        "created_at <= %s",
        "NOT COALESCE(quarantined, FALSE)",
        "quarantine_reason IS NULL",
    ):
        assert clause in sql, clause
    assert "settled_at" not in sql  # open rows are not required to stay open


# --- measure ----------------------------------------------------------------------------


class _MeasureDB(_DB):
    def __init__(self, rows, now):
        super().__init__(rows)
        self.now = now

    def fetch_one(self, _sql):
        return (self.now,)


def test_measure_writes_a_pin_file_that_loads_and_excludes_late_rows(tmp_path):
    rows = _clean() + [_row("late", FED, created=AFTER)]
    out = tmp_path / "pins.json"
    db = _MeasureDB(rows, now=CUTOFF + timedelta(hours=1))
    assert M.measure(db, cutoff=CUTOFF, out=out) == 0
    assert M.load_pins(out) == _pins(_clean())
    assert db.updated == []


def test_measure_refuses_a_cutoff_too_close_to_now(tmp_path):
    db = _MeasureDB(_clean(), now=CUTOFF + timedelta(seconds=30))
    assert M.measure(db, cutoff=CUTOFF, out=tmp_path / "p.json") == 1
    assert not (tmp_path / "p.json").exists()


def test_measure_never_overwrites(tmp_path):
    out = tmp_path / "p.json"
    out.write_text("keep")
    db = _MeasureDB(_clean(), now=CUTOFF + timedelta(hours=1))
    assert M.measure(db, cutoff=CUTOFF, out=out) == 1
    assert out.read_text() == "keep"


def test_main_rejects_measure_with_apply():
    with pytest.raises(SystemExit):
        M.main(["--measure", "--apply", "--cutoff", "2026-10-18T21:19:29Z", "--out", "x"])
