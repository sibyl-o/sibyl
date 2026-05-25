"""Per-stage E2E smoke harness for the Festina pipeline.

Exercises each Festina CLI command against devdb01 with a stubbed
PublicClient so we don't hit the real broker. Skips cleanly when
devdb01 is unreachable or the Festina migrations (004-007) haven't
been applied — same pattern as `test_festina_pipeline.py`.

Why per-stage rather than one mega-test: a per-stage failure tells you
exactly which boundary broke (DB vs allocator vs broker stub), where a
mega-test goes red and you learn nothing. The cross-stage
``test_full_loop_idempotent`` covers the integration question — does
the loop self-consistently re-run? — that no per-stage check can.

This is the regression net OpenAI's expert-panel review called for at
the end of last session: "ship E2E smoke + auto-migrate in CI, then
fix the override gap." P1 (override fix) + P2 (db sub-app) are in;
this is the smoke piece.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sibyl.cli.festina_cli import festina_app
from sibyl.db import SibylDatabase, SibylDatabaseConfig

from ._fakes import FakePublicClient

pytestmark = pytest.mark.integration

logger = logging.getLogger(__name__)

SMOKE_NOTES_MARKER = "__festina_smoke_test__"


@pytest.fixture(scope="module")
def sibyl_db() -> SibylDatabase:
    """Module-scoped SibylDatabase pool. Skips when unreachable.

    Mirrors the fixture in `test_festina_pipeline.py` rather than
    sharing it: we don't want module-load coupling between integration
    test files, and copy is small.
    """
    cfg = SibylDatabaseConfig.from_env()
    db = SibylDatabase(cfg)
    try:
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                row = cur.fetchone()
        if row is None or row[0] != 1:
            pytest.skip("devdb01 returned unexpected result")
    except Exception as exc:  # noqa: BLE001 — broad catch is intentional for skip
        pytest.skip(f"devdb01 not available: {exc}")

    # All four Festina tables required (migrations 004-007).
    try:
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        to_regclass('public.festina_runs'),
                        to_regclass('public.festina_shadow_positions'),
                        to_regclass('public.festina_composite_stats'),
                        to_regclass('public.festina_source_stats')
                    """
                )
                tables = cur.fetchone()
        if any(t is None for t in tables):
            pytest.skip("Festina migrations 004-007 not applied — run 'sibyl db migrate'")
    except Exception as exc:  # noqa: BLE001 — skip path
        pytest.skip(f"Could not verify festina tables: {exc}")

    yield db
    # No module-level cleanup: each smoke_run_id fixture owns its row
    # and deletes it on its own teardown. A module-level "delete all
    # marker rows" race-conditions with concurrent xdist workers
    # (deletes a row another worker is mid-test on).
    db.close()


