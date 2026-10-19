"""Real Postgres for the #2593/#2594 economics quarantine, driven through ``main()``.

The scope predicate (``~`` on the KXCPI -T / KXFEDDECISION patterns, ``is_backtest``,
``domain``), the cutoff, the idempotent rerun and the reason-keyed restore are SQL.
A unit double can only confirm the shape it was taught, so they are checked here on
seeded rows next to over-capture controls that must come through untouched.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "quarantine_economics_cpi_fed_2593_2594.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("_q_econ_2593_integ", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # the script's dataclass resolves its module by name
    spec.loader.exec_module(mod)
    return mod


M = _load()

_INSERT = (
    "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, strategy, "
    " contract_id, predicted_prob, predicted_at, is_backtest, created_at, settled_at, outcome, "
    " quarantined, quarantine_reason, side_known) "
    "VALUES (%s, %s, 1, %s, 'directional', %s, 0.5, %s, %s, %s, %s, %s, %s, %s, TRUE)"
)

# (contract_id, domain, is_backtest, settled, quarantined, reason): in scope, then controls.
IN_SCOPE = [
    ("KXCPI-26AUG-T0.2", "economics", False, True, False, None),
    ("KXCPI-26AUG-T0.2", "economics", False, True, False, None),
    ("KXCPI-26OCT-T0.1", "economics", False, False, False, None),
    ("KXFEDDECISION-26JUL-H0", "economics", False, True, False, None),
    ("KXFEDDECISION-26OCT-H0", "economics", False, False, False, None),
    ("KXFEDDECISION-26DEC-H25", "economics", False, False, False, None),
]
CONTROLS = [
    ("KXGDP-26JUL30-T1.5", "economics", False, True, False, None),
    ("KXPAYROLLS-26JUL-T50000", "economics", False, True, False, None),
    ("KXCPIYOY-26AUG-T2.9", "economics", False, True, False, None),
    ("KXCPI-26AUG", "economics", False, True, False, None),
    ("KXCPI-26AUG-T0.3", "economics", True, True, False, None),  # backtest
    ("KXCPI-26AUG-T0.3", "crypto", False, True, False, None),  # other domain
    ("KXFEDDECISION-26SEP-H0", "weather", False, True, False, None),  # other domain
    ("KXGDP-26Q2-T1.5", "economics", False, True, True, "venue rule: another pass"),
]
# An in-scope row another pass already quarantined: reported, never written or restored.
OTHER_PASS = ("KXFEDDECISION-26SEP-H25", "economics", False, True, True, "another pass")


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase

        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {exc}")
    pre = inst.fetch_one(
        "SELECT count(*) FROM alpha_event_ledger WHERE " + M._SCOPE, M._SCOPE_PARAMS
    )
    if pre[0]:
        pytest.skip(f"{pre[0]} in-scope rows already exist; this test needs them absent")
    return inst


@pytest.fixture
def seeded(db):
    model_id = f"__itest_econ_2593_{uuid.uuid4().hex[:8]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'economics', 1, '/tmp/itest-econ-2593', 'candidate')",
        (model_id,),
    )
    now = db.fetch_one("SELECT now()")[0]
    created = now - timedelta(hours=1)
    ids: dict[str, list] = {"in": [], "ctl": [], "other": []}
    for i, (kind, spec) in enumerate(
        [("in", s) for s in IN_SCOPE] + [("ctl", s) for s in CONTROLS] + [("other", OTHER_PASS)]
    ):
        cid, domain, bt, settled, quar, reason = spec
        pid = str(uuid.uuid4())
        db.execute(
            _INSERT,
            (
                pid,
                model_id,
                domain,
                cid,
                created - timedelta(minutes=i),
                bt,
                created,
                created if settled else None,
                True if settled else None,
                quar,
                reason,
            ),
        )
        ids[kind].append(pid)
    try:
        yield {"model_id": model_id, "ids": ids, "now": now}
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def _state(db, ids):
    rows = db.fetch_all(
        "SELECT prediction_id::text, COALESCE(quarantined, FALSE), quarantine_reason "
        "FROM alpha_event_ledger WHERE prediction_id::text = ANY(%s)",
        (ids,),
    )
    return {r[0]: (r[1], r[2]) for r in rows}


def test_measure_dry_run_apply_rerun_late_row_and_restore(db, seeded, tmp_path, monkeypatch):
    ids, model_id = seeded["ids"], seeded["model_id"]
    pins = tmp_path / "pins.json"
    cutoff = (seeded["now"] - timedelta(minutes=10)).isoformat()
    assert M.main(["--measure", "--cutoff", cutoff, "--out", str(pins)]) == 0
    loaded = M.load_pins(pins)
    assert sorted(i for v in loaded.contracts.values() for i in v) == sorted(
        ids["in"] + ids["other"]
    )
    monkeypatch.setattr(M, "BASELINE_PATH", pins)

    controls_before = _state(db, ids["ctl"])
    other_before = _state(db, ids["other"])

    assert M.main([]) == 0  # dry run
    assert all(v == (False, None) for v in _state(db, ids["in"]).values())

    assert M.main(["--apply"]) == 0
    after = _state(db, ids["in"])
    for pid, (cid, *_rest) in zip(ids["in"], IN_SCOPE, strict=True):
        assert after[pid] == (True, M.reason_for(cid)), cid
    assert _state(db, ids["ctl"]) == controls_before
    assert _state(db, ids["other"]) == other_before

    assert M.main(["--apply"]) == 0  # idempotent
    assert _state(db, ids["in"]) == after

    # A row written after the cutoff refuses until the operator re-pins.
    late = str(uuid.uuid4())
    db.execute(
        _INSERT,
        (
            late,
            model_id,
            "economics",
            "KXFEDDECISION-26OCT-H0",
            seeded["now"],
            False,
            seeded["now"],
            None,
            None,
            False,
            None,
        ),
    )
    assert M.main(["--apply"]) == 1
    assert _state(db, [late]) == {late: (False, None)}
    db.execute("DELETE FROM alpha_event_ledger WHERE prediction_id = %s", (late,))

    # An open row settles while quarantined (the forecast sweep): restore is still exact.
    db.execute(
        "UPDATE alpha_event_ledger SET settled_at = now(), outcome = FALSE "
        "WHERE prediction_id = %s",
        (ids["in"][2],),
    )
    assert M.main(["--restore"]) == 0
    assert _state(db, ids["in"]) == after
    assert M.main(["--restore", "--apply"]) == 0
    assert all(v == (False, None) for v in _state(db, ids["in"]).values())
    assert _state(db, ids["ctl"]) == controls_before
    assert _state(db, ids["other"]) == other_before


def _late_insert(cur, model_id, created_at=None):
    """An in-scope Fed row from a concurrent writer (default created_at = its xact start)."""
    pid = str(uuid.uuid4())
    cols = "prediction_id, model_id, model_version, domain, strategy, contract_id, "
    cols += "predicted_prob, predicted_at, is_backtest, side_known"
    vals = (
        "%s, %s, 1, 'economics', 'directional', 'KXFEDDECISION-26OCT-H0', 0.5, now(), FALSE, TRUE"
    )
    params: tuple = (pid, model_id)
    if created_at is not None:
        cols, vals, params = cols + ", created_at", vals + ", %s", params + (created_at,)
    cur.execute(f"INSERT INTO alpha_event_ledger ({cols}) VALUES ({vals})", params)
    return pid


def _pin_now(db, tmp_path, monkeypatch, cutoff):
    monkeypatch.setattr(M, "MIN_CUTOFF_AGE", timedelta(0))
    monkeypatch.setattr(M, "LOCK_TIMEOUT", "1s")
    pins = tmp_path / "pins.json"
    assert M.main(["--measure", "--cutoff", cutoff.isoformat(), "--out", str(pins)]) == 0
    monkeypatch.setattr(M, "BASELINE_PATH", pins)
    return pins


def test_a_writer_transaction_open_since_before_the_cutoff_refuses_the_apply(
    db, seeded, tmp_path, monkeypatch, capsys
):
    """F1 / G4: the writer's transaction begins BEFORE the cutoff and inserts AFTER the pins,
    so its row carries a pre-cutoff created_at that no FOR UPDATE re-plan could see. Before
    the insert, the open transaction refuses; after it, the table lock does."""
    ids, model_id = seeded["ids"], seeded["model_id"]
    with db.transaction() as writer:
        with writer.cursor() as cur:
            cur.execute("SELECT now()")
            began = cur.fetchone()[0]
            _pin_now(db, tmp_path, monkeypatch, began + timedelta(milliseconds=1))
            capsys.readouterr()
            assert M.main(["--apply"]) == 1  # nothing inserted yet: the old transaction
            assert "1 open transaction(s) began at or before the cutoff" in capsys.readouterr().err
            cur.execute("SELECT pg_sleep(0.05)")
            late = _late_insert(cur, model_id)
            assert M.main(["--apply"]) == 1  # was rc 0, "quarantined 6 row(s)"
            assert "could not lock the table" in capsys.readouterr().err
    assert all(v == (False, None) for v in _state(db, ids["in"]).values())
    assert _state(db, [late]) == {late: (False, None)}
    created = db.fetch_one(
        "SELECT created_at FROM alpha_event_ledger WHERE prediction_id = %s", (late,)
    )[0]
    assert created <= began + timedelta(milliseconds=1)  # the row the pins should hold
    assert M.main([]) == 1  # and the dry run now names it


def test_an_uncommitted_pre_cutoff_insert_refuses_the_apply(
    db, seeded, tmp_path, monkeypatch, capsys
):
    """F1 / G3: an uncommitted insert with a pre-cutoff created_at, from a transaction that
    began after the cutoff. The table SHARE lock waits it out and refuses."""
    ids, model_id = seeded["ids"], seeded["model_id"]
    cutoff = db.fetch_one("SELECT now()")[0]
    _pin_now(db, tmp_path, monkeypatch, cutoff)
    with db.transaction() as writer:
        with writer.cursor() as cur:
            cur.execute("SELECT pg_sleep(0.05)")
            late = _late_insert(cur, model_id, created_at=cutoff - timedelta(minutes=1))
            capsys.readouterr()
            assert M.main(["--apply"]) == 1  # was rc 0
            assert "could not lock the table" in capsys.readouterr().err
    assert all(v == (False, None) for v in _state(db, ids["in"]).values())
    assert _state(db, [late]) == {late: (False, None)}
    assert M.main([]) == 1


def test_a_session_a_non_superuser_cannot_see_still_refuses(db):
    """A3 (E3): to a role without pg_read_all_stats, every other session's backend_type,
    state and xact_start read NULL, so ``backend_type = 'client backend'`` dropped an open
    pre-cutoff transaction before ``state IS NULL`` could refuse it."""
    import psycopg2

    role = f"itest_econ_2593_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    with db.transaction() as admin:
        with admin.cursor() as cur:
            cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
            if not cur.fetchone()[0]:
                pytest.skip("needs a superuser to create the non-superuser role")
            cur.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER PASSWORD %s", (password,))
            params = admin.get_dsn_parameters()
    try:
        with db.transaction() as old:
            with old.cursor() as cur:
                cur.execute("SELECT pg_backend_pid(), now()")
                old_pid, began = cur.fetchone()
                cutoff = began + timedelta(milliseconds=1)
                low = psycopg2.connect(
                    host=params["host"],
                    port=params["port"],
                    dbname=params["dbname"],
                    user=role,
                    password=password,
                )
                try:
                    with low.cursor() as lcur:
                        lcur.execute(
                            "SELECT pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')"
                        )
                        assert lcur.fetchone()[0] is False
                        lcur.execute(
                            "SELECT backend_type, state, xact_start FROM pg_stat_activity "
                            "WHERE pid = %s",
                            (old_pid,),
                        )
                        assert lcur.fetchone() == (None, None, None)  # the E3 shape
                        lcur.execute(M._OLD_XACT_SQL, (cutoff,))
                        pids = [r[0] for r in lcur.fetchall()]
                finally:
                    low.close()
        assert old_pid in pids  # was []: the guard never fired for this role
    finally:
        with db.transaction() as admin:
            with admin.cursor() as cur:
                cur.execute(f"DROP ROLE IF EXISTS {role}")


def test_restore_refuses_a_foreign_domain_row_carrying_this_scripts_reason(db, seeded, capsys):
    """A8 (E4): the restore scan filtered ``domain = economics``, so a crypto row carrying
    REASON_CPI was never fetched and --restore exited 0 on rows it could not have written."""
    ids, model_id, now = seeded["ids"], seeded["model_id"], seeded["now"]
    foreign = str(uuid.uuid4())
    db.execute(
        _INSERT,
        (
            foreign,
            model_id,
            "crypto",
            "KXCPI-26AUG-T0.2",
            now - timedelta(hours=2),
            False,
            now,
            now,
            True,
            True,
            M.REASON_CPI,
        ),
    )
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = ANY(%s::uuid[])",
        (M.REASON_CPI, [i for i in ids["in"][:2]]),
    )
    before = _state(db, ids["in"] + [foreign])
    capsys.readouterr()
    assert M.main(["--restore"]) == 1  # was 0
    assert f"row {foreign} is outside domain economics" in capsys.readouterr().out
    assert M.main(["--restore", "--apply"]) == 1
    assert _state(db, ids["in"] + [foreign]) == before
