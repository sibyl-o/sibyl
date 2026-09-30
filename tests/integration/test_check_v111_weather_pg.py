"""ADR-026 v1.1.1 probe: the family_run read, through REAL Postgres (PR-A rounds 3-7).

The probe reads every family_run row with NO cast, each carrying the database's
jsonb_typeof(reason_detail), and orders them in Python (rounds 4-6): a cast in SQL either
aborted the whole read on a malformed as_of (round 2) or, guarded, sorted the bad row
behind an older valid one, so the previous run's record read as current (round 3; GLM
F-1). A fake DB cannot run the SQL or report a jsonb type, so this runs the probe's own
read (:func:`read_run`) on Postgres, then its classifier.

Isolation: every test writes under its OWN bar digest and reads with it, so a real
family_run row in the database can neither be read nor make a test skip. No rows are
left behind: research_verdicts is append-only, so every row is inserted and read inside
ONE transaction on one borrowed connection, and ``get_connection`` rolls it back. A
rollback does not reset a sequence, so research_verdicts_verdict_id_seq advances.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

_REPO = Path(__file__).resolve().parents[2]


def _probe() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_v111_weather_pg", _REPO / "scripts" / "check_v111_weather.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = _probe()


@pytest.fixture(scope="module")
def sibyl_db():
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        if database.fetch_one_dict("SELECT 1 AS n") is None:
            pytest.skip("database returned no row")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    row = database.fetch_one_dict(
        "SELECT to_regclass('public.research_verdicts') IS NOT NULL AS present"
    )
    if not row or not row["present"]:
        pytest.skip("research_verdicts absent — run `alembic upgrade head`")
    yield database
    database.close()


class _Cursor:
    """The probe's ``db.fetch_all`` over one cursor, inside the test's transaction."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def fetch_all(self, sql: str, params: tuple = ()) -> list[Any]:
        self.cur.execute(sql, params)
        return self.cur.fetchall()


def _member() -> dict[str, Any]:
    return {"name": "a", "digest": "d-a", "status": "experimental", "n_scored_rounds": 3,
            "eligible_runs": 3,
            "judged": {"round_at": "", "method": "maxstat", "n_events": 25,
                       "coverage": [12, 12]}}  # fmt: skip


def _detail(as_of: str) -> dict[str, Any]:
    m = _member()
    m["judged"]["round_at"] = as_of
    return {"as_of": as_of, "k": 12, "family": [m]}


def _insert(cur: Any, digest: str, detail: Any, *,
            written_by: str = "auto:tournament") -> int:  # fmt: skip
    from psycopg2.extras import Json

    cur.execute(
        "INSERT INTO research_verdicts (subject_kind, subject_id, subject_fingerprint, domain, "
        "outcome, stage, reason_code, reason_detail, bar, idempotency_key, source, written_by, "
        "write_trigger) VALUES ('family_run', 'weather_logit_blend', %s, 'weather', "
        "'INSUFFICIENT', 'weekly_run', 'no_promotion', %s, %s, %s, 'tournament', %s, "
        "'test_check_v111_weather_pg') RETURNING verdict_id",
        (
            "f" * 64,
            Json(detail),
            Json({"bar_digest": digest}),
            f"test:{uuid.uuid4()}",
            written_by,
        ),  # fmt: skip
    )
    return cur.fetchone()[0]


def _classify(run: dict[str, Any], now: str) -> dict[str, Any]:
    return P.classify({**run, "registry": {"d-a": "experimental"}, "k_registry": 12,
                       "newest_weekly_run": None, "now": now})  # fmt: skip


#: The ONLY databases these tests may write to (rows are rolled back): the local dev test
#: database, and CI's throwaway integration service (.github/workflows/integration.yml:35
#: POSTGRES_DB and :46 DB_NAME, both sibyl_test). Named exactly, never a pattern such as
#: "*_test": the guard is what keeps these inserts off the real ledger.
TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})


def _not_a_test_database(name: Any) -> str | None:
    """Why ``name`` is not a database these tests may write to, or None."""
    if name in TEST_DATABASES:
        return None
    return f"run only against {' or '.join(sorted(TEST_DATABASES))}, not {name!r}"