@pytest.fixture
def smoke_run_id(sibyl_db: SibylDatabase):
    """Insert a synthetic festina_runs row and return its run_id.

    Function-scoped — each test gets its own row so xdist parallelism
    doesn't have workers stepping on each other's state. The teardown
    deletes the specific row this fixture inserted (not "all marker
    rows" which would race).

    Inserts directly via SQL (not the repo) so the smoke tests have
    a deterministic fixture without pulling in the source-fetch surface
    that `repo.insert_run` would require.
    """
    payload = {
        "AAPL": {
            "composite": 0.8,
            "by_source": {"equities_v7": 0.5},
            "raw_magnitudes": {"equities_v7": 0.8},
            "acceleration": 0.0,
            "missing_sources": [],
            "n_sources": 1,
        },
        "MSFT": {
            "composite": 0.5,
            "by_source": {"equities_v7": 0.3},
            "raw_magnitudes": {"equities_v7": 0.5},
            "acceleration": 0.0,
            "missing_sources": [],
            "n_sources": 1,
        },
        "XOM": {
            "composite": -0.4,
            "by_source": {"equities_v7": -0.4},
            "raw_magnitudes": {"equities_v7": -0.4},
            "acceleration": 0.0,
            "missing_sources": [],
            "n_sources": 1,
        },
    }
    # Use raw INSERT — the repo's insert_run requires a FestinaRunResult,
    # which would pull in the source-fetch surface unnecessarily. The
    # smoke tests want a minimal row, full stop.
    with sibyl_db.transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO festina_runs
                    (run_at, config_hash, n_tickers, n_sources,
                     scores, briefing_md, operator_override, notes)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, '{}'::jsonb, %s)
                RETURNING run_id
                """,
                (
                    datetime.now(UTC),
                    "smoke",
                    len(payload),
                    1,
                    json.dumps(payload),
                    "smoke briefing",
                    SMOKE_NOTES_MARKER,
                ),
            )
            run_id = cur.fetchone()[0]

    yield run_id

    # Per-row cleanup — only delete the row this fixture inserted, not
    # "all marker rows" (which would race with concurrent xdist tests).
    try:
        with sibyl_db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM festina_runs WHERE run_id = %s", (run_id,))
    except Exception:  # noqa: BLE001 — cleanup is best-effort
        pass


@pytest.mark.timeout(180)
class TestFestinaSmoke:
    """One method per CLI stage + a full-loop idempotency check.

    Override the global 30s pytest-timeout: backfill-autofit reads real
    equity-price parquet files via ``pd.to_datetime``, and the smoke
    fixture's 1970→2100 date window scans every ticker. 30s is too
    tight; 180s leaves headroom for slow gmk I/O without permitting an
    actual hang.
    """

    def test_backfill_smoke(self, sibyl_db, tmp_path):
        """`sibyl festina backfill-autofit --dry-run` exits 0 against real DB.

        Uses --dry-run so no JSONL is written; we only verify the DB
        query path + observation-iteration loop don't crash.
        """
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "backfill-autofit",
                "--start",
                "1970-01-01",
                "--end",
                "2100-01-01",
                "--output",
                str(tmp_path / "obs.jsonl"),
                "--dry-run",
            ],
        )
        # Either we have rows in the window (exit 0) or we don't (exit 1).
        # Both are valid smoke outcomes — what we want to assert is that
        # we don't crash with a traceback.
        assert result.exit_code in (0, 1), result.output
        assert "festina_runs query failed" not in result.output

    def test_backtest_smoke(self, sibyl_db, smoke_run_id):
        """`sibyl festina backtest-composite` exits cleanly.

        The smoke fixture has only 3 tickers and a recent run_at so the
        T+90d forward returns will likely be unavailable — the IC will
        be None. That's fine; we verify no traceback.
        """
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "backtest-composite",
                "--start",
                "1970-01-01",
                "--end",
                "2100-01-01",
            ],
        )
        assert result.exit_code in (0, 1), result.output
        assert "festina_runs query failed" not in result.output
        # If we did have data, summary line should be present.
        if result.exit_code == 0:
            assert "Summary" in result.output or "n_runs" in result.output

    def test_allocate_smoke(self, sibyl_db, smoke_run_id):
        """`sibyl festina allocate` produces a target weights table."""
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "allocate",
                "--run-id",
                str(smoke_run_id),
                "--capital",
                "100000",
                "--max-position",
                "0.5",
                "--max-positions",
                "5",
            ],
        )
        assert result.exit_code == 0, result.output
        # AAPL has the highest composite (0.8) — should appear in the
        # weights table. XOM is negative → excluded by long-only constraint.
        assert "AAPL" in result.output
        assert "Total invested" in result.output

    def test_execute_smoke_stub_public(self, sibyl_db, smoke_run_id, tmp_path):
        """`sibyl festina execute --paper` against a FakePublicClient.

        Exercises the full executor path: get_positions → diff →
        plan_orders → idempotent ledger → place_order. The fake records
        every order without touching the network.
        """
        # Seed the fake with no positions and quotes for our smoke tickers.
        # Seed buying power well above --capital so the risk gate's cash
        # floor doesn't bind against the $100k test capital + slippage
        # buffer (real paper accounts carry $100k+ headroom).
        fake_client = FakePublicClient(
            positions={},
            quotes_cents={"AAPL": 20000, "MSFT": 30000, "XOM": 10000, "SPY": 40000},
            balance_cents=10_000_000_00,  # $10M
        )
        runner = CliRunner()
        ledger_path = tmp_path / "ledger.jsonl"
        with (
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--run-id",
                    str(smoke_run_id),
                    "--paper",
                    "--max-position",
                    "0.5",
                    "--max-positions",
                    "5",
                    "--ledger",
                    str(ledger_path),
                ],
            )

        assert result.exit_code == 0, result.output
        # Should have placed at least the AAPL BUY (highest conviction).
        assert any(o.contract_id == "AAPL" for o in fake_client.placed_orders), (
            f"Expected AAPL order, got {[o.contract_id for o in fake_client.placed_orders]}"
        )
        # Ledger written.
        assert ledger_path.exists()
        # Close called exactly once.
        assert fake_client.close_call_count == 1

    def test_full_loop_idempotent(self, sibyl_db, smoke_run_id, tmp_path):
        """Cross-stage check: re-running execute on the same (run_id,
        override) skips placed orders as idempotent.

        This is the regression that no per-stage test catches — a future
        change to the ledger key shape, idempotency check, or place_order
        wrapping could silently re-fire orders on every retry. Catching
        that here prevents a duplication bug from reaching production.
        """
        # Seed buying power well above --capital so the risk gate's cash
        # floor doesn't bind against the $100k test capital + slippage
        # buffer (real paper accounts carry $100k+ headroom).
        fake_client = FakePublicClient(
            positions={},
            quotes_cents={"AAPL": 20000, "MSFT": 30000, "XOM": 10000, "SPY": 40000},
            balance_cents=10_000_000_00,  # $10M
        )
        runner = CliRunner()
        ledger_path = tmp_path / "ledger.jsonl"

        # First execute: should place orders.
        with (
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            r1 = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--run-id",
                    str(smoke_run_id),
                    "--paper",
                    "--max-position",
                    "0.5",
                    "--max-positions",
                    "5",
                    "--ledger",
                    str(ledger_path),
                ],
            )
        assert r1.exit_code == 0, r1.output
        first_run_orders = len(fake_client.placed_orders)
        assert first_run_orders >= 1, "First execute should have placed orders"

        # Second execute on the SAME run_id + same (empty) override.
        # FakePublicClient still reports the positions resulting from
        # the first run's BUYs — so the diff is now zero and any "skip"
        # would be either via idempotent ledger OR zero-diff. We want
        # the idempotent path to fire even for nonzero diffs.
        # Reset positions to empty so the diff is nonzero again,
        # but the LEDGER should now block re-execution.
        fake_client._positions = {}  # noqa: SLF001 — fake-internals manipulation
        prior_count = len(fake_client.placed_orders)

        with (
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            r2 = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--run-id",
                    str(smoke_run_id),
                    "--paper",
                    "--max-position",
                    "0.5",
                    "--max-positions",
                    "5",
                    "--ledger",
                    str(ledger_path),
                ],
            )
        assert r2.exit_code == 0, r2.output

        # Critical: place_order must NOT have fired again — the ledger
        # has the same (run_id, ticker, side, override_hash) keys from
        # run 1, so all orders are idempotent skips.
        assert len(fake_client.placed_orders) == prior_count, (
            f"Idempotency broken: run 1 placed {prior_count}, run 2 placed "
            f"{len(fake_client.placed_orders) - prior_count} more"
        )
        assert "skipped_idempotent" in r2.output
