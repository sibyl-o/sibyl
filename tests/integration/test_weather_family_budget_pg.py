"""RSI PR-4: the weather family's 12-θ budget is one step on PostgreSQL.

Round 1 (OpenAI, DeepSeek, GLM, Kimi): register_weather_challenger counted the family's
registry rows and then inserted one, so two writers could both see 11 and both write.
The count and the insert now run in one transaction under
``pg_advisory_xact_lock`` on the family's key (``ModelRegistry.register_counted``).

Two real writers. Writer A holds the family lock in an open transaction and inserts
the twelfth θ. Writer B, through the real door, must WAIT at the lock rather than read
the eleven committed rows. Once A commits, B must see twelve and be refused. Without
the lock, B reads eleven, inserts, and the family ends at thirteen. Writer A takes the
GOLDEN key, never one recomputed by the code under test (round 2): a per-process salted
key would make A and B lock different keys, and B would not wait.

Round 2 (OpenAI, DeepSeek): the lock serialises only the writers that take it. A row
another writer commits under the new θ's id between the check and the insert must make
the insert a refusal, never an overwrite.

Runs only against a database with NO row of the family (checked by DATA, not by a
database name), and deletes exactly the model_ids it could have written.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

#: sha256("weather_logit_blend_v1")[:8] as a signed int64. Measured identical under
#: PYTHONHASHSEED=0,1,2,3,random (sibyl-0c; the round-2 verify, independently).
FAMILY_LOCK_KEY = 2178430227379367816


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
    written: list[str] = []  # every model_id a test could have written, and only those
    yield inst, written
    if written:
        inst.execute("DELETE FROM model_registry WHERE model_id = ANY(%s)", (written,))


def _entry(wp: Any, models: Path, a: float, b: float) -> Any:
    predictor = wp.canonical_predictor(a, b)
    digest = wp.predictor_digest(predictor)
    return wp.model_entry_for(
        wp.challenger_name(digest),
        predictor,
        digest,
        registered_at="2026-09-25T00:00:00+00:00",
        models_root=models,
    )


def test_two_writers_cannot_both_take_the_last_slot(
    pgdb: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, written = pgdb
    from sibyl.models.registry import ModelRegistry
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import ChallengerSpec, WeatherTournament

    # RSI PR-5 admits only the committed list at the door, BEFORE the lock: B's θ must
    # be in it, or B is refused without ever reaching the lock and this test no longer
    # tests the lock (0c, PR-5 r2 integration). So commit the θ it uses, under that
    # list's own sha, and have B register under it.
    thetas = (*((i / 10, 0.9) for i in range(11)), (1.2, 0.9), (1.5, 1.5))
    monkeypatch.setattr(wp, "FAMILY_THETAS_V1", thetas)
    monkeypatch.setattr(wp, "FAMILY_THETAS_V1_SHA", wp.theta_list_sha(thetas))
    reg = ModelRegistry(backend="pg", db=db)
    models = tmp_path / "models"
    b_name = _entry(wp, models, 1.5, 1.5).model_id
    written.append(b_name)  # in case B wrongly inserts

    for i in range(11):
        e = _entry(wp, models, i / 10, 0.9)
        written.append(e.model_id)
        reg.register(e)
    assert wp.family_trial_count(reg) == 11

    t = WeatherTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="weather_v2_baseline", parent_model_id="weather_v2"))
    outcome: list[BaseException | str] = []

    def writer_b() -> None:
        try:
            wp.register_weather_challenger(
                t, reg, a=1.5, b=1.5, models_root=models, theta_list_sha=wp.FAMILY_THETAS_V1_SHA
            )
            outcome.append("registered")
        except BaseException as exc:  # noqa: BLE001 — reported to the main thread
            outcome.append(exc)

    twelfth = _entry(wp, models, 1.2, 0.9)
    written.append(twelfth.model_id)
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (FAMILY_LOCK_KEY,))
        cur.execute(ModelRegistry._UPSERT_SQL, ModelRegistry._upsert_params(twelfth))
        b = threading.Thread(target=writer_b)
        b.start()
        time.sleep(1.5)
        assert b.is_alive() and outcome == [], (
            "writer B did not wait for the family lock: it counted without it, or locked "
            "another key"
        )
    b.join(timeout=30)
    assert not b.is_alive()
    (result,) = outcome
    # BudgetExhausted, and not the door's commitment ValueError: B reached the lock,
    # waited there, and was refused on the count it read after A committed.
    assert type(result) is wp.BudgetExhausted, result
    assert wp.family_trial_count(reg) == 12
    assert list(t.state.challengers) == ["weather_v2_baseline"]


def test_a_row_taken_after_the_check_is_refused_not_overwritten(pgdb: Any, tmp_path: Path) -> None:
    """Another writer (one that takes no family lock) commits a row under the new θ's
    id after admit has passed and before the insert. The insert inserts nothing, the
    call raises, and the other writer's row is untouched."""
    db, written = pgdb
    import dataclasses

    from sibyl.models.registry import ModelRegistry
    from sibyl.research import weather_predictor as wp

    reg = ModelRegistry(backend="pg", db=db)
    entry = _entry(wp, tmp_path / "models", 0.5, 0.5)
    written.append(entry.model_id)
    assert reg.get(entry.model_id) is None, "the id is free before the check"
    foreign = dataclasses.replace(entry, tags=[], description="foreign")

    def admit_then_someone_writes(rows: list[Any]) -> None:
        assert entry.model_id not in {r.model_id for r in rows}
        ModelRegistry(backend="pg", db=db).register(foreign)  # its own connection, committed

    with pytest.raises(ValueError, match="already exists; register_counted never updates"):
        reg.register_counted(entry, lock_key=wp.FAMILY_TAG, admit=admit_then_someone_writes)
    row = reg.get(entry.model_id)
    assert row is not None and row.description == "foreign" and row.tags == []
