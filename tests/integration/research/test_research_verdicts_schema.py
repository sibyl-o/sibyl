"""tests/integration/research/test_research_verdicts_schema.py — DB-enforced invariants.

These are integration tests on purpose. A fake database cannot execute a CHECK
constraint or fire a trigger, so unit-testing these would assert only that a
string was passed to a mock. This repo has already been bitten by a fake that
did not model the API: 19 green tests missed a two-ID bug the first live call
found.

Requires a reachable Postgres with migrations at head (>= 063).
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def sibyl_db():
    """SibylDatabase pool, skipped when unreachable.

    Deliberately not the shared ``db`` fixture in tests/integration/conftest.py —
    that one yields an NFLDatabase, which does not expose execute_returning.
    """
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        if database.fetch_one_dict("SELECT 1 AS n") is None:
            pytest.skip("database returned no row")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    yield database
    database.close()


@pytest.fixture(autouse=True)
def _requires_table(sibyl_db):
    row = sibyl_db.fetch_one_dict(
        "SELECT to_regclass('public.research_verdicts') IS NOT NULL AS present"
    )
    if not row or not row["present"]:
        pytest.skip("research_verdicts absent — run `alembic upgrade head`")


def _insert(db, **over):
    row = {
        "subject_kind": "challenger",
        "subject_id": "cand_a",
        "subject_fingerprint": "f" * 64,
        "domain": "equities",
        "outcome": "FAIL",
        "stage": "auto_promote",
        "reason_code": "dsr_below_floor",
        "idempotency_key": str(uuid.uuid4()),
        "source": "test",
        "written_by": "pytest",
        "write_trigger": "test_research_verdicts_schema",
    }
    row.update(over)
    cols = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    return db.execute_returning(
        f"INSERT INTO research_verdicts ({cols}) VALUES ({marks}) RETURNING verdict_id",
        tuple(row.values()),
    )


def test_insert_succeeds(sibyl_db):
    assert _insert(sibyl_db) is not None


def test_update_raises(sibyl_db):
    vid = _insert(sibyl_db)[0]
    with pytest.raises(Exception, match="append-only"):
        sibyl_db.execute_returning(
            "UPDATE research_verdicts SET reason_code = %s WHERE verdict_id = %s",
            ("tampered", vid),
        )


def test_delete_raises(sibyl_db):
    vid = _insert(sibyl_db)[0]
    with pytest.raises(Exception, match="append-only"):
        sibyl_db.execute_returning(
            "DELETE FROM research_verdicts WHERE verdict_id = %s", (vid,)
        )


def test_bad_outcome_rejected(sibyl_db):
    with pytest.raises(Exception):
        _insert(sibyl_db, outcome="MAYBE")


def test_regime_label_without_asof_rejected(sibyl_db):
    """A label with no as-of date is unrepresentable."""
    with pytest.raises(Exception):
        _insert(sibyl_db, regime_label="risk_on", regime_asof=None)


def test_regime_asof_without_label_rejected(sibyl_db):
    """The pairing is an equality, so the reverse must fail too."""
    with pytest.raises(Exception):
        _insert(sibyl_db, regime_label=None, regime_asof="2026-08-24")


def test_regime_asof_must_precede_decision(sibyl_db):
    """The label is read D-1 business day; equality re-admits ~21h of lookahead."""
    with pytest.raises(Exception):
        sibyl_db.execute_returning(
            "INSERT INTO research_verdicts "
            "(subject_kind, subject_id, subject_fingerprint, domain, outcome, stage, "
            " reason_code, idempotency_key, source, written_by, write_trigger, "
            " regime_label, regime_asof, decided_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING verdict_id",
            (
                "challenger",
                "c",
                "f" * 64,
                "equities",
                "FAIL",
                "auto_promote",
                "r",
                str(uuid.uuid4()),
                "test",
                "pytest",
                "t",
                "risk_on",
                "2026-08-25",
                "2026-08-25T12:00:00+00:00",
            ),
        )


def test_duplicate_idempotency_key_rejected(sibyl_db):
    key = str(uuid.uuid4())
    assert _insert(sibyl_db, idempotency_key=key) is not None
    with pytest.raises(Exception):
        _insert(sibyl_db, idempotency_key=key)
