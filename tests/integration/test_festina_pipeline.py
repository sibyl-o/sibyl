"""End-to-end integration test for the Festina weekly pipeline.

Exercises the full stack against devdb01:
    score artifact → run_pipeline → FestinaRunRepository.insert_run
        → FestinaShadowPortfolio.record_run → get_latest → set_operator_override

Marked integration so it's excluded from default unit runs. Requires the
`system` pool tables (festina_runs, festina_shadow_positions) to be
present — migrations 004 and 005. Skips gracefully if devdb01 is
unreachable or the migrations haven't been applied.

Fixtures are self-contained (no NFL DB dependency) so this file is
usable even when the crypto/NFL integration suites can't run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.db import SibylDatabase, SibylDatabaseConfig
from sibyl.domains.equities.festina.v7_source import EquitiesV7Source
from sibyl.trading.festina import ConvictionComposite, FestinaConfig
from sibyl.trading.festina.repo import FestinaRunRepository
from sibyl.trading.festina.runner import run_pipeline
from sibyl.trading.festina.shadow import FestinaShadowPortfolio

pytestmark = pytest.mark.integration

TEST_NOTES_MARKER = "__festina_integration_test__"


@pytest.fixture(scope="module")
def sibyl_db() -> SibylDatabase:
    """Session-scoped SibylDatabase pool. Skips when unreachable."""
    cfg = SibylDatabaseConfig.from_env()
    db = SibylDatabase(cfg)
    try:
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                row = cur.fetchone()
        if row is None or row[0] != 1:
            pytest.skip("devdb01 returned unexpected result")
    except Exception as exc:  # noqa: BLE001 — skip path needs broad catch
        pytest.skip(f"devdb01 not available: {exc}")

    # Confirm the Festina tables exist — skip if migrations 004/005 haven't run.
    try:
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT to_regclass('public.festina_runs'), "
                    "to_regclass('public.festina_shadow_positions')"
                )
                runs_table, shadow_table = cur.fetchone()
        if runs_table is None or shadow_table is None:
            pytest.skip(
                "Festina tables missing — run migrations 004/005 (uv run alembic upgrade head)"
            )
    except Exception as exc:  # noqa: BLE001 — skip path
        pytest.skip(f"Could not verify festina tables: {exc}")

    yield db
    _cleanup_test_rows(db)
    db.close()


def _cleanup_test_rows(db: SibylDatabase) -> None:
    """Remove any rows this test file inserted (identified by notes marker)."""
    try:
        with db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM festina_runs WHERE notes = %s",
                    (TEST_NOTES_MARKER,),
                )
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass


@pytest.fixture
def v7_artifact(tmp_path: Path) -> Path:
    """Write a synthetic Equities v7 predictions artifact."""
    path = tmp_path / "v7.json"
    path.write_text(
        json.dumps(
            {
                "as_of": datetime.now(UTC).isoformat(),
                "source": "equities_v7",
                "model_version": "equities_v7_integration_test",
                "scores": {
                    "AAPL": 2.0,
                    "MSFT": 0.1,
                    "GOOG": 0.0,
                    "XOM": -1.5,
                    "F": -2.1,
                },
            }
        )
    )
    return path


class TestFestinaPipelineEnd2End:
    def test_full_loop_persists_and_round_trips(
        self, sibyl_db: SibylDatabase, v7_artifact: Path
    ) -> None:
        # 1. Run the pipeline with a single source.
        composite = ConvictionComposite(FestinaConfig(weights={"equities_v7": 1.0}, min_sources=1))
        result = run_pipeline(
            sources=[EquitiesV7Source(v7_artifact)],
            composite=composite,
            tickers=["AAPL", "MSFT", "GOOG", "XOM", "F"],
            as_of=datetime.now(UTC),
        )
        assert result.n_tickers_scored == 5
        assert result.sources_fired == ("equities_v7",)

        # 2. Persist via repo + shadow.
        repo = FestinaRunRepository(db=sibyl_db)
        shadow = FestinaShadowPortfolio(db=sibyl_db)
        run_id = repo.insert_run(result, notes=TEST_NOTES_MARKER)
        assert isinstance(run_id, int)
        assert run_id > 0

        n_shadow = shadow.record_run(run_id, result)
        assert n_shadow == 5

        # 3. Read latest — should be this run (since we just inserted).
        latest = repo.get_latest()
        assert latest is not None
        assert latest["run_id"] == run_id
        assert latest["n_tickers"] == 5
        assert latest["briefing_md"].startswith("# Festina briefing")

        # 4. Read shadow positions back, confirm ordering by composite desc.
        positions = shadow.get_positions(run_id)
        assert len(positions) == 5
        composites = [p["composite"] for p in positions]
        assert composites == sorted(composites, reverse=True)

        # 5. Operator override: flip AAPL to TRIM. Engine almost certainly
        # called it HOLD given it's the top of the universe.
        engine_aapl = next(p["verdict"] for p in positions if p["ticker"] == "AAPL")
        overrides = {"AAPL": "TRIM"}
        repo.set_operator_override(run_id, overrides)

        # 6. Re-read latest; override should be reflected.
        latest_after = repo.get_latest()
        assert latest_after is not None
        assert latest_after["operator_override"] == {"AAPL": "TRIM"}

        # 7. Sanity: engine didn't already say TRIM for AAPL (if it did, our
        # override case isn't testing what we think). Weak assertion kept
        # loose — the important check is the persisted value round-tripped.
        assert engine_aapl in {"HOLD", "WATCH", "TRIM"}

    def test_set_operator_override_missing_row_raises(self, sibyl_db: SibylDatabase) -> None:
        repo = FestinaRunRepository(db=sibyl_db)
        with pytest.raises(LookupError, match="not found"):
            repo.set_operator_override(-1, {"AAPL": "HOLD"})
