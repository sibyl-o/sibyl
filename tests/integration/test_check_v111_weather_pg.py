"""ADR-026 v1.1.1 probe: the family_run read, through REAL Postgres (PR-A round 3).

The probe orders family_run records by their as_of. A cast of a malformed as_of must not
abort the whole read (that would SKIP M1-M3 with the bad row unnamed). The ORDER BY
guards the cast: a malformed as_of sorts last, and the classifier names it when it is
the only record. A fake DB cannot execute the cast, so this runs the probe's own SQL on
Postgres.

Nothing is left behind: research_verdicts is append-only, so every row is inserted and
read inside ONE transaction on one borrowed connection, and ``get_connection`` rolls it
back on exit.

The malformed values are ones Postgres itself REJECTS (measured 2026-09-27: the round-2
plain cast raised DatetimeFieldOverflow on "2026-13-45T00:00:00+00:00"). "yesterday" is not
one: Postgres accepts it as a special timestamp input.

Known residual: an as_of that passes the date regex but is not a real date (e.g. Feb 30)
still fails the cast, so the read errors and the probe reports SKIP, never PASS.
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


def _member() -> dict[str, Any]:
    return {"name": "a", "digest": "d-a", "status": "experimental", "n_scored_rounds": 3,
            "eligible_runs": 3,
            "judged": {"round_at": "", "method": "maxstat", "n_events": 25,
                       "coverage": [12, 12]}}  # fmt: skip


def _detail(as_of: str) -> dict[str, Any]:
    m = _member()
    m["judged"]["round_at"] = as_of
    return {"as_of": as_of, "k": 12, "family": [m]}


def _insert(cur: Any, detail: dict[str, Any], *, written_by: str = "auto:tournament") -> None:
    from psycopg2.extras import Json

    cur.execute(
        "INSERT INTO research_verdicts (subject_kind, subject_id, subject_fingerprint, domain, "
        "outcome, stage, reason_code, reason_detail, bar, idempotency_key, source, written_by, "
        "write_trigger) VALUES ('family_run', 'weather_logit_blend', %s, 'weather', "
        "'INSUFFICIENT', 'weekly_run', 'no_promotion', %s, %s, %s, 'tournament', %s, "
        "'test_check_v111_weather_pg')",
        (
            "f" * 64,
            Json(detail),
            Json({"bar_digest": P.PINNED_BAR_DIGEST}),
            f"test:{uuid.uuid4()}",
            written_by,
        ),  # fmt: skip
    )


def _read(cur: Any) -> list[Any]:
    cur.execute(P._ROW_SQL, (P.PINNED_BAR_DIGEST,))
    return cur.fetchall()


def test_the_run_is_ordered_by_as_of_and_a_malformed_one_never_aborts_the_read(sibyl_db):
    assert os.environ.get("DB_NAME") == "sibyl_gmk_test", "run only against sibyl_gmk_test"
    with sibyl_db.get_connection() as conn:
        cur = conn.cursor()
        # Written in this order: the NEWEST run first, so written-order and as_of-order
        # disagree; then an older run; then two malformed as_of values.
        _insert(cur, _detail("2026-10-12T06:42:05+00:00"))
        _insert(cur, _detail("2026-10-05T06:42:03+00:00"))
        _insert(cur, _detail("not-a-date"))
        _insert(cur, _detail("2026-13-45T00:00:00+00:00"))
        _insert(cur, _detail("2026-10-19T06:42:00+00:00"), written_by="pytest")  # not the writer
        rows = _read(cur)
        conn.rollback()
    assert len(rows) == 1
    assert rows[0][0]["as_of"] == "2026-10-12T06:42:05+00:00"


def test_a_malformed_as_of_that_is_the_only_record_is_read_and_named(sibyl_db):
    assert os.environ.get("DB_NAME") == "sibyl_gmk_test", "run only against sibyl_gmk_test"
    with sibyl_db.get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT count(*) FROM research_verdicts WHERE domain = 'weather' "
            "AND subject_kind = 'family_run' AND stage = 'weekly_run' "
            "AND written_by = 'auto:tournament' AND bar->>'bar_digest' = %s",
            (P.PINNED_BAR_DIGEST,),
        )
        if cur.fetchone()[0]:
            pytest.skip("the test DB already holds real family_run rows; this case needs none")
        _insert(cur, _detail("not-a-date"))
        rows = _read(cur)
        conn.rollback()
    (row,) = rows
    out = P.classify({"row": {"reason_detail": row[0], "bar": row[1]}, "registry": {"d-a": "x"},
                      "k_registry": 12, "newest_weekly_run": None,
                      "now": "2026-10-12T07:00:00+00:00"})  # fmt: skip
    assert out["m1"]["status"] == "FAIL" and "corrupt family_run record" in out["m1"]["detail"]