def test_the_guard_admits_exactly_the_two_test_databases():
    """Not a database test: the guard's own contract, run wherever this module runs."""
    assert (
        _not_a_test_database("sibyl_gmk_test") is None
        and _not_a_test_database("sibyl_test") is None
    )
    for name in ("sibyl", "sibyl_gmk", "sibyl_prod_test", "sibyl_gmk_test_pconv", "", None):
        why = _not_a_test_database(name)
        assert why is not None and "sibyl_gmk_test or sibyl_test" in why, name


def _run(sibyl_db: Any, writes: list[tuple[Any, str]]) -> tuple[dict, list[int]]:
    """Insert ``writes`` (detail, written_by) in order under a fresh digest, read them
    back through the probe's own SQL, then roll everything back. Refused unless both the
    configured AND the connected database are one of TEST_DATABASES."""
    why = _not_a_test_database(os.environ.get("DB_NAME"))
    assert why is None, why
    digest = f"test-{uuid.uuid4().hex[:16]}"
    with sibyl_db.get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT current_database()")
        connected = _not_a_test_database(cur.fetchone()[0])
        assert connected is None, f"connected database: {connected}"
        ids = [_insert(cur, digest, d, written_by=w) for d, w in writes]
        run = P.read_run(_Cursor(cur), digest)
        conn.rollback()
    return run, ids


W = "auto:tournament"


def test_the_newest_run_by_as_of_is_read_whatever_the_write_order(sibyl_db):
    """Written newest-first, then an older run, then a non-writer's newer row: the run
    read is the newest by as_of among the writer's rows."""
    run, ids = _run(sibyl_db, [
        (_detail("2026-10-12T06:42:05+00:00"), W),
        (_detail("2026-10-05T06:42:03+00:00"), W),
        (_detail("2026-10-19T06:42:00+00:00"), "pytest"),  # not the writer
    ])  # fmt: skip
    assert run["corrupt_row"] is None
    assert run["row"]["verdict_id"] == ids[0]
    assert run["row"]["reason_detail"]["as_of"] == "2026-10-12T06:42:05+00:00"
    assert _classify(run, "2026-10-12T07:00:00+00:00")["m1"]["status"] == "PASS"


@pytest.mark.parametrize("bad", ["not-a-date", "2026-13-45T00:00:00+00:00",
                                 "2026-02-30T00:00:00+00:00", "2026-10-12T07:42:05+00:60",
                                 "2026-10-12T06:42:05Z"])  # fmt: skip
def test_a_malformed_newest_write_fails_naming_it_never_the_previous_run(sibyl_db, bad):
    """GLM F-1, through Postgres: run N-1 is valid and fresh, run N's as_of is malformed.
    The round-3 SQL sorted N to -infinity and read N-1 (PASS). Now N is named."""
    run, ids = _run(sibyl_db, [(_detail("2026-10-05T06:42:03+00:00"), W), (_detail(bad), W)])
    out = _classify(run, "2026-10-05T07:00:00+00:00")
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert f"verdict {ids[1]}" in out[m]["detail"] and bad in out[m]["detail"]
        assert f"verdict {ids[0]}" in out[m]["detail"]


@pytest.mark.parametrize("bad", ["2026-02-30T00:00:00+00:00", "9999-12-31T23:59:59-05:00"],
                         ids=["feb-30", "overflow"])  # fmt: skip
def test_an_impossible_date_as_the_only_row_is_a_named_fail_not_a_skip(sibyl_db, bad):
    """Round 3's residual: a shape-valid impossible date failed the cast, so the read
    errored (SKIP). With no cast it is read and named."""
    run, ids = _run(sibyl_db, [(_detail(bad), W)])
    assert run["row"] is None and run["corrupt_row"]["verdict_id"] == ids[0]
    out = _classify(run, "2026-10-12T07:00:00+00:00")
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]
        assert f"verdict {ids[0]}" in out[m]["detail"]


