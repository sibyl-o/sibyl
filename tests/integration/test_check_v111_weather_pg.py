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
