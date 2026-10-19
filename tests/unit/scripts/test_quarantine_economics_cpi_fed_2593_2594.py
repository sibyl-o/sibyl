"""scripts/quarantine_economics_cpi_fed_2593_2594.py: the committed baseline, the pins, the
classifier, the dry-run / refuse / apply / restore control flow, and the re-plan inside
the write transaction. The SQL itself is driven against a real server in
``tests/integration/test_quarantine_economics_cpi_fed_2593_2594_pg.py``."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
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
    assert spec and spec.loader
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
    assert [pid for pid, _w in p["other_reason"]] == ["b", "c"]
    # A1 (adjudication r1): an UNquarantined row that carries a reason is a half-state no
    # pass of this script can write or skip; it refuses instead of being reported.
    assert p["broken"] == [(CPI, "row d is unquarantined but carries a reason: 'stale reason'")]
    assert p["quarantine"] == [(CPI, M.REASON_CPI, [f"{CPI}-0000", f"{CPI}-0001"])]


@pytest.mark.parametrize("reason", ["stale reason", M.REASON_CPI, M.REASON_FED, ""])
def test_an_unquarantined_row_with_any_reason_is_broken(reason):
    rows = _clean() + [_row("d", CPI, quar=False, reason=reason)]
    p = M.plan(rows, _pins(rows))
    assert [c for c, _w in p["broken"]] == [CPI]
    assert p["other_reason"] == []


@pytest.mark.parametrize(
    "state",
    [
        (True, "another reason"),
        (True, M.REASON_FED),
        (True, None),
    ],
)
def test_a_quarantined_row_in_another_state_stays_report_only(state):
    # Must-survive control for A1: an already-quarantined row is never broken.
    rows = _clean() + [_row("b", CPI, quar=state[0], reason=state[1])]
    p = M.plan(rows, _pins(rows))
    assert p["broken"] == [] and [pid for pid, _w in p["other_reason"]] == ["b"]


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
    def __init__(self, rows, locked_rows=None, now=CUTOFF + timedelta(hours=1)):
        self.rows = rows
        self.now = now
        self.reads = 0
        self.locked_rows = rows if locked_rows is None else locked_rows
        self.calls: list[str] = []
        self.updated: list[tuple[str, int]] = []
        self.short_by = 0
        self.lock_error: Exception | None = None
        self.table_lock_error: Exception | None = None
        self.old_xacts: list[tuple[Any, ...]] = []
        self.steps: list[str] = []
        self.params: list[Any] = []
        self.fetch_params: list[Any] = []

    def fetch_all(self, _sql, params):
        self.reads += 1
        self.fetch_params.append(params)
        return self.rows

    def fetch_one(self, sql, _params=None):
        assert " ".join(sql.split()) == "SELECT now()", sql
        return (self.now,)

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


def test_apply_refuses_an_unquarantined_row_that_carries_a_reason(capsys):
    # A1 (E1): this printed "APPLIED: quarantined 7 row(s)." with rc 0 and left row d clean.
    rows = _clean() + [_row("d", CPI, quar=False, reason="stale reason")]
    db = _DB(rows)
    assert _run(db, apply=True, pins=_pins(rows)) == 1
    assert db.updated == [] and db.calls == []
    out = capsys.readouterr().out
    assert "REFUSED" in out and "APPLIED" not in out


@pytest.mark.parametrize(
    ("age", "rc"),
    [
        (timedelta(seconds=60), 0),  # exactly MIN_CUTOFF_AGE old: accepted
        (timedelta(seconds=59, microseconds=999000), 1),
        (timedelta(0), 1),
        (-timedelta(hours=1), 1),  # a cutoff in the future
    ],
)
@pytest.mark.parametrize("apply", [False, True])
def test_run_refuses_a_cutoff_younger_than_min_cutoff_age(capsys, age, rc, apply):
    # A4: a hand-built pin with a future or < 60s-old cutoff gave APPLIED.
    db = _DB(_clean(), now=CUTOFF + age)
    assert _run(db, apply=apply) == rc
    if rc:
        assert db.reads == 0 and db.calls == [] and db.updated == []
        assert "is not 0:01:00 before the server's now()" in capsys.readouterr().out
    else:
        assert db.reads == 1
        assert db.updated == ([("q", 3), ("q", 4)] if apply else [])


def test_run_checks_the_age_of_the_re_pin_cutoff_not_the_baselines():
    base = _pins(_clean())
    later = M.Pins(CUTOFF + timedelta(hours=1), base.contracts)
    db = _DB(_clean(), now=later.cutoff + timedelta(seconds=30))
    assert M.run(db, apply=True, pins=later, baseline=base) == 1
    assert db.reads == 0 and db.updated == []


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
        # A3 (E3): a role that cannot see a session reads its backend_type as NULL too.
        "AND (backend_type = 'client backend' OR backend_type IS NULL)",
        "xact_start <= %s",
        "state IS NULL",  # a session this role may not see is not proven idle
    ):
        assert clause in sql, clause


def test_the_procedure_makes_the_rerun_and_verify_required_steps():
    doc = " ".join(M.__doc__.split())
    assert "REQUIRED" in doc and "run the read-only scripts/" + VERIFY.name in doc
    assert "verify_quar.sh" not in doc  # the uncommitted handoff name
    assert "the FOR UPDATE re-plan catches the rest" not in SCRIPT.read_text()


VERIFY = SCRIPT.with_name("verify_quarantine_economics_cpi_fed_2593_2594.sh")


def test_the_required_verify_script_is_in_the_repo_read_only_and_on_the_same_scope():
    # A6 (E5): the docstring made verify_quar.sh REQUIRED while it lived only in a
    # gitignored handoff directory.
    text = VERIFY.read_text()
    sql = text.upper()
    for verb in ("UPDATE ", "INSERT ", "DELETE ", "TRUNCATE", "ALTER ", "DROP "):
        assert verb not in sql, verb
    assert f"contract_id ~ '{M.CPI_PATTERN}'" in text
    assert f"contract_id ~ '{M.FED_PATTERN}'" in text
    assert "NOT COALESCE(is_backtest,false)" in text
    assert "LIKE 'economics #2593/#2594: %'" in text
    # A7 (E2): a failed query or a non-zero "expect 0" count must fail the script.
    assert "\nset -euo pipefail\n" in text
    assert "psql -v ON_ERROR_STOP=1 " in text


_STUB_DOCKER = r"""#!/usr/bin/env bash
d="$STUB_DIR"
n=$(( $(cat "$d/n" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$d/n"
printf '%s\n' "$*" >> "$d/calls"
if [ "${STUB_FAILAT:-0}" = "$n" ]; then
  echo 0  # a count on stdout, yet the command failed: only the exit code can tell
  echo "ERROR:  relation does not exist" >&2
  exit 1
fi
v="STUB_OUT_$n"
echo "${!v:-0}"
"""


def _run_verify(tmp_path, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(_STUB_DOCKER)
    stub.chmod(0o755)
    full = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    full |= {"STUB_DIR": str(tmp_path), **env}
    proc = subprocess.run(
        ["bash", str(VERIFY)], env=full, capture_output=True, text=True, timeout=30
    )
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    return proc, calls


def test_the_verify_script_passes_when_every_expect_zero_count_is_zero(tmp_path):
    proc, calls = _run_verify(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(calls) == 4 and all("-v ON_ERROR_STOP=1 " in c for c in calls), calls
    assert "MISMATCH" not in proc.stdout


@pytest.mark.parametrize("failat", [1, 2, 3, 4])
def test_the_verify_script_fails_when_any_query_fails(tmp_path, failat):
    # A7 (E2): failat=2 gave rc 0 with the ERROR under the "expect 0" heading.
    proc, calls = _run_verify(tmp_path, STUB_FAILAT=str(failat))
    assert proc.returncode != 0, proc.stdout
    assert len(calls) == failat  # it stops at the failed query


@pytest.mark.parametrize("call", [2, 4])
def test_the_verify_script_fails_on_a_non_zero_expect_zero_count(tmp_path, call):
    proc, calls = _run_verify(tmp_path, **{f"STUB_OUT_{call}": "1"})
    assert proc.returncode != 0, proc.stdout
    assert "MISMATCH: expected 0, got 1" in proc.stdout
    assert len(calls) == call


@pytest.mark.parametrize("call", [1, 3])
def test_the_verify_script_does_not_assert_on_the_report_only_queries(tmp_path, call):
    # Controls: the in-scope breakdown and the economics total are reports, not checks.
    proc, _calls = _run_verify(tmp_path, **{f"STUB_OUT_{call}": "7"})
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- restore ----------------------------------------------------------------------------


def _ours():
    # (prediction_id, contract_id, quarantined, reason, is_backtest, domain)
    return [(r[0], r[1], True, M.reason_for(r[1]), False, M.DOMAIN) for r in _clean()]


def test_restore_dry_run_writes_nothing():
    db = _DB(_ours())
    assert M.restore(db, apply=False) == 0
    assert db.calls == [] and db.updated == []


def test_restore_reverses_every_row_by_reason_settled_or_not():
    db = _DB(_ours())
    assert M.restore(db, apply=True) == 0
    assert db.updated == [("r", 3), ("r", 4)]


def test_restore_refuses_a_reason_on_the_wrong_series():
    rows = _ours() + [("x", CPI, True, M.REASON_FED, False, M.DOMAIN)]
    db = _DB(rows)
    assert M.restore(db, apply=True) == 1
    assert db.updated == []


@pytest.mark.parametrize(
    ("row", "why"),
    [
        (("bt", CPI, True, M.REASON_CPI, True, M.DOMAIN), "row bt is a backtest row"),
        (
            ("half", CPI, False, M.REASON_CPI, False, M.DOMAIN),
            "row half carries the reason unquarantined",
        ),
        # A8 (E4): a row outside economics carrying this script's reason (it never writes one).
        (
            ("pol", CPI, True, M.REASON_CPI, False, "politics"),
            "row pol is outside domain economics",
        ),
        # The domain refusal comes first, whatever else is wrong with the row.
        (
            ("pol", CPI, False, M.REASON_FED, True, "politics"),
            "row pol is outside domain economics",
        ),
    ],
)
def test_restore_refuses_a_row_this_script_could_not_have_written(capsys, row, why):
    # A2 (E2): restore counted and cleared a row that was never quarantined, and a backtest
    # row carrying the reason (_QUARANTINE_SQL can write neither).
    db = _DB(_ours() + [row])
    assert M.plan_restore(_ours() + [row])["broken"] == [(CPI, why)]
    assert M.restore(db, apply=True) == 1
    assert db.updated == [] and db.calls == []
    assert "REFUSED" in capsys.readouterr().out


def test_the_restore_sql_reads_and_re_asserts_quarantined_and_not_backtest():
    check = " ".join(M._RESTORE_CHECK_SQL.split())
    assert (
        "COALESCE(quarantined, FALSE), quarantine_reason, COALESCE(is_backtest, FALSE), domain"
        in check
    )
    sql = " ".join(M._RESTORE_SQL.split())
    assert "AND COALESCE(quarantined, FALSE) AND NOT COALESCE(is_backtest, FALSE)" in sql
    assert "AND domain = %s AND contract_id = %s" in sql  # the write stays pinned to economics


def test_the_restore_scan_reads_every_domain():
    # A8 (E4): the scan filtered domain = economics, so a foreign row never reached plan_restore.
    for text in (M._RESTORE_CHECK_SQL, M._RESTORE_LOCK_SQL):
        where = " ".join(text.split()).split(" WHERE ", 1)[1]
        assert where.startswith("quarantine_reason = ANY(%s)"), where
        assert "domain" not in where, where
    db = _DB(_ours())
    assert M.restore(db, apply=True) == 0
    assert db.fetch_params == [(list(M.REASONS),)]
    assert db.params[1] == (list(M.REASONS),)  # the FOR UPDATE re-read, after lock_timeout


def test_restore_refuses_a_foreign_domain_row_carrying_this_scripts_reason(capsys):
    rows = _ours() + [("pol", CPI, True, M.REASON_CPI, False, "politics")]
    db = _DB(rows)
    assert M.restore(db, apply=True) == 1
    assert db.updated == [] and db.calls == []
    out = capsys.readouterr().out
    assert "BROKEN " + CPI + ": row pol is outside domain economics" in out
    assert "REFUSED" in out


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


def _MeasureDB(rows, now):  # noqa: N802
    return _DB(rows, now=now)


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


@pytest.mark.parametrize(
    ("age", "rc"),
    [
        (timedelta(seconds=60), 0),  # A5: exactly MIN_CUTOFF_AGE old is accepted
        (timedelta(seconds=59, microseconds=999000), 1),
    ],
)
def test_measure_pins_the_cutoff_age_from_both_sides(tmp_path, age, rc):
    out = tmp_path / "p.json"
    db = _MeasureDB(_clean(), now=CUTOFF + age)
    assert M.measure(db, cutoff=CUTOFF, out=out) == rc
    assert out.exists() == (rc == 0)


def test_measure_pins_a_row_created_exactly_at_the_cutoff(tmp_path):
    # A5: measure's ``created_at <= cutoff`` from the equal side.
    rows = _clean() + [_row("edge", FED, created=CUTOFF)]
    out = tmp_path / "pins.json"
    assert M.measure(_MeasureDB(rows, now=CUTOFF + timedelta(hours=1)), cutoff=CUTOFF, out=out) == 0
    assert "edge" in M.load_pins(out).contracts[FED]


def test_measure_never_overwrites(tmp_path):
    out = tmp_path / "p.json"
    out.write_text("keep")
    db = _MeasureDB(_clean(), now=CUTOFF + timedelta(hours=1))
    assert M.measure(db, cutoff=CUTOFF, out=out) == 1
    assert out.read_text() == "keep"


def test_main_rejects_measure_with_apply():
    with pytest.raises(SystemExit):
        M.main(["--measure", "--apply", "--cutoff", "2026-10-18T21:19:29Z", "--out", "x"])