def test_an_older_malformed_row_is_history(sibyl_db):
    """Control: a malformed row written BEFORE the newest valid run is not this run's."""
    run, ids = _run(sibyl_db, [(_detail("not-a-date"), W),
                               (_detail("2026-10-12T06:42:05+00:00"), W)])  # fmt: skip
    assert run["corrupt_row"] is None and run["row"]["verdict_id"] == ids[1]
    assert _classify(run, "2026-10-12T07:00:00+00:00")["m1"]["status"] == "PASS"


# ── round 5 (tau, ruling 2): a jsonb scalar or array reason_detail, decoded per row ─────


@pytest.mark.parametrize("scalar", ["broken", [1, 2], 20261012, None],
                         ids=["string", "array", "number", "json-null"])  # fmt: skip
def test_a_non_object_newest_row_fails_naming_it_never_a_whole_read_skip(sibyl_db, scalar):
    """The driver hands a jsonb string scalar back as a str; json.loads on it raised and the
    WHOLE read went to SKIP. Now that row alone is malformed, and as the newest write it is
    named."""
    run, ids = _run(sibyl_db, [(_detail("2026-10-05T06:42:03+00:00"), W), (scalar, W)])
    out = _classify(run, "2026-10-05T07:00:00+00:00")
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert f"verdict {ids[1]}" in out[m]["detail"] and "not a JSON object" in out[m]["detail"]


@pytest.mark.parametrize("scalar", ["broken", [1, 2]], ids=["string", "array"])
def test_an_older_non_object_row_never_poisons_a_later_read(sibyl_db, scalar):
    run, ids = _run(sibyl_db, [(scalar, W), (_detail("2026-10-12T06:42:05+00:00"), W)])
    assert run["corrupt_row"] is None and run["row"]["verdict_id"] == ids[1]
    assert _classify(run, "2026-10-12T07:00:00+00:00")["m1"]["status"] == "PASS"


# ── round 6 (tau): a jsonb STRING whose text is a record is a string, never a record ────


def test_a_jsonb_string_holding_a_record_as_the_newest_write_is_named(sibyl_db):
    """OpenAI's repro, through Postgres: Json(json.dumps(record)) stores a jsonb STRING.
    psycopg2 returns its text; round 5 decoded it again, chose it and PASSed. The row
    carries jsonb_typeof = string, so it is malformed and, as the newest write, named."""
    import json

    forged = json.dumps(_detail("2026-10-12T06:42:05+00:00"))
    run, ids = _run(sibyl_db, [(_detail("2026-10-05T06:42:03+00:00"), W), (forged, W)])
    out = _classify(run, "2026-10-12T07:00:00+00:00")
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert f"verdict {ids[1]}" in out[m]["detail"] and "a JSON string" in out[m]["detail"]


def test_an_older_jsonb_string_holding_a_record_is_ignored(sibyl_db):
    import json

    forged = json.dumps(_detail("2026-10-05T06:42:03+00:00"))
    run, ids = _run(sibyl_db, [(forged, W), (_detail("2026-10-12T06:42:05+00:00"), W)])
    assert run["corrupt_row"] is None and run["row"]["verdict_id"] == ids[1]
    assert _classify(run, "2026-10-12T07:00:00+00:00")["m1"]["status"] == "PASS"


# ── PR-B round 2 (tau, item 5): M4's chain through Postgres ─────────────────────────────
#
# Each row is written by the REAL writer's own code path, on the test's transaction:
# the promotion by ``write_verdict`` with the tournament's auto_promote shape
# (``Tournament._record_verdicts``), the trial by ``pre_register_trial``, the look-1 by the
# single-look canary's record through record_first's archive copy (S3a-2a; see
# ``_write_look1``). The probe then reads them with its own SQL
# (``gather_m4``). Isolation: a fresh bar digest per test (the promotion read filters on
# it) and uuid model names (the trial's natural key and the look-1 key carry the name).
# The recompute is stubbed: its ledger read is weather_live_gate's own suite; here it
# records what the chain handed it. Rollback does not reset a sequence, so
# research_verdicts_verdict_id_seq and promotion_trial_registry_trial_id_seq advance.

WINDOW = ["2026-10-19T06:45:00+00:00", "2026-11-02T06:45:00+00:00"]
SHA = "ab" * 32


