"""RSI PR-4 r2: the weather family's 12-θ budget is one step on PostgreSQL.

Round 1 (OpenAI, DeepSeek, GLM, Kimi): register_weather_challenger counted the family's
registry rows and then inserted one, so two writers could both see 11 and both write.
The count and the insert now run in one transaction under
``pg_advisory_xact_lock`` on the family's key (``ModelRegistry.register_counted``).

Two real writers. Writer A holds the family lock in an open transaction and inserts
the twelfth θ. Writer B, through the real door, must WAIT at the lock rather than read
the eleven committed rows. Once A commits, B must see twelve and be refused. Without
the lock, B reads eleven, inserts, and the family ends at thirteen.

Runs only against a database with NO row of the family (checked by DATA, not by a
database name), and deletes exactly the rows it wrote.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def pgdb() -> Any:
    try:
        from sibyl.db import SibylDatabase

        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1 FROM model_registry LIMIT 1")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb with model_registry unavailable: {exc}")
    (n,) = inst.fetch_one(
        "SELECT count(*) FROM model_registry WHERE tags @> %s::jsonb",
        ('["weather_logit_blend_v1"]',),
    )
    if n:
        pytest.skip(f"{n} weather_logit_blend_v1 rows already exist: not a scratch database")
    yield inst
    inst.execute(
        "DELETE FROM model_registry WHERE tags @> %s::jsonb", ('["weather_logit_blend_v1"]',)
    )


def test_two_writers_cannot_both_take_the_last_slot(pgdb: Any, tmp_path: Path) -> None:
    from sibyl.models.registry import ModelRegistry, _advisory_key
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import ChallengerSpec, WeatherTournament

    reg = ModelRegistry(backend="pg", db=pgdb)
    models = tmp_path / "models"

    def entry(a: float, b: float) -> Any:
        predictor = wp.canonical_predictor(a, b)
        digest = wp.predictor_digest(predictor)
        return wp.model_entry_for(
            wp.challenger_name(digest),
            predictor,
            digest,
            registered_at="2026-09-25T00:00:00+00:00",
            models_root=models,
        )

    for i in range(11):
        reg.register(entry(i / 10, 0.9))
    assert wp.family_trial_count(reg) == 11

    t = WeatherTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="weather_v2_baseline", parent_model_id="weather_v2"))
    outcome: list[BaseException | str] = []

    def writer_b() -> None:
        try:
            wp.register_weather_challenger(t, reg, a=1.5, b=1.5, models_root=models)
            outcome.append("registered")
        except BaseException as exc:  # noqa: BLE001 — reported to the main thread
            outcome.append(exc)

    twelfth = entry(1.2, 0.9)
    with pgdb.transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_advisory_key(wp.FAMILY_TAG),))
        cur.execute(ModelRegistry._UPSERT_SQL, ModelRegistry._upsert_params(twelfth))
        b = threading.Thread(target=writer_b)
        b.start()
        time.sleep(1.5)
        assert b.is_alive() and outcome == [], (
            "writer B did not wait for the family lock: it counted without it"
        )
    b.join(timeout=30)
    assert not b.is_alive()
    (result,) = outcome
    assert isinstance(result, wp.BudgetExhausted), result
    assert wp.family_trial_count(reg) == 12
    assert list(t.state.challengers) == ["weather_v2_baseline"]
