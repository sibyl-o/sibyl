"""Real-PG proof that the acted flag survives ``DISTINCT ON``.

``_LEDGER_SELECT`` dedups with ``DISTINCT ON (contract_id) ... ORDER BY
predicted_at ASC`` — it keeps the EARLIEST row. An approval stamps the earliest
OPEN row. So a contract carrying an earlier ALREADY-SETTLED row has its approval
recorded on a row the dedup discards, and reading ``approval_count`` off the
survivor would report a traded contract as never traded. That hazard is why the
first draft ran a separate query instead.

The fix relies on Postgres evaluating window functions BEFORE ``DISTINCT ON``, so
``bool_or(...) OVER (PARTITION BY contract_id)`` reaches the surviving row. A
substring assertion cannot test that — it cannot tell whether the SQL is even
valid. Only the engine can.

This file lives under ``tests/integration/`` and NOT beside its unit tests, which
is load-bearing rather than tidy. CI's unit shards run
``-m 'not integration'`` and the integration lane runs ``pytest tests/integration``,
so an integration-marked test under ``tests/unit/`` is collected by NEITHER — it
renders green while never executing. That is the third way this particular test
managed to not run: a rewrite deleted it, then ``tests/unit/monitoring/conftest.py``
(which points DB_PORT at a closed port for every test in that package, with no
integration exemption) skipped it, and then the lane split would have hidden it.

Run: ``uv run pytest tests/integration/settlement/test_acted_cohort_window_pg.py -m integration -o "addopts=" -q``
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.monitoring.scoreboard import (
    _EPOCH_FLOOR,
    _LEDGER_SELECT,
    _SERIES_EPOCH,
    ScoreboardSubscriber,
)

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def db():
    from sibyl.db import SibylDatabase

    try:
        instance = SibylDatabase.from_env()
        instance.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    if instance.fetch_one("SELECT to_regclass('public.alpha_event_ledger')") == (None,):
        pytest.skip("alpha_event_ledger missing — run `sibyl db migrate`")
    if (
        instance.fetch_one(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'alpha_event_ledger' AND column_name = 'approval_count'"
        )
        is None
    ):
        pytest.skip("migration 066 not applied — no approval_count column")
    return instance


def test_window_aggregate_survives_distinct_on(db):
    # Run-scoped ids. Fixed names would collide between two concurrent jobs on a
    # shared devdb — the other run's earlier `predicted_at` would win the dedup
    # and this test would assert against a row it never seeded — and any run
    # killed mid-test (an xdist worker death outruns `finally`) would poison the
    # next one. With unique ids, leftovers are inert.
    run = uuid.uuid4().hex[:10]
    mid = f"TEST-window-{run}"
    hazard, control, noise = f"HAZ-{run}", f"CTL-{run}", f"NOI-{run}"
    now = datetime.now(UTC).replace(microsecond=0)
    early, late = now - timedelta(days=2), now - timedelta(days=1)

    def _clean():
        db.execute(
            "DELETE FROM alpha_event_ledger WHERE contract_id IN (%s, %s, %s)",
            (hazard, control, noise),
        )

    _clean()
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'crypto', 0, '/tmp/win', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (mid,),
        )
        # hazard: approval lands on the LATER row; DISTINCT ON keeps the earlier.
        # control: same two-row shape, never approved.
        # noise:   approved, and exists ONLY so a missing PARTITION BY is caught —
        #          `OVER ()` would spill its approval onto control's rows.
        for cid, pat, approvals in (
            (hazard, early, 0),
            (hazard, late, 3),
            (control, early, 0),
            (control, late, 0),
            (noise, early, 7),
        ):
            db.execute(
                "INSERT INTO alpha_event_ledger "
                "(prediction_id, model_id, model_version, domain, contract_id, predicted_prob, "
                " predicted_at, side_known, settled_at, outcome, approval_count) "
                "VALUES (gen_random_uuid(), %s, 0, 'crypto', %s, 0.6, %s, TRUE, %s, TRUE, %s)",
                (mid, cid, pat, now, approvals),
            )

        rows = db.fetch_all_dicts(
            _LEDGER_SELECT,
            (mid, 0, "crypto", now - timedelta(days=30), _SERIES_EPOCH.get("crypto", _EPOCH_FLOOR)),
        )
        by_cid = {str(r["contract_id"]): r for r in rows}
        assert set(by_cid) == {hazard, control, noise}, f"dedup returned {sorted(by_cid)}"

        # The dedup really kept the EARLIEST row — without this the test could
        # pass by reading the approved row directly, proving nothing.
        #
        # Compared aware-to-aware, never via `.replace(tzinfo=UTC)`: the column is
        # timestamptz so psycopg returns it aware, and `.replace` RELABELS rather
        # than converts — under a non-UTC session zone it would compare two
        # different instants and pass or fail for the wrong reason.
        assert by_cid[hazard]["predicted_at"] == early

        assert by_cid[hazard]["contract_acted"] is True, (
            "the approval landed on a row DISTINCT ON discarded; the window "
            "aggregate did not reach the surviving row"
        )
        assert by_cid[control]["contract_acted"] is False, (
            "control was never approved — a True here means the window has no "
            "PARTITION BY and another contract's approval bled across"
        )
        assert ScoreboardSubscriber._acted_counts(list(rows)) == {"acted_contracts": 2}
    finally:
        _clean()
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))