class _Tx(_Cursor):
    """The probe's ``fetch_all`` and the writers' ``execute_returning`` /
    ``fetch_one_dict``, on one cursor."""

    def execute_returning(self, sql: str, params: tuple = ()) -> Any:
        self.cur.execute(sql, params)
        return self.cur.fetchone()

    def fetch_one_dict(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        self.cur.execute(sql, params)
        row = self.cur.fetchone()
        return (
            None
            if row is None
            else dict(zip([c[0] for c in self.cur.description], row, strict=True))
        )


def _write_promotion(
    tx: _Tx, digest: str, model_id: str, version: int, trial_id: int | None
) -> None:
    """The tournament's auto_promote shape. ``trial_id`` is what the flip stamps when it
    froze a trial, and None (not stamped) when its pre-registration failed."""
    from sibyl.research.verdicts import INSERTED, write_verdict

    detail: dict[str, Any] = {"model_id": model_id, "model_version": version,
                              "paired_gate": {"code": P.PAIRED_GATE_PASS}}  # fmt: skip
    if trial_id is not None:
        detail["trial_id"] = trial_id
    out = write_verdict(
        tx, subject_kind="challenger", subject_id=model_id, domain="weather",
        definition={"parent_model_id": "weather_v2", "feature_subset": None,
                    "feature_additions": [], "hyperparams": {}},
        outcome="PASS", stage="auto_promote", reason_code="paired gate: pass",
        reason_detail=detail,
        bar={"bar_digest": digest}, idempotency_key=f"test:{uuid.uuid4()}",
        source="tournament", written_by="auto:tournament",
        write_trigger="tournament.py:auto_promote",
    )  # fmt: skip
    assert out.status == INSERTED, out


def _write_trial(
    tx: _Tx, model_id: str, version: int, metric_kind: str | None = None
) -> int | None:
    """The writer's own pre-registration; returns what the flip stamps: the id its INSERT
    returned, or None when an earlier registration already holds the natural key."""
    from sibyl.autopilot.live_confirmation import LiveGateConfig, pre_register_trial_id

    return pre_register_trial_id(
        tx, model_id=model_id, model_version=version, domain="weather",
        incumbent_id="weather_v2", incumbent_version=2,
        config=LiveGateConfig(min_n=60, superiority_n=60), metric_kind=metric_kind,
    )  # fmt: skip


def _write_look1(tx: _Tx, model_id: str, version: int, code: str, outcome: str) -> None:
    """The LIVE writer since RSI S3a-2a: the single-look canary's record
    (``single_look_canary._look1_record``), whose ``research_verdicts`` copy
    ``look1_decisions.record_first`` writes (``_archive_fields`` of that record, through
    ``insert_verdict_on``, on the caller's cursor). Only the copy is written here: the
    store half needs migration 072, which this test database does not carry (071);
    ``test_live_gate_decisions_pg.py`` drives ``record_first`` whole in a throwaway schema."""
    from types import SimpleNamespace

    from sibyl.autopilot import look1_decisions as L
    from sibyl.autopilot import single_look_canary as slc
    from sibyl.research.verdicts import insert_verdict_on

    lc = SimpleNamespace(
        verdict=code, passed=outcome == "PASS", reason="look-1", mean_delta=0.01,
        delta_ci_low=0.004, min_n=60, superiority_n=60, n_matched=61,
        metric_kind=P.M4_METRIC, incumbent_id="weather_v2", incumbent_version=2,
        paired={"verdict_inputs": {"window": WINDOW, "event_set_sha256": SHA,
                                   "look1_reached": True}},
    )  # fmt: skip
    entry = SimpleNamespace(model_id=model_id, version=version)
    record = slc._look1_record("weather", entry, lc, outcome)
    assert insert_verdict_on(tx.cur, **L._archive_fields(record)) is not None


def _m4(sibyl_db: Any, monkeypatch: Any, writes: Any) -> tuple[dict, list[dict]]:
    """Run ``writes(tx, digest)`` on one guarded transaction, then the probe's
    ``gather_m4`` on the same transaction under that digest, then roll back."""
    import sibyl.research.weather_live_gate as wlg

    why = _not_a_test_database(os.environ.get("DB_NAME"))
    assert why is None, why
    digest = f"test-{uuid.uuid4().hex[:16]}"
    monkeypatch.setattr(P, "PINNED_BAR_DIGEST", digest)
    seen: list[dict[str, Any]] = []
    same = {"window": WINDOW, "event_set_sha256": SHA, "look1_reached": True}

    def recompute(db: Any, **kw: Any) -> Any:
        from types import SimpleNamespace

        seen.append(kw)
        return SimpleNamespace(verdict_inputs=same)

    monkeypatch.setattr(wlg, "weather_live_comparison", recompute)
    with sibyl_db.get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT current_database()")
        connected = _not_a_test_database(cur.fetchone()[0])
        assert connected is None, f"connected database: {connected}"
        tx = _Tx(cur)
        writes(tx, digest)
        facts = P.gather_m4(tx)
        conn.rollback()
    return facts, seen


def _name() -> str:
    return f"weather_blend_test_{uuid.uuid4().hex[:12]}"


def test_m4_a_genuine_chain_through_postgres_passes(sibyl_db, monkeypatch):
    """Promotion v1 -> its trial at v1 -> its look-1 pass_superiority: PASS, and the
    recompute is asked about THAT trial (the version, the frozen incumbent, and the
    registration instant Postgres stamped)."""
    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 1))
        _write_look1(tx, name, 1, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "PASS", (out, facts)
    (kw,) = seen
    assert kw["challenger_id"] == name and kw["challenger_version"] == 1
    assert (kw["incumbent_id"], kw["incumbent_version"], kw["min_n"]) == ("weather_v2", 2, 60)
    assert kw["registered_at"] == facts["promotions"][0]["trial"]["registered_at"]
    assert kw["for_reproduction"] is True


def test_m4_b5_through_postgres_the_promotions_own_trial_decides(sibyl_db, monkeypatch):
    """The verify's B5 on real rows: v1 was promoted and its look-1 failed; a v2 trial
    (never promoted by the gate) has a PASS look-1. M4 FAILs on v1's own record, and v2
    is never recomputed."""
    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 1))
        _write_look1(tx, name, 1, "fail_inferiority", "FAIL")
        _write_trial(tx, name, 2)
        _write_look1(tx, name, 2, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "fail_inferiority" in out["detail"], out
    assert seen == []


def test_m4_a_trial_of_another_metric_is_no_trial(sibyl_db, monkeypatch):
    """The promotion's (model_id, version) has a trial, but for another metric_kind (here
    the table's non-weather default, rank_ic): it is not S2′'s look-1 trial, so the
    promotion froze none. FAIL, naming it, and nothing is recomputed."""
    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        # The flip stamped the id of a trial frozen on another metric.
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 1, metric_kind="rank_ic"))
        _write_look1(tx, name, 1, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and P.NO_TRIAL_AT_FLIP in out["detail"], out
    assert seen == []


def test_m4_the_writers_default_metric_is_the_probes():
    """The control for the case above: with no metric_kind the writer freezes weather's
    own, which is the probe's M4_METRIC (so the genuine chain above is not a coincidence
    of an explicit argument)."""
    from sibyl.autopilot.live_confirmation import metric_kind_for_domain

    assert metric_kind_for_domain("weather") == P.M4_METRIC


def test_m4_b4_through_postgres_a_later_versions_trial_is_never_borrowed(sibyl_db, monkeypatch):
    """The verify's B4 on real rows: v1 was promoted but froze no trial (the
    pre-registration is fail-soft); a v2 trial, never promoted by the gate, passes look-1.
    The read is keyed by v1, so it finds no trial: FAIL, naming the missing freeze (never
    "look-1 not archived yet", which a model-only trial read would reach)."""
    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, None)  # the freeze failed: no id stamped
        _write_trial(tx, name, 2)
        _write_look1(tx, name, 2, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and P.NO_TRIAL_AT_FLIP in out["detail"], out
    assert seen == []


def test_m4_only_the_gates_own_passing_promotion_is_read(sibyl_db, monkeypatch):
    """Rows under the pinned digest that are NOT a gate promotion: another writer's PASS,
    the gate's FAIL, and a PASS whose paired-gate code is another. None is read, so M4 is
    still pending (never a FAIL naming one of them)."""
    from sibyl.research.verdicts import INSERTED, write_verdict

    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        for written_by, outcome, code in (
            ("pytest", "PASS", P.PAIRED_GATE_PASS),
            ("auto:tournament", "FAIL", P.PAIRED_GATE_PASS),
            ("auto:tournament", "PASS", "paired_gate_insufficient"),
        ):
            out = write_verdict(
                tx, subject_kind="challenger", subject_id=name, domain="weather",
                definition={}, outcome=outcome, stage="auto_promote", reason_code="x",
                reason_detail={"model_id": name, "model_version": 1,
                               "paired_gate": {"code": code}},
                bar={"bar_digest": digest}, idempotency_key=f"test:{uuid.uuid4()}",
                source="tournament", written_by=written_by, write_trigger="test",
            )  # fmt: skip
            assert out.status == INSERTED, out
        _write_trial(tx, name, 1)

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    assert facts == {"promotions": []}, facts
    assert "no bar-v3 paired-gate promotion yet" in P.classify_m4(facts)["detail"]


def test_m4_a_look1_at_the_canarys_key_by_another_writer_is_not_a_look1(sibyl_db, monkeypatch):
    """A PASS row at the canary's per-trial key, written by someone other than the canary:
    not the look-1 record. The promotion's look-1 is still pending, and nothing is
    recomputed."""
    from sibyl.research.verdicts import INSERTED, write_verdict

    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 1))
        out = write_verdict(
            tx, subject_kind="model", subject_id=name, subject_version=1, domain="weather",
            definition={}, outcome="PASS", stage="live_look1", reason_code=P.LOOK1_PASS,
            reason_detail={"window": WINDOW, "event_set_sha256": SHA},
            idempotency_key=P.look1_key(name, 1), source="autopilot", written_by="pytest",
            write_trigger="test",
        )  # fmt: skip
        assert out.status == INSERTED, out

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "look-1 not archived yet" in out["detail"], out
    assert seen == []


