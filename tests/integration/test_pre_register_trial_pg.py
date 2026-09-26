"""Real Postgres: a repeated flip keeps the FIRST frozen live-gate bar (RSI S2' round 1, T10).

``pre_register_trial`` is ``INSERT ... ON CONFLICT (model_id, model_version, domain,
metric_kind) DO NOTHING``. The unit doubles re-implement that clause in Python, so a
``DO UPDATE`` (which would move an open trial's bar on a re-flip) or a dropped clause
passes every one of them. This runs the module's own statements on the real
``promotion_trial_registry`` (migration 044).

HERMETIC: everything happens on ONE connection inside ONE transaction that is rolled back,
so the shared database is left exactly as it was; the model id is unique per run, so a
concurrent worker never contends for the same key. Skips locally when no database with the
table is reachable, and FAILS in CI (a green CI must have RUN it).
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

pytestmark = pytest.mark.integration


class _TxnDb:
    """The two statements the pre-registration store issues, on one open transaction."""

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
        pytest.fail(f"{reason}: the real-PG pre-registration test must run in CI, not skip")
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
            cur.execute("SELECT to_regclass('public.promotion_trial_registry')")
            if cur.fetchone()[0] is None:
                _unavailable("promotion_trial_registry absent (migration 044 not applied)")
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
    assert prereg.metric_kind == "weather_event_brier"
    assert (prereg.min_n, prereg.superiority_n) == (60, 60)
    assert (prereg.epsilon_degradation, prereg.margin) == (0.02, 0.02)
    assert (prereg.incumbent_id, prereg.incumbent_version) == ("weather_v2", 2)
    with txn.conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM promotion_trial_registry WHERE model_id = %s", (model_id,)
        )
        assert cur.fetchone()[0] == 1
