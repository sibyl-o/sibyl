"""Real Postgres: the weather live gate's two FIRST-WINS stores (RSI S2').

1. A repeated flip keeps the FIRST frozen live-gate bar. ``pre_register_trial`` is
   ``INSERT ... ON CONFLICT (model_id, model_version, domain, metric_kind) DO NOTHING``
   on ``promotion_trial_registry`` (migration 044).
2. The FIRST look-1 record wins. The canary archives weather's look-1 decision to
   ``research_verdicts`` (migration 063) under a per-trial key, ``ON CONFLICT
   (idempotency_key) DO NOTHING``, so a later pass whose look-1 sample drifted cannot
   replace it.

The unit doubles re-implement those clauses in Python, so a ``DO UPDATE`` or a dropped
clause passes every one of them; these run the modules' own statements.

HERMETIC: everything happens on ONE connection inside ONE transaction that is rolled back,
so the shared database is left exactly as it was; the model id is unique per run, so a
concurrent worker never contends for the same key. Skips locally when no database with the
tables is reachable, and FAILS in CI (a green CI must have RUN it).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.integration


class _TxnDb:
    """The statements the two stores issue, on one open transaction."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def execute_returning(self, query: str, params: Any = None) -> tuple[Any, ...] | None:
        with self.conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone()

    def fetch_one_dict(self, query: str, params: Any = None) -> dict[str, Any] | None:
        import psycopg2.extras

        with self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, params)
            row = cur.fetchone()
            return dict(row) if row else None


def _unavailable(reason: str) -> None:
    if os.environ.get("CI") == "true":
        pytest.fail(f"{reason}: the real-PG weather live-gate tests must run in CI, not skip")
    pytest.skip(reason)


@pytest.fixture
def txn() -> Any:
    psycopg2 = pytest.importorskip("psycopg2")
    from sibyl.db import SibylDatabaseConfig

    try:
        conn = psycopg2.connect(SibylDatabaseConfig.from_env().to_url())
    except Exception as exc:  # noqa: BLE001
        _unavailable(f"no database: {type(exc).__name__}")
    try:
        with conn.cursor() as cur:
            for table in ("promotion_trial_registry", "research_verdicts"):
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    _unavailable(f"{table} absent (its migration is not applied)")
        yield _TxnDb(conn)
    finally:
        conn.rollback()
        conn.close()


def test_a_repeated_flip_keeps_the_first_frozen_bar(txn: _TxnDb) -> None:
    from sibyl.autopilot import live_confirmation as lc

    model_id = f"weather_blend_pgtest_{uuid.uuid4().hex[:12]}"
    frozen = lc.LiveGateConfig(min_n=60, superiority_n=60, epsilon_degradation=0.02, margin=0.02)
    edited = lc.LiveGateConfig(min_n=999, superiority_n=999, epsilon_degradation=0.3, margin=0.5)
    common: dict[str, Any] = {
        "model_id": model_id,
        "model_version": 1,
        "domain": "weather",
        "incumbent_id": "weather_v2",
        "incumbent_version": 2,
    }
    assert lc.pre_register_trial(txn, config=frozen, **common) is True
    # The re-flip, after a config edit, and naming another incumbent: nothing moves.
    again = {**common, "incumbent_id": "weather_v1", "incumbent_version": 1}
    assert lc.pre_register_trial(txn, config=edited, **again) is False

    prereg = lc.read_pre_registration(txn, domain="weather", model_id=model_id, model_version=1)
    assert prereg is not None
    assert prereg.metric_kind == "weather_event_brier_look1"
    assert (prereg.min_n, prereg.superiority_n) == (60, 60)
    assert (prereg.epsilon_degradation, prereg.margin) == (0.02, 0.02)
    assert (prereg.incumbent_id, prereg.incumbent_version) == ("weather_v2", 2)
    with txn.conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM promotion_trial_registry WHERE model_id = %s", (model_id,)
        )
        assert cur.fetchone()[0] == 1


def _look1(verdict: str, sha: str) -> Any:
    from sibyl.autopilot import live_confirmation as lc

    flip = datetime(2026, 10, 19, 6, 30, tzinfo=UTC)
    return lc.LiveConfirmation(
        domain="weather",
        challenger_id="x",
        challenger_version=1,
        incumbent_id="weather_v2",
        incumbent_version=2,
        metric_kind="weather_event_brier_look1",
        verdict=verdict,
        stage="superiority",
        passed=verdict in lc._PASSING_VERDICTS,
        pre_registered=True,
        n_matched=60,
        n_dropped_universe_mismatch=0,
        mismatch_frac=0.0,
        mean_delta=0.01,
        delta_ci_low=-0.01,
        delta_ci_high=None,
        low_sample=False,
        min_n=60,
        superiority_n=60,
        reason=f"look-1 {verdict}",
        paired={
            "verdict_inputs": {
                "look1_reached": True,
                "window": [flip.isoformat(), (flip + timedelta(days=14)).isoformat()],
                "event_set_sha256": sha,
            }
        },
    )


def test_the_first_look1_record_wins(txn: _TxnDb) -> None:
    """The canary's archive copy, twice for one trial: the second pass saw a DIFFERENT
    look-1 sample and a different verdict. One row, the first one: the real ``ON CONFLICT
    DO NOTHING RETURNING`` returns no row on the conflict.

    Since RSI S3a-2a the canary writes through ``look1_decisions.record_first``, and this
    is that write's ARCHIVE half (its record from ``single_look_canary._look1_record``,
    through ``_archive_fields`` and ``insert_verdict_on``): this test database is at 071,
    with no ``live_gate_decisions``. The store half's first-record-wins on real PG is
    ``test_live_gate_decisions_pg.py`` (a throwaway schema with 072)."""
    from sibyl.autopilot import live_confirmation as lc
    from sibyl.autopilot import look1_decisions as L
    from sibyl.autopilot import single_look_canary as slc
    from sibyl.research.verdicts import insert_verdict_on

    entry = SimpleNamespace(model_id=f"weather_blend_pgtest_{uuid.uuid4().hex[:12]}", version=1)
    ids = []
    for verdict, sha, outcome in (
        (lc.FAIL_SUPERIORITY, "a" * 64, "FAIL"),
        (lc.PASS_SUPERIORITY, "b" * 64, "PASS"),
    ):
        record = slc._look1_record("weather", entry, _look1(verdict, sha), outcome)
        with txn.conn.cursor() as cur:
            ids.append(insert_verdict_on(cur, **L._archive_fields(record)))
    assert ids[0] is not None and ids[1] is None
    with txn.conn.cursor() as cur:
        cur.execute(
            "SELECT outcome, reason_code, reason_detail->>'event_set_sha256', idempotency_key "
            "FROM research_verdicts WHERE subject_id = %s",
            (entry.model_id,),
        )
        rows = cur.fetchall()
    assert rows == [
        (
            "FAIL",
            lc.FAIL_SUPERIORITY,
            "a" * 64,
            f"live_look1:weather_event_brier_look1:{entry.model_id}:v1",
        )
    ]