@pytest.mark.parametrize(("stage", "domain"), [("live_look2", "weather"), ("live_look1", "crypto")],
                         ids=["another-stage", "another-domain"])  # fmt: skip
def test_m4_r6_a_canary_row_at_the_key_of_another_stage_or_domain_is_not_a_look1(
    sibyl_db, monkeypatch, stage, domain
):
    """Round 6 (OpenAI): the right key AND the canary's writer label, but another stage or
    another domain: not the look-1 record. The read bound only the key and the writer, so
    this PASS row was taken as look-1. Now: pending, and nothing is recomputed."""
    from sibyl.research.verdicts import INSERTED, write_verdict

    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 1))
        out = write_verdict(
            tx, subject_kind="model", subject_id=name, subject_version=1, domain=domain,
            definition={}, outcome="PASS", stage=stage, reason_code=P.LOOK1_PASS,
            reason_detail={"window": WINDOW, "event_set_sha256": SHA},
            idempotency_key=P.look1_key(name, 1), source="autopilot",
            written_by=P.LOOK1_WRITER, write_trigger="test",
        )  # fmt: skip
        assert out.status == INSERTED, out

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "look-1 not archived yet" in out["detail"], out
    assert seen == []


def test_m4_r6_the_look1_stores_archive_copy_is_read_through_postgres(sibyl_db, monkeypatch):
    """Round 6: the reader is pinned against the look-1 writer's archive copy.
    - Since RSI S3a-2a the LIVE writer is the single-look canary's record through
      ``look1_decisions.record_first``; ``_write_look1`` writes every other look-1 in this
      file that way (``retrain_loop._archive_look1`` was retired with S2''s block).
    - This test database is at 071 (no ``live_gate_decisions``).
    So its archive copy is written by record_first's OWN builder and insert
    (``_archive_fields`` + ``insert_verdict_on``) on real Postgres, and the chain PASSes."""
    from sibyl.autopilot import look1_decisions as L
    from sibyl.research.verdicts import insert_verdict_on

    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 1))
        record = L.Look1Record(
            domain="weather", model_id=name, model_version=1, metric_kind=P.M4_METRIC,
            outcome="PASS", reason_code=P.LOOK1_PASS, event_set_sha256=SHA,
            window_start=WINDOW[0], window_end=WINDOW[1],
            detail={"bar": {"min_n": 60}, "n_observations": 61},
        )  # fmt: skip
        assert insert_verdict_on(tx.cur, **L._archive_fields(record)) is not None

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "PASS", (out, facts)
    (kw,) = seen
    assert kw["challenger_id"] == name and kw["challenger_version"] == 1


def test_m4_r3_a_same_version_trial_registered_after_a_failed_freeze_fails(sibyl_db, monkeypatch):
    """OpenAI's round-3 repro on real rows: the flip's pre-registration failed, so the
    promotion stamps no trial id; v1's trial is registered later (e.g. Nov 8) and its
    first look-1 passes. Keyed by (model_id, version), M4 PASSed. Bound to the trial frozen
    AT the flip, there is none: FAIL, by name, and nothing is recomputed."""
    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, None)
        _write_trial(tx, name, 1)  # registered after the flip, at the SAME version
        _write_look1(tx, name, 1, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL", out
    assert P.NO_TRIAL_AT_FLIP in out["detail"] and "no frozen trial id" in out["detail"], out
    assert seen == []


def test_m4_r3_a_stamped_id_of_another_trial_is_not_borrowed(sibyl_db, monkeypatch):
    """The stamped id names ANOTHER model's trial, while this model's v1 trial exists
    (registered later) and passes look-1. The trial read is bound by the id AND the model
    and version, so it finds nothing: FAIL, by name."""
    name, other = _name(), _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, other, 1))
        _write_trial(tx, name, 1)
        _write_look1(tx, name, 1, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and P.NO_TRIAL_AT_FLIP in out["detail"], out
    assert seen == []


def test_m4_r3_a_stamped_id_of_this_models_other_version_is_not_borrowed(sibyl_db, monkeypatch):
    """The stamped id is this model's trial, but at ANOTHER version (v2), while the
    promotion is v1 and v1's look-1 passes. The trial read is bound by the version too, so
    it finds nothing: FAIL, by name (the round-3 sweep's surviving mutant)."""
    name = _name()

    def writes(tx: _Tx, digest: str) -> None:
        _write_promotion(tx, digest, name, 1, _write_trial(tx, name, 2))
        _write_look1(tx, name, 1, P.LOOK1_PASS, "PASS")

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and P.NO_TRIAL_AT_FLIP in out["detail"], out
    assert seen == []


def test_m4_r4_a_second_flip_of_the_same_version_stamps_nothing_and_fails(sibyl_db, monkeypatch):
    """Round 4, item 1, on real rows. The second flip of the same (model, version) meets
    ON CONFLICT DO NOTHING: the INSERT returns no row, so it stamps nothing (it no longer
    reads back the EARLIER flip's trial). M4 FAILs the second promotion by name, and the
    first, bound to its own trial, still PASSes. All rows share one transaction, so the
    trial and promotion instants are EQUAL: the causality bound holds at the exact instant."""
    name = _name()
    stamps: list[int | None] = []

    def writes(tx: _Tx, digest: str) -> None:
        stamps.append(_write_trial(tx, name, 1))
        _write_promotion(tx, digest, name, 1, stamps[0])
        _write_look1(tx, name, 1, P.LOOK1_PASS, "PASS")
        stamps.append(_write_trial(tx, name, 1))  # the second flip: a conflict
        _write_promotion(tx, digest, name, 1, stamps[1])

    facts, seen = _m4(sibyl_db, monkeypatch, writes)
    assert stamps[0] is not None and stamps[1] is None, stamps
    first, second = (P._one_m4(p) for p in facts["promotions"])
    assert first[0] == "PASS", first
    assert second[0] == "FAIL" and "no frozen trial id" in second[1], second
    assert len(seen) == 1
