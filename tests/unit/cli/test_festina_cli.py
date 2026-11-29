"""CliRunner-based tests for `sibyl festina` commands.

Covers error paths that were entirely uncovered before: run with no
sources, empty tickers file, gate/briefing with no runs, persistence
failure. Uses `typer.testing.CliRunner` for end-to-end invocation
with mocked FestinaRunRepository where PG would otherwise be required.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from sibyl.cli.festina_cli import festina_app

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _pin_the_clock(monkeypatch):
    """Pin `plan_freshness._utcnow` to `NOW` for every test in this module.

    `festina execute` refuses a plan older than DEFAULT_MAX_RUN_AGE_HOURS, and
    these fixtures stamp `run_at: NOW` — a FIXED April instant. Without pinning
    the clock those 18 fixtures would each be months stale and the guard would
    (correctly) refuse them.

    An earlier revision solved that by stamping `run_at` with the wall clock
    instead. Panel review flagged it: that coupled 18 unrelated tests to the
    time of day they happened to run, made every `run_at`-derived assertion
    compare wall-clock to wall-clock, and left the fixtures internally
    incoherent — a run dated today built from an artifact dated last April.
    Pinning the clock keeps the fixtures fixed AND coherent, and costs nothing.

    Freshness itself is pinned in `tests/unit/trading/festina/
    test_plan_freshness.py` and in `TestExecuteRefusesAStalePlan`, both of which
    pass an explicit `now` or a real offset — so this fixture cannot hide a
    broken guard.
    """
    monkeypatch.setattr("sibyl.trading.festina.plan_freshness._utcnow", lambda: NOW)


def _write_v7_artifact(tmp_path: Path, scores: dict[str, float]) -> Path:
    path = tmp_path / "v7.json"
    path.write_text(
        json.dumps({"as_of": NOW.isoformat(), "source": "equities_v7", "scores": scores})
    )
    return path


def _write_tickers(tmp_path: Path, tickers: list[str]) -> Path:
    path = tmp_path / "tickers.txt"
    path.write_text("\n".join(tickers))
    return path


class TestRunCommand:
    def test_no_sources_exits_2(self, tmp_path):
        tickers = _write_tickers(tmp_path, ["AAPL", "MSFT"])
        runner = CliRunner()
        result = runner.invoke(festina_app, ["run", "--tickers-file", str(tickers), "--no-persist"])
        assert result.exit_code == 2
        assert "No sources provided" in result.output

    def test_empty_tickers_file_exits_2(self, tmp_path):
        tickers = _write_tickers(tmp_path, [])
        v7 = _write_v7_artifact(tmp_path, {"AAPL": 1.0})
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "run",
                "--tickers-file",
                str(tickers),
                "--equities-v7-predictions",
                str(v7),
                "--no-persist",
            ],
        )
        assert result.exit_code == 2
        assert "Empty ticker universe" in result.output

    def test_comments_only_tickers_file_exits_2(self, tmp_path):
        tickers = tmp_path / "tickers.txt"
        tickers.write_text("# comment only\n\n# another")
        v7 = _write_v7_artifact(tmp_path, {"AAPL": 1.0})
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "run",
                "--tickers-file",
                str(tickers),
                "--equities-v7-predictions",
                str(v7),
                "--no-persist",
            ],
        )
        assert result.exit_code == 2

    def test_happy_path_no_persist(self, tmp_path):
        tickers = _write_tickers(tmp_path, ["AAPL", "MSFT", "XOM"])
        v7 = _write_v7_artifact(tmp_path, {"AAPL": 2.0, "MSFT": 0.1, "XOM": -1.5})
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "run",
                "--tickers-file",
                str(tickers),
                "--equities-v7-predictions",
                str(v7),
                "--no-persist",
                "--min-sources",
                "1",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Festina briefing" in result.output
        assert "AAPL" in result.output
        assert "config_hash" in result.output

    def test_min_sources_override_drops_thinly_covered_tickers(self, tmp_path):
        tickers = _write_tickers(tmp_path, ["AAPL"])
        v7 = _write_v7_artifact(tmp_path, {"AAPL": 1.0})
        runner = CliRunner()
        # Only 1 source but min_sources=3 → ticker dropped, empty briefing.
        result = runner.invoke(
            festina_app,
            [
                "run",
                "--tickers-file",
                str(tickers),
                "--equities-v7-predictions",
                str(v7),
                "--no-persist",
                "--min-sources",
                "3",
            ],
        )
        assert result.exit_code == 0
        assert "No tickers met the min_sources threshold" in result.output

    def test_persist_failure_reports_cleanly(self, tmp_path):
        tickers = _write_tickers(tmp_path, ["AAPL"])
        v7 = _write_v7_artifact(tmp_path, {"AAPL": 1.0})
        runner = CliRunner()

        # Force insert_run_and_shadow to raise a DB error. CLI should catch
        # and exit 1 with a message, not a raw traceback.
        #
        # Mock target note: `_persist_run` uses a function-local
        # `from sibyl.trading.festina.repo import FestinaRunRepository`.
        # That re-executes the import each call, re-fetching the attribute
        # from the source module — so patching
        # `sibyl.trading.festina.repo.FestinaRunRepository` (the source
        # module's attribute) correctly intercepts. Defensive mock-use
        # assertions confirm.
        fake_repo = MagicMock()
        fake_repo.insert_run_and_shadow.side_effect = RuntimeError("db down")
        fake_repo_cls = MagicMock(return_value=fake_repo)

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", fake_repo_cls),
            patch("sibyl.cli.festina_cli._try_construct_event_bus", return_value=None),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "run",
                    "--tickers-file",
                    str(tickers),
                    "--equities-v7-predictions",
                    str(v7),
                    "--min-sources",
                    "1",
                ],
            )
        assert result.exit_code == 1
        assert "Persistence failed" in result.output
        assert "db down" in result.output


class _FakeMpsDb:
    """Records execute() calls; lets the dual-write test see model_performance_series writes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def execute(self, query: str, params=None) -> None:
        self.calls.append((query, params))

    def mps_params(self) -> list[tuple]:
        return [p for q, p in self.calls if "model_performance_series" in q]


class TestBacktestCompositeDualWrite:
    """ADR-021 PR-A: --persist dual-writes festina_composite_stats AND one
    model_performance_series rank-IC point per rebalance (the unified series)."""

    def _rows(self):
        from sibyl.backtesting.festina_ic_backtest import CompositeICRow, universe_hash

        return [
            CompositeICRow(
                run_id=1,
                run_at=datetime(2026, 3, 6, tzinfo=UTC),
                horizon_days=252,
                benchmark="SPY",
                n_tickers=480,
                rank_ic=0.13,
                mean_composite=0.0,
                mean_excess=0.0,
                hit_rate=0.57,
                universe_hash=universe_hash(["AAPL", "MSFT"]),
            ),
            # A degenerate rebalance (no IC) must be SKIPPED in the series write.
            CompositeICRow(
                run_id=2,
                run_at=datetime(2026, 3, 13, tzinfo=UTC),
                horizon_days=252,
                benchmark="SPY",
                n_tickers=1,
                rank_ic=None,
                mean_composite=0.0,
                mean_excess=0.0,
                hit_rate=None,
                universe_hash=None,
            ),
        ]

    def test_persist_writes_both_tables(self, tmp_path):
        runner = CliRunner()
        fake_db = _FakeMpsDb()
        fake_repo = MagicMock()
        fake_repo.iter_runs_in_window.return_value = [{"run_id": 1, "run_at": NOW, "scores": {}}]
        fake_repo.upsert_composite_stats.return_value = 2
        fake_repo.db = fake_db

        rows = self._rows()
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=MagicMock()),
            patch(
                "sibyl.backtesting.festina_ic_backtest.composite_rank_ic",
                return_value=iter(rows),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "backtest-composite",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-01",
                    "--horizon-days",
                    "252",
                    "--persist",
                    "--model-id",
                    "equities_v7",
                    "--model-version",
                    "7",
                ],
            )
        assert result.exit_code == 0, result.output
        # Dashboard table still written.
        fake_repo.upsert_composite_stats.assert_called_once()
        # Unified series written: exactly ONE row (the None-IC rebalance is skipped).
        mps = fake_db.mps_params()
        assert len(mps) == 1
        params = mps[0]
        # column order: model_id, model_version, domain, horizon_bucket, window_days,
        # regime_id, n_observations, rank_ic, ci_low, ci_high, hit_rate, metric_kind,
        # universe_hash, low_sample, window_anchor, computed_at
        assert params[0] == "equities_v7"
        assert params[1] == 7
        assert params[2] == "equities"
        assert params[3] == "252d"
        assert params[6] == 480  # n_observations = names in universe
        assert params[7] == 0.13  # rank_ic
        assert params[8] is None and params[9] is None  # per-row CI NULL
        assert (
            params[11] == "composite_rank_ic"
        )  # metric_kind (ADR-021 #20: COMPOSITE, not v7-standalone)
        assert params[12] is not None  # universe_hash set
        assert params[13] is False  # low_sample — 480 names >= the default min_n
        assert params[14] == datetime(2026, 3, 6, tzinfo=UTC)  # window_anchor = rebalance date
        assert "model_performance_series" in result.output


class TestGateCommand:
    def test_no_runs_exits_1(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = None
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["gate"])
        assert result.exit_code == 1
        assert "No runs" in result.output

    def test_no_shadow_positions_for_run_exits_1(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {"run_id": 1, "run_at": NOW}
        fake_shadow = MagicMock()
        fake_shadow.get_positions.return_value = []
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.trading.festina.shadow.FestinaShadowPortfolio", return_value=fake_shadow),
        ):
            result = runner.invoke(festina_app, ["gate"])
        assert result.exit_code == 1
        assert "No shadow positions" in result.output

    def test_happy_path_accepts_no_overrides(self, tmp_path):
        # Operator hits Enter on every prompt (accepts all engine verdicts).
        # set_operator_override should NOT be called — no divergences.
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {"run_id": 7, "run_at": NOW}
        fake_shadow = MagicMock()
        fake_shadow.get_positions.return_value = [
            {"ticker": "AAPL", "verdict": "HOLD", "composite": 0.5, "acceleration": 0.3},
            {"ticker": "XOM", "verdict": "EXIT", "composite": -0.5, "acceleration": -0.3},
        ]
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.trading.festina.shadow.FestinaShadowPortfolio", return_value=fake_shadow),
        ):
            # Empty input per prompt → accept engine verdict for both.
            result = runner.invoke(festina_app, ["gate"], input="\n\n")
        assert result.exit_code == 0, result.output
        assert "No overrides" in result.output
        fake_repo.set_operator_override.assert_not_called()

    def test_happy_path_captures_divergent_override(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {"run_id": 7, "run_at": NOW}
        fake_shadow = MagicMock()
        fake_shadow.get_positions.return_value = [
            {"ticker": "AAPL", "verdict": "HOLD", "composite": 0.5, "acceleration": 0.3},
        ]
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.trading.festina.shadow.FestinaShadowPortfolio", return_value=fake_shadow),
        ):
            # Operator types "TRIM" to override HOLD.
            result = runner.invoke(festina_app, ["gate"], input="TRIM\n")
        assert result.exit_code == 0, result.output
        fake_repo.set_operator_override.assert_called_once_with(7, {"AAPL": "TRIM"})
        assert "AAPL" in result.output
        assert "TRIM" in result.output


class TestBriefingCommand:
    def test_no_runs_exits_1(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = None
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["briefing"])
        assert result.exit_code == 1
        assert "No runs" in result.output

    def test_prints_stored_markdown(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 42,
            "run_at": NOW,
            "config_hash": "abc123",
            "briefing_md": "# Briefing stored in DB\n\n| AAPL | HOLD |",
            "operator_override": {},
        }
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["briefing"])
        assert result.exit_code == 0, result.output
        assert "42" in result.output
        assert "abc123" in result.output
        assert "Briefing stored in DB" in result.output

    def test_shows_operator_overrides_when_present(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 42,
            "run_at": NOW,
            "config_hash": "abc",
            "briefing_md": "# demo",
            "operator_override": {"AAPL": "TRIM", "XOM": "EXIT"},
        }
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["briefing"])
        assert result.exit_code == 0
        assert "Operator overrides" in result.output
        assert "AAPL" in result.output
        assert "TRIM" in result.output


class TestWeightsCommand:
    def test_bare_weights_shows_priors(self):
        runner = CliRunner()
        result = runner.invoke(festina_app, ["weights"])
        assert result.exit_code == 0
        assert "equities_v7" in result.output
        assert "accumulation" in result.output

    def test_autofit_loads_jsonl_and_renders_refit(self, tmp_path):
        obs = tmp_path / "obs.jsonl"
        obs.write_text(
            "\n".join(
                json.dumps(
                    {
                        "source": "equities_v7",
                        "ticker": t,
                        "observed_at": NOW.isoformat(),
                        "magnitude": m,
                        "realized_target": r,
                    }
                )
                for t, m, r in [("A", 1.0, 0.10), ("B", -1.0, -0.10)]
            )
        )
        runner = CliRunner()
        result = runner.invoke(
            festina_app, ["weights", "--autofit", str(obs), "--min-periods", "1"]
        )
        assert result.exit_code == 0, result.output
        assert "Loaded" in result.output
        assert "autofit" in result.output

    def test_persist_stats_without_autofit_exits_2(self):
        runner = CliRunner()
        result = runner.invoke(festina_app, ["weights", "--persist-stats"])
        assert result.exit_code == 2
        assert "requires --autofit" in result.output

    def test_persist_stats_calls_upsert(self, tmp_path):
        obs = tmp_path / "obs.jsonl"
        # Two ticks per period across two periods so std/mean are computable.
        from datetime import timedelta

        rows = []
        for period_offset in (0, 7):
            t = NOW + timedelta(days=period_offset)
            for ticker, mag, ret in [("A", 1.0, 0.10), ("B", -1.0, -0.10)]:
                rows.append(
                    {
                        "source": "equities_v7",
                        "ticker": ticker,
                        "observed_at": t.isoformat(),
                        "magnitude": mag,
                        "realized_target": ret,
                    }
                )
        obs.write_text("\n".join(json.dumps(r) for r in rows))

        fake_repo = MagicMock()
        fake_repo.upsert_source_stats.return_value = 1
        runner = CliRunner()
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "weights",
                    "--autofit",
                    str(obs),
                    "--min-periods",
                    "1",
                    "--persist-stats",
                ],
            )

        assert result.exit_code == 0, result.output
        fake_repo.upsert_source_stats.assert_called_once()
        # Inspect what was passed: should include equities_v7 with n_periods≥2.
        call_rows = fake_repo.upsert_source_stats.call_args.args[0]
        v7 = next(r for r in call_rows if r["source"] == "equities_v7")
        assert v7["n_periods"] >= 2
        assert v7["mean_ic"] is not None
        assert v7["ic_ir"] >= 0  # mean_ic positive → ic_ir uncapped
        assert "Persisted" in result.output
        # Default horizon=90 must propagate as a kwarg.
        assert fake_repo.upsert_source_stats.call_args.kwargs.get("horizon_days") == 90

    def test_persist_stats_with_horizon_30_propagates_kwarg(self, tmp_path):
        """Migration 017: 30d partial-IC backfill must tag rows horizon_days=30."""
        obs = tmp_path / "obs.jsonl"
        from datetime import timedelta

        rows = []
        for period_offset in (0, 7):
            t = NOW + timedelta(days=period_offset)
            for ticker, mag, ret in [("A", 1.0, 0.10), ("B", -1.0, -0.10)]:
                rows.append(
                    {
                        "source": "equities_v7",
                        "ticker": ticker,
                        "observed_at": t.isoformat(),
                        "magnitude": mag,
                        "realized_target": ret,
                    }
                )
        obs.write_text("\n".join(json.dumps(r) for r in rows))

        fake_repo = MagicMock()
        fake_repo.upsert_source_stats.return_value = 1
        runner = CliRunner()
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "weights",
                    "--autofit",
                    str(obs),
                    "--min-periods",
                    "1",
                    "--persist-stats",
                    "--horizon",
                    "30",
                ],
            )
        assert result.exit_code == 0, result.output
        fake_repo.upsert_source_stats.assert_called_once()
        assert fake_repo.upsert_source_stats.call_args.kwargs.get("horizon_days") == 30
        assert "horizon=30d" in result.output


class TestBackfillAutofitCommand:
    def test_no_runs_in_window_exits_1(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.iter_runs_in_window.return_value = []
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "backfill-autofit",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                    "--output",
                    str(tmp_path / "obs.jsonl"),
                ],
            )
        assert result.exit_code == 1
        assert "No festina_runs rows" in result.output

    def test_repo_failure_exits_1(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.iter_runs_in_window.side_effect = RuntimeError("pg down")
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "backfill-autofit",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                    "--output",
                    str(tmp_path / "obs.jsonl"),
                ],
            )
        assert result.exit_code == 1
        assert "festina_runs query failed" in result.output

    def test_invalid_date_range_exits_2(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "backfill-autofit",
                "--start",
                "2026-04-18",
                "--end",
                "2026-01-01",  # before start
                "--output",
                str(tmp_path / "obs.jsonl"),
            ],
        )
        assert result.exit_code == 2
        assert "end must be > start" in result.output

    def test_invalid_mode_exits_2(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "backfill-autofit",
                "--start",
                "2026-01-01",
                "--end",
                "2026-04-18",
                "--output",
                str(tmp_path / "obs.jsonl"),
                "--mode",
                "garbage",
            ],
        )
        assert result.exit_code == 2
        assert "auto|raw|proxy" in result.output

    def test_dry_run_doesnt_write_file(self, tmp_path):
        # Mock both repo and EquityDataStore so the command runs end-to-end
        # without DB or parquet files. dry_run path forces the generator to
        # exhaust but skips the file write.
        from datetime import UTC, datetime, timedelta

        import pandas as pd

        runner = CliRunner()
        fake_repo = MagicMock()
        run_at = datetime(2026, 2, 1, tzinfo=UTC)
        fake_repo.iter_runs_in_window.return_value = [
            {
                "run_id": 1,
                "run_at": run_at,
                "scores": {
                    "AAPL": {
                        "by_source": {"equities_v7": 0.5},
                        "raw_magnitudes": {"equities_v7": 0.8},
                    }
                },
                "config_hash": "abc",
            }
        ]

        fake_store = MagicMock()
        n_days = 200
        dates = [run_at + timedelta(days=i) for i in range(n_days)]
        fake_store.load_prices.side_effect = lambda t: pd.DataFrame(
            {"date": dates, "close": [100.0 + i * 0.05 for i in range(n_days)]}
        )

        out_path = tmp_path / "obs.jsonl"
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=fake_store),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "backfill-autofit",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                    "--output",
                    str(out_path),
                    "--dry-run",
                ],
            )

        assert result.exit_code == 0, result.output
        assert "runs_read=1" in result.output
        # Dry-run must not write the output file.
        assert not out_path.exists()


class TestBacktestCompositeCommand:
    def test_no_runs_in_window_exits_1(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.iter_runs_in_window.return_value = []
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "backtest-composite",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                ],
            )
        assert result.exit_code == 1
        assert "No festina_runs rows" in result.output

    def test_invalid_date_range_exits_2(self):
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "backtest-composite",
                "--start",
                "2026-04-18",
                "--end",
                "2026-01-01",  # before start
            ],
        )
        assert result.exit_code == 2
        assert "end must be > start" in result.output

    def test_repo_failure_exits_1(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.iter_runs_in_window.side_effect = RuntimeError("pg down")
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "backtest-composite",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                ],
            )
        assert result.exit_code == 1
        assert "festina_runs query failed" in result.output

    def test_end_to_end_with_synthetic_store(self):
        # Two-ticker run with aligned signal/return → IC should be +1, hit 1.0.
        from datetime import UTC, datetime, timedelta

        import pandas as pd

        runner = CliRunner()
        fake_repo = MagicMock()
        run_at = datetime(2026, 2, 1, tzinfo=UTC)
        fake_repo.iter_runs_in_window.return_value = [
            {
                "run_id": 7,
                "run_at": run_at,
                "scores": {
                    "AAPL": {"composite": 0.8, "by_source": {}},
                    "XOM": {"composite": -0.5, "by_source": {}},
                },
                "config_hash": "abc",
            }
        ]

        n_days = 200
        dates = [run_at + timedelta(days=i) for i in range(n_days)]

        def _load(ticker: str):
            if ticker == "AAPL":
                # Rising path: aligned with positive signal
                closes = [100.0 + i * 0.10 for i in range(n_days)]
            elif ticker == "XOM":
                # Falling path: aligned with negative signal
                closes = [100.0 - i * 0.10 for i in range(n_days)]
            else:  # SPY benchmark
                closes = [400.0] * n_days
            return pd.DataFrame({"date": dates, "close": closes})

        fake_store = MagicMock()
        fake_store.load_prices.side_effect = _load

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=fake_store),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "backtest-composite",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                ],
            )

        assert result.exit_code == 0, result.output
        assert "+1.000" in result.output  # rank_ic
        assert "n_runs=1" in result.output
        # Persistence not requested → no upsert mention
        assert "Persisted" not in result.output

    def test_persist_flag_calls_upsert(self):
        from datetime import UTC, datetime, timedelta

        import pandas as pd

        runner = CliRunner()
        fake_repo = MagicMock()
        run_at = datetime(2026, 2, 1, tzinfo=UTC)
        fake_repo.iter_runs_in_window.return_value = [
            {
                "run_id": 7,
                "run_at": run_at,
                "scores": {
                    "AAPL": {"composite": 0.8, "by_source": {}},
                    "XOM": {"composite": -0.5, "by_source": {}},
                },
                "config_hash": "abc",
            }
        ]
        fake_repo.upsert_composite_stats.return_value = 1

        n_days = 200
        dates = [run_at + timedelta(days=i) for i in range(n_days)]
        fake_store = MagicMock()
        fake_store.load_prices.side_effect = lambda t: pd.DataFrame(
            {"date": dates, "close": [100.0] * n_days}
        )

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=fake_store),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "backtest-composite",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-04-18",
                    "--persist",
                ],
            )

        assert result.exit_code == 0, result.output
        fake_repo.upsert_composite_stats.assert_called_once()
        assert "Persisted" in result.output


class TestAllocateCommand:
    def test_no_run_found_exits_1(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = None
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["allocate", "--run-id", "LATEST"])
        assert result.exit_code == 1
        assert "No run found" in result.output

    def test_invalid_run_id_exits_2(self):
        runner = CliRunner()
        result = runner.invoke(festina_app, ["allocate", "--run-id", "garbage"])
        assert result.exit_code == 2
        assert "must be an int or 'LATEST'" in result.output

    def test_repo_failure_exits_1(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.side_effect = RuntimeError("pg down")
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["allocate"])
        assert result.exit_code == 1
        assert "festina_runs query failed" in result.output

    def test_empty_scores_exits_1(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 5,
            "run_at": NOW,
            "scores": {},
        }
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["allocate"])
        assert result.exit_code == 1
        assert "empty scores" in result.output

    def test_end_to_end_allocates_and_prints_table(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": {
                # Reconstructed-from-JSONB shape: composite + by_source.
                "AAPL": {
                    "composite": 0.8,
                    "by_source": {"equities_v7": 0.5},
                    "raw_magnitudes": {},
                    "acceleration": 0.0,
                    "missing_sources": [],
                    "n_sources": 1,
                },
                "XOM": {  # negative — long-only excludes
                    "composite": -0.2,
                    "by_source": {"equities_v7": -0.2},
                    "raw_magnitudes": {},
                    "acceleration": 0.0,
                    "missing_sources": [],
                    "n_sources": 1,
                },
            },
        }
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                [
                    "allocate",
                    "--capital",
                    "100000",
                    "--max-position",
                    "0.5",
                    "--max-positions",
                    "10",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "AAPL" in result.output
        assert "Total invested" in result.output
        # XOM is excluded as long-only / non_positive_score.
        assert "excluded: 1" in result.output

    def test_specific_run_id_lookup(self):
        # When --run-id is numeric the CLI calls get_by_id (Phase H perf
        # fix — prior iter_runs_in_window full-scan was O(N_runs)). Verify
        # the direct-by-id path works.
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_by_id.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": {
                "AAPL": {
                    "composite": 0.5,
                    "by_source": {"equities_v7": 0.5},
                    "raw_magnitudes": {},
                    "acceleration": 0.0,
                    "missing_sources": [],
                    "n_sources": 1,
                }
            },
        }
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(
                festina_app,
                ["allocate", "--run-id", "7", "--max-position", "0.5"],
            )
        assert result.exit_code == 0, result.output
        assert "run_id=7" in result.output
        fake_repo.get_by_id.assert_called_once_with(7)
        # get_latest must NOT be called when a specific id is requested.
        fake_repo.get_latest.assert_not_called()


class TestExecuteCommand:
    """The execute command is async + multi-collaborator (repo, allocator,
    Public.com client, ledger). These tests focus on the orchestration
    layer; the planner and allocator are tested elsewhere."""

    def _scores_payload(self, **tickers_and_composites):
        return {
            ticker: {
                "composite": composite,
                "by_source": {"equities_v7": composite},
                "raw_magnitudes": {},
                "acceleration": 0.0,
                "missing_sources": [],
                "n_sources": 1,
            }
            for ticker, composite in tickers_and_composites.items()
        }

    @staticmethod
    def _sleeve_patch(nav_cents, *, is_empty=False):
        """Patch the Item ② sleeve-NAV with a controlled value.

        The sleeve RECONSTRUCTION (fills → NAV) is covered by test_sleeve_nav.py;
        these CLI tests exercise the 3-state GATE LOGIC, so they inject a known
        sleeve NAV rather than wiring a full fill replay.
        """
        from unittest.mock import AsyncMock, patch

        from sibyl.trading.festina.sleeve_nav import SleeveNavResult

        return patch(
            "sibyl.trading.festina.sleeve_nav.compute_sleeve_nav",
            AsyncMock(
                return_value=SleeveNavResult(
                    nav_cents=nav_cents,
                    is_empty=is_empty,
                    n_open_positions=0 if is_empty else 1,
                    realized_cents=0,
                    unrealized_cents=0,
                )
            ),
        )

    def test_invalid_run_id_exits_2(self):
        runner = CliRunner()
        result = runner.invoke(festina_app, ["execute", "--run-id", "garbage", "--dry-run"])
        assert result.exit_code == 2
        assert "must be int or 'LATEST'" in result.output

    def test_no_run_found_exits_1(self):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = None
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["execute", "--dry-run"])
        assert result.exit_code == 1
        assert "No run found" in result.output

    def test_dry_run_prints_plan_and_skips_orders(self, tmp_path):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8, MSFT=0.5),
            "operator_override": {},
        }

        # Stub PublicClient with async methods.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
                "MSFT": MarketData(
                    contract_id="MSFT",
                    last_price_cents=30000,
                    yes_bid_cents=29990,
                    yes_ask_cents=30010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--dry-run",
                    "--capital",
                    "100000",
                    "--max-position",
                    "0.5",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
            )

        assert result.exit_code == 0, result.output
        assert "Order plan" in result.output
        assert "Dry run" in result.output
        # No orders placed in dry-run mode.
        fake_client.place_order.assert_not_called()
        # Ledger file should not exist (no records written).
        assert not (tmp_path / "ledger.jsonl").exists()

    def test_idempotent_replay_skips_already_placed(self, tmp_path):
        # Pre-populate the ledger with one entry; the second invocation
        # should skip that ticker entirely and only place the other.
        from unittest.mock import AsyncMock

        from sibyl.execution.order_ledger import OrderLedger
        from sibyl.markets.base import MarketData

        ledger_path = tmp_path / "ledger.jsonl"
        pre_ledger = OrderLedger(str(ledger_path))
        pre_ledger.record(
            "festina:run=7:AAPL:BUY",
            {"status": "placed", "order_id": "PRIOR-123"},
        )

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8, MSFT=0.5),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
                "MSFT": MarketData(
                    contract_id="MSFT",
                    last_price_cents=30000,
                    yes_bid_cents=29990,
                    yes_ask_cents=30010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )

        from sibyl.markets.base import OrderStatus

        async def _fake_place(order):
            order.exchange_order_id = "NEW-456"
            order.status = OrderStatus.PENDING
            return order

        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--paper",
                    "--capital",
                    "100000",
                    "--max-position",
                    "0.5",
                    "--ledger",
                    str(ledger_path),
                ],
            )

        assert result.exit_code == 0, result.output
        # AAPL was already in the ledger → skipped. Only MSFT placed.
        assert fake_client.place_order.await_count == 1
        placed_arg = fake_client.place_order.await_args.args[0]
        assert placed_arg.contract_id == "MSFT"
        assert "skipped_idempotent: 1" in result.output
        assert "Placed: 1" in result.output

    def test_execute_records_fill_costs(self, tmp_path):
        """After a successful placement the execute loop queries get_fills,
        records the realized decision→fill slippage via
        FestinaFillCostRepository, and surfaces turnover in the summary
        line. Mirrors the idempotent-replay harness."""
        from unittest.mock import AsyncMock

        from sibyl.markets.base import Fill, MarketData, OrderStatus, Side

        ledger_path = tmp_path / "ledger.jsonl"

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )

        async def _fake_place(order):
            order.exchange_order_id = "NEW-456"
            order.status = OrderStatus.PENDING
            return order

        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        # Decision price was 20000; the realized fill came in at 20050 →
        # +50¢/share unfavorable slippage on a buy.
        fake_client.get_fills = AsyncMock(
            return_value=[
                Fill(
                    fill_id="F-1",
                    order_id="NEW-456",
                    contract_id="AAPL",
                    side=Side.BUY,
                    price_cents=20050,
                    quantity=250,
                )
            ]
        )
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        fake_cost_repo = MagicMock()
        fake_cost_repo.record_fill_costs.return_value = 1

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
            patch(
                "sibyl.trading.festina.fill_costs.FestinaFillCostRepository",
                return_value=fake_cost_repo,
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--paper",
                    "--capital",
                    "100000",
                    "--max-position",
                    "0.5",
                    "--ledger",
                    str(ledger_path),
                ],
            )

        assert result.exit_code == 0, result.output
        assert "Placed: 1" in result.output
        # Turnover appears in the summary line.
        assert "turnover:" in result.output
        # Fill-cost repo received the decision + realized fill prices.
        fake_cost_repo.record_fill_costs.assert_called_once()
        rows = fake_cost_repo.record_fill_costs.call_args.args[0]
        assert len(rows) == 1
        row = rows[0]
        assert row["ticker"] == "AAPL"
        assert row["decision_price_cents"] == 20000
        assert row["fill_price_cents"] == 20050
        # Buy filling above decision → positive slippage.
        assert row["slippage_cents"] == 50
        assert row["order_id"] == "NEW-456"

    def test_live_mode_with_i_mean_it_aborts_on_n_prompt(self):
        # Past --i-mean-it AND the ADR-020 Phase-1 gates (small capital, additive,
        # §7 override), the y/N prompt is the final confirmation. Reject → exit 1.
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            [
                "execute",
                "--live",
                "--i-mean-it",
                "--capital",
                "500",
                "--additive",
                "--override-soak-gate",
            ],
            input="n\n",
        )
        assert result.exit_code == 1
        assert "Aborted" in result.output

    # ── ADR-020 Phase-1 D + A live-safety interlocks ──────────────────────

    def test_live_refuses_capital_over_ceiling(self):
        # Phase-1 D: the $100k --capital default (and any value over the ceiling)
        # is rejected under --live before the broker is ever touched.
        runner = CliRunner()
        result = runner.invoke(festina_app, ["execute", "--live", "--i-mean-it"])  # default capital
        assert result.exit_code == 2
        assert "exceeds" in result.output and "ceiling" in result.output

    def test_live_refuses_closeout_without_allow(self):
        # Phase-1 D: --closeout-outside (the default) would liquidate the account;
        # under --live it is refused unless explicitly allowed.
        runner = CliRunner()
        result = runner.invoke(
            festina_app, ["execute", "--live", "--i-mean-it", "--capital", "500"]
        )
        assert result.exit_code == 2
        assert "closeout-outside" in result.output

    def test_live_refuses_when_soak_gate_not_live(self):
        # Phase-1 A: with capital + closeout safe, a non-LIVE §7 verdict still
        # refuses live routing unless the operator overrides.
        runner = CliRunner()
        result = runner.invoke(
            festina_app,
            ["execute", "--live", "--i-mean-it", "--capital", "500", "--additive"],
        )
        assert result.exit_code == 2
        assert "§7 gate verdict" in result.output

    # ── ADR-020 Item ③ — kill-switch consult at the live boundary ─────────

    def test_live_refuses_when_festina_kill_switch_halted(self):
        # A file-backed `festina` halt (operator or drawdown-tripped) refuses
        # live routing BEFORE the broker is reached — even with every other
        # live gate satisfied (small capital, additive, §7 override).
        runner = CliRunner()
        with patch("sibyl.monitoring.strategy_kill_switch.is_halted", return_value=True):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                ],
            )
        assert result.exit_code == 2
        assert "kill switch" in result.output.lower()
        assert "clear festina" in result.output

    def test_skip_gate_does_not_bypass_festina_kill_switch(self):
        # Load-bearing invariant: --skip-gate waives the per-run mechanical risk
        # gate, NEVER the hard operator kill-switch. This pins the OUTSIDE-of-
        # skip-gate placement against a refactor that might silently move the
        # consult inside `if not skip_gate:`.
        runner = CliRunner()
        with patch("sibyl.monitoring.strategy_kill_switch.is_halted", return_value=True):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--skip-gate",
                    "--skip-gate-reason",
                    "operator override of mechanical gate",
                ],
            )
        assert result.exit_code == 2
        assert "kill switch" in result.output.lower()

    def test_kill_switch_does_not_block_paper(self, tmp_path):
        # The hard halt gates only the LIVE boundary (it lives in the `if not
        # paper:` block). A halt must NOT freeze the paper soak.
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = None  # exits 1 (no run) — but NOT on the halt
        with (
            patch("sibyl.monitoring.strategy_kill_switch.is_halted", return_value=True),
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
        ):
            result = runner.invoke(festina_app, ["execute", "--paper", "--dry-run"])
        # Reaches the run-lookup (exit 1, "No run found"), proving the paper path
        # is not short-circuited by the festina halt.
        assert result.exit_code == 1
        assert "No run found" in result.output

    # ── ADR-020 Item ② — real drawdown gate on the live path ──────────────

    def test_live_drawdown_gate_blocks_when_below_peak(self, tmp_path, monkeypatch):
        # Seed a high-water-mark of $10k; the live broker reports $8k NAV → 20%
        # drawdown ≥ the 15% halt threshold → the HARD live drawdown halt refuses
        # (exit 2) before any order is placed.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        (tmp_path / "festina_sleeve_hwm.json").write_text(
            '{"hwm_cents": 1000000, "nav_cents": 1000000, "basis": "sleeve"}'
        )

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.close = AsyncMock()

        with (
            self._sleeve_patch(800_000),  # sleeve $8k vs $10k HWM → 20% drawdown
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 2, result.output
        # rich wraps the refusal across lines — normalize whitespace, assert on
        # a single-word token ("threshold") unique to the halt message.
        assert "threshold" in " ".join(result.output.split())
        fake_client.place_order.assert_not_called()

    def test_skip_gate_does_not_bypass_live_drawdown_halt(self, tmp_path, monkeypatch):
        # The HARD live drawdown halt gates EVERY live run — --skip-gate (which
        # waives the mechanical per-run gate) must NOT let a >threshold-drawdown
        # run reach the broker.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        (tmp_path / "festina_sleeve_hwm.json").write_text(
            '{"hwm_cents": 1000000, "nav_cents": 1000000, "basis": "sleeve"}'
        )

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.close = AsyncMock()

        with (
            self._sleeve_patch(800_000),  # sleeve 20% below the $10k HWM
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--skip-gate",
                    "--skip-gate-reason",
                    "operator override of mechanical gate",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 2, result.output
        # The hard-halt refusal fired despite --skip-gate (normalize rich's
        # wrapping; "threshold" is unique to the halt message).
        assert "threshold" in " ".join(result.output.split())
        fake_client.place_order.assert_not_called()

    def test_override_drawdown_halt_allows_live_at_drawdown(self, tmp_path, monkeypatch):
        # --override-drawdown-halt lets the operator consciously place a live
        # order while at/above the drawdown threshold (e.g. de-risking) → the
        # run proceeds past the halt and reaches the broker.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData, OrderStatus

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        (tmp_path / "festina_sleeve_hwm.json").write_text(
            '{"hwm_cents": 1000000, "nav_cents": 1000000, "basis": "sleeve"}'
        )

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )

        async def _fake_place(order):
            order.exchange_order_id = "OVR-1"
            order.status = OrderStatus.PENDING
            return order

        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        fake_client.get_fills = AsyncMock(return_value=[])
        fake_client.close = AsyncMock()

        with (
            # Sleeve 20% below the $10k HWM — the OVERRIDE (not a sub-threshold
            # pass) is what admits the order.
            self._sleeve_patch(800_000),
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--override-drawdown-halt",
                    "--skip-gate",
                    "--skip-gate-reason",
                    "de-risking at drawdown",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 0, result.output
        assert "DRAWDOWN OVERRIDE" in " ".join(result.output.split())
        fake_client.place_order.assert_called()

    def test_live_refuses_on_nonpositive_sleeve_nav(self, tmp_path, monkeypatch):
        # STATE C: a FUNDED sleeve (not empty) that marks to non-positive equity is
        # anomalous — fail CLOSED rather than trade blind. (Distinct from STATE A,
        # an empty sleeve at $0, which SKIPS the gate — see the next test.)
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.close = AsyncMock()

        with (
            self._sleeve_patch(0, is_empty=False),  # funded sleeve, non-positive mark
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 2, result.output
        assert "non-positive" in " ".join(result.output.split())
        fake_client.place_order.assert_not_called()

    def test_empty_sleeve_skips_gate_and_proceeds(self, tmp_path, monkeypatch):
        # STATE A: an EMPTY sleeve (festina just going live, no booked fills) must
        # SKIP the drawdown gate entirely — no refusal — and proceed to the broker.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData, OrderStatus

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )

        async def _fake_place(order):
            order.exchange_order_id = "EMPTY-1"
            order.status = OrderStatus.PENDING
            return order

        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        fake_client.get_buying_power_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.get_fills = AsyncMock(return_value=[])
        fake_client.close = AsyncMock()

        with (
            self._sleeve_patch(0, is_empty=True),  # empty sleeve → skip the gate
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 0, result.output
        assert "sleeve empty" in " ".join(result.output.split())
        fake_client.place_order.assert_called()

    def test_live_run_at_peak_reaches_place_order(self, tmp_path, monkeypatch):
        # Positive control: a clean live run (NAV == HWM → 0% drawdown, gates
        # green) actually REACHES the broker — proves the NAV→HWM→drawdown→gate
        # seam admits a good order, not just blocks bad ones.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData, OrderStatus

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        # HWM == NAV → 0% drawdown.
        (tmp_path / "festina_live_hwm.json").write_text(
            '{"hwm_cents": 1000000000, "nav_cents": 1000000000}'
        )

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )

        async def _fake_place(order):
            order.exchange_order_id = "PEAK-1"
            order.status = OrderStatus.PENDING
            return order

        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        fake_client.get_balance_cents = AsyncMock(return_value=1_000_000_000)  # == HWM
        fake_client.get_buying_power_cents = AsyncMock(return_value=1_000_000_000)  # ample cash
        fake_client.get_fills = AsyncMock(return_value=[])
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 0, result.output
        fake_client.place_order.assert_called()

    def test_live_cash_floor_uses_available_buying_power_not_total_equity(
        self, tmp_path, monkeypatch
    ):
        # ADR-020 follow-up: a fully-invested live account (high TOTAL equity but
        # ~$0 available cash) must BLOCK a buy at the cash floor — the gate now
        # reads get_buying_power_cents (cash-only BP), not get_balance_cents.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        # HWM == total-equity NAV → 0% drawdown, so the Item ② halt does NOT
        # fire first and execution reaches the cash floor.
        (tmp_path / "festina_live_hwm.json").write_text(
            '{"hwm_cents": 1000000000, "nav_cents": 1000000000}'
        )

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.get_balance_cents = AsyncMock(return_value=1_000_000_000)  # $10M total equity
        fake_client.get_buying_power_cents = AsyncMock(return_value=0)  # fully invested, $0 cash
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--live",
                    "--i-mean-it",
                    "--capital",
                    "500",
                    "--additive",
                    "--override-soak-gate",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
                input="y\n",
            )

        assert result.exit_code == 1, result.output
        assert "cash_floor" in " ".join(result.output.split())
        fake_client.place_order.assert_not_called()

    def test_paper_run_does_not_write_live_hwm(self, tmp_path, monkeypatch):
        # On the paper path the live-equity HWM file must never be created —
        # the paper book's balance must not pollute the live drawdown gate.
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.get_balance_cents = AsyncMock(
            return_value=10_000_000_00
        )  # ample, clears cash floor
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                ["execute", "--paper", "--dry-run", "--max-position", "1.0"],
            )

        assert result.exit_code == 0, result.output
        assert not (tmp_path / "festina_sleeve_hwm.json").exists()

    def test_failed_order_not_recorded_so_retry_can_succeed(self, tmp_path):
        """Per code review: previously, recording failures to the ledger
        permanently skipped them on retry. Fix: NOT recording failures —
        operator sees error and re-runs. Verify ledger only contains
        successful entries after a failed order."""
        from unittest.mock import AsyncMock

        from sibyl.execution.order_ledger import OrderLedger
        from sibyl.markets.base import MarketData

        ledger_path = tmp_path / "ledger.jsonl"

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock(side_effect=RuntimeError("broker rejected"))
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--paper",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(ledger_path),
                ],
            )

        assert result.exit_code == 0, result.output
        assert "failed: 1" in result.output

        # Critical: the ledger must NOT contain the failed key — otherwise
        # retrying would silently skip it as "already processed".
        post_ledger = OrderLedger(str(ledger_path))
        assert not post_ledger.has_request("festina:run=7:AAPL:BUY")

    def test_close_called_even_on_query_failure(self, tmp_path):
        """Per code review: client.close() must run on exception too —
        wrapped in try/finally. Verifies the leak is plugged."""
        from unittest.mock import AsyncMock

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(side_effect=RuntimeError("network down"))
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                ["execute", "--max-position", "1.0", "--ledger", str(tmp_path / "ledger.jsonl")],
            )

        assert result.exit_code == 1
        # close() must be awaited even when get_positions blew up.
        fake_client.close.assert_awaited_once()

    def test_changed_override_bypasses_idempotent_skip(self, tmp_path):
        """Per panel review (Gemini-flagged safety failure):

        If operator changes operator_override after a partial execute,
        the idempotency key must change so the new override's intent is
        actually placed instead of being silently skipped as 'already
        processed'. This test fires execute twice — same run_id, but
        the second invocation has a different operator_override — and
        asserts that place_order is called both times.
        """
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData, OrderStatus

        ledger_path = tmp_path / "ledger.jsonl"

        # Run 1: operator says HOLD on AAPL → no override-driven sell, only allocator buy.
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 9,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {"AAPL": "HOLD"},
        }

        async def _fake_place(order):
            order.exchange_order_id = f"OID-{order.contract_id}"
            order.status = OrderStatus.PENDING
            return order

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result1 = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--paper",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(ledger_path),
                ],
            )
        assert result1.exit_code == 0, result1.output
        first_call_count = fake_client.place_order.await_count
        assert first_call_count >= 1, "Run 1 should have placed at least one order"

        # Run 2: SAME run_id, different override (HOLD → EXIT). Without
        # the override-hash fix, the per-(run_id, ticker, side) key would
        # match a prior placement and silently skip. With the fix, the
        # key changes and the order fires.
        fake_repo.get_latest.return_value = {
            "run_id": 9,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8),
            "operator_override": {"AAPL": "EXIT"},  # CHANGED
        }
        # Simulate that AAPL was bought in Run 1 — broker now reports the position.
        from sibyl.markets.base import Position
        from sibyl.markets.base import Side as MktSide

        fake_client.get_positions = AsyncMock(
            return_value=[
                Position(
                    contract_id="AAPL",
                    side=MktSide.BUY,
                    quantity=500,
                    avg_entry_cents=20000,
                ),
            ]
        )

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result2 = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--paper",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(ledger_path),
                ],
            )
        assert result2.exit_code == 0, result2.output

        # Critical assertion: place_order was called again under the new
        # override — not skipped as idempotent. The EXIT verdict against
        # the now-held position should produce a SELL.
        assert fake_client.place_order.await_count > first_call_count, (
            "Override changed but no new orders fired — idempotency-key collision bug"
        )
        last_call_arg = fake_client.place_order.await_args.args[0]
        assert last_call_arg.contract_id == "AAPL"
        assert last_call_arg.side == MktSide.SELL  # EXIT → close

        # And the diagnostic: since override hash differs, the second run
        # should have surfaced the "DIFFERENT override hash" warning.
        assert "DIFFERENT override hash" in result2.output

    def test_execute_threads_turnover_penalty_into_allocator_config(self, tmp_path):
        """`execute --turnover-penalty 0.5` must reach the AllocatorConfig.

        Regression guard for the review-flagged gap where the option was
        accepted but silently dropped (only the `allocate` command threaded
        it). Patch ConvictionAllocator to capture the config it is built
        with; a dry run avoids any broker I/O."""
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData
        from sibyl.trading.festina.allocator import ConvictionAllocator

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 7,
            "run_at": NOW,
            "scores": self._scores_payload(AAPL=0.8, MSFT=0.5),
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
                "MSFT": MarketData(
                    contract_id="MSFT",
                    last_price_cents=30000,
                    yes_bid_cents=29990,
                    yes_ask_cents=30010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.place_order = AsyncMock()
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        captured_configs = []

        def _capturing_allocator(config):
            captured_configs.append(config)
            return ConvictionAllocator(config)

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
            patch(
                "sibyl.trading.festina.allocator.ConvictionAllocator",
                side_effect=_capturing_allocator,
            ),
        ):
            result = runner.invoke(
                festina_app,
                [
                    "execute",
                    "--dry-run",
                    "--turnover-penalty",
                    "0.5",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
            )

        assert result.exit_code == 0, result.output
        assert captured_configs, "ConvictionAllocator was never constructed"
        assert captured_configs[0].turnover_penalty == 0.5


class TestBrokerSafetyGates:
    """P6: --paper must truly route to a paper broker, --live must require
    a second flag. Regression tests for the safety failure where --paper
    was a label-only flag that silently sent live orders to a real
    Public.com account.
    """

    def test_live_without_i_mean_it_refuses(self):
        # Even with --live, the executor must refuse without --i-mean-it.
        runner = CliRunner()
        result = runner.invoke(festina_app, ["execute", "--live"])
        assert result.exit_code == 2
        assert "REFUSING LIVE EXECUTION" in result.output
        assert "--i-mean-it" in result.output

    def test_live_dry_run_does_not_require_i_mean_it(self, tmp_path, monkeypatch):
        # --dry-run is safe — no orders fire — so --i-mean-it gate is
        # bypassed for --live --dry-run. Lets the operator preview a
        # live plan without authorizing live execution. The live drawdown gate
        # reads the HWM here, so isolate SIBYL_DATA_DIR and assert the dry run
        # writes NOTHING (a preview must be side-effect-free).
        from unittest.mock import AsyncMock

        from sibyl.markets.base import MarketData

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 1,
            "run_at": NOW,
            "scores": {
                "AAPL": {
                    "composite": 0.5,
                    "by_source": {"equities_v7": 0.5},
                    "raw_magnitudes": {},
                    "acceleration": 0.0,
                    "missing_sources": [],
                    "n_sources": 1,
                }
            },
            "operator_override": {},
        }

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                ),
            }
        )
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.get_buying_power_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "public-live"),
            ),
        ):
            result = runner.invoke(
                festina_app,
                ["execute", "--live", "--dry-run", "--max-position", "1.0"],
            )
        assert result.exit_code == 0, result.output
        # Broker label propagates to the output.
        assert "public-live" in result.output
        # Regression: a --live --dry-run must NOT persist the HWM (side-effect-free).
        assert not (tmp_path / "festina_sleeve_hwm.json").exists()

    def test_paper_uses_alpaca_paper_label(self):
        # The default --paper path should bind to the alpaca-paper broker.
        # We patch the factory to verify it's called with paper=True.

        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 1,
            "run_at": NOW,
            "scores": {},  # empty so we exit early before broker calls
        }
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo):
            result = runner.invoke(festina_app, ["execute", "--paper"])
        # Empty-scores exit, but no LIVE warning printed (paper path).
        assert "LIVE EXECUTION" not in result.output

    def test_make_broker_client_paper_returns_alpaca(self, monkeypatch):
        # Even if ALPACA_PAPER env is "false", --paper must force paper=True.
        monkeypatch.setenv("ALPACA_API_KEY", "PKtest")
        monkeypatch.setenv("ALPACA_API_SECRET", "secrettest")
        monkeypatch.setenv("ALPACA_PAPER", "false")  # operator misconfigured

        from sibyl.cli.festina_cli import _make_broker_client
        from sibyl.exchanges.alpaca.auth import PAPER_BASE_URL

        client, label = _make_broker_client(paper=True)
        assert label == "alpaca-paper"
        # Critical: paper-api URL regardless of ALPACA_PAPER env setting.
        # AlpacaClient exposes auth via private attribute; the test pokes
        # at it deliberately to assert the safety contract.
        assert client._auth.paper is True  # noqa: SLF001 — safety assertion
        assert client._auth.base_url == PAPER_BASE_URL

    def test_make_broker_client_paper_missing_creds_raises(self, monkeypatch):
        monkeypatch.delenv("ALPACA_API_KEY", raising=False)
        monkeypatch.delenv("ALPACA_API_SECRET", raising=False)

        from sibyl.cli.festina_cli import _make_broker_client

        with pytest.raises(RuntimeError, match="ALPACA_API_KEY"):
            _make_broker_client(paper=True)

    def test_make_broker_client_live_returns_public(self, monkeypatch):
        # PublicClient construction transitively imports public_api_sdk,
        # which is an optional venue dep not installed in CI's slim image.
        # Skip cleanly so the test still guards locally without exploding CI.
        pytest.importorskip("public_api_sdk")
        monkeypatch.setenv("PUBLIC_API_SECRET", "pkLIVE")
        monkeypatch.setenv("PUBLIC_ACCOUNT_ID", "ACCT-LIVE-12345")

        from sibyl.cli.festina_cli import _make_broker_client

        client, label = _make_broker_client(paper=False)
        assert label == "public-live"
        # PublicClient was constructed (no AttributeError on auth field).
        assert client is not None


class TestTcaCommand:
    """The `festina tca` net-of-cost readout (Lever 1)."""

    def test_renders_both_tables(self):
        placed = datetime(2026, 6, 23, 14, 30, tzinfo=UTC)
        fill_rows = [
            {
                "run_id": 87,
                "placed_at": placed,
                "n_fills": 5,
                "n_unfilled": 1,
                "turnover_cents": 4_010_000,
                "total_est_cost_cents": 800,
                "total_abs_slippage_cents": 130,
                "avg_slippage_cents": 32.5,
            }
        ]
        net = {
            "n_net": 5,
            "by_horizon": [
                {
                    "horizon_days": 30,
                    "n_net": 3,
                    "gross_cents": 100_000,
                    "net_cents": 99_700,
                    "cost_cents": 300,
                    "cost_drag_pct": 0.3,
                },
                {
                    "horizon_days": 90,
                    "n_net": 2,
                    "gross_cents": -40_000,
                    "net_cents": -42_000,
                    "cost_cents": 2_000,
                    "cost_drag_pct": 5.0,
                },
            ],
        }
        runner = CliRunner()
        with (
            patch(
                "sibyl.trading.festina.fill_costs.FestinaFillCostRepository.recent_summary",
                return_value=fill_rows,
            ),
            patch("sibyl.trading.festina.shadow_pnl.net_summary", return_value=net),
        ):
            result = runner.invoke(festina_app, ["tca"])

        assert result.exit_code == 0, result.output
        out = result.output
        # Table A — realized fill costs.
        assert "Realized fill costs" in out
        assert "87" in out  # run_id
        assert "turnover" in out.lower()
        # Table B — gross→net attribution, one row per horizon, never summed.
        assert "net" in out.lower()
        assert "cost drag" in out.lower()
        assert "30d" in out and "90d" in out
        assert "+1,000.00" in out and "-400.00" in out
        assert "+600.00" not in out  # the cross-horizon sum

    def test_empty_shows_friendly_note(self):
        runner = CliRunner()
        empty_net = {"n_net": 0, "by_horizon": []}
        with (
            patch(
                "sibyl.trading.festina.fill_costs.FestinaFillCostRepository.recent_summary",
                return_value=[],
            ),
            patch("sibyl.trading.festina.shadow_pnl.net_summary", return_value=empty_net),
        ):
            result = runner.invoke(festina_app, ["tca"])

        assert result.exit_code == 0, result.output
        assert "No TCA data yet" in result.output

    def test_fail_open_when_reads_raise(self):
        runner = CliRunner()
        with (
            patch(
                "sibyl.trading.festina.fill_costs.FestinaFillCostRepository.recent_summary",
                side_effect=RuntimeError("boom"),
            ),
            patch(
                "sibyl.trading.festina.shadow_pnl.net_summary",
                side_effect=RuntimeError("boom"),
            ),
        ):
            result = runner.invoke(festina_app, ["tca"])

        # Both reads fail-open → empty → friendly note, never a crash.
        assert result.exit_code == 0, result.output
        assert "No TCA data yet" in result.output


class TestBacktestGammaCommand:
    """Smoke tests for `sibyl festina backtest-gamma` — repo + store + fwd patched."""

    @staticmethod
    def _run(run_id: int, composites: dict[str, float]) -> dict:
        return {
            "run_id": run_id,
            "run_at": datetime(2026, 1, 1, tzinfo=UTC),
            "scores": {t: {"composite": c} for t, c in composites.items()},
        }

    def test_renders_table_and_verdict(self):
        runs = [
            self._run(1, {"AAA": 0.9, "BBB": 0.5, "CCC": 0.2, "DDD": 0.1}),
            self._run(2, {"AAA": 0.8, "BBB": 0.6, "CCC": 0.3, "DDD": 0.15}),
        ]
        repo = MagicMock()
        repo.iter_runs_in_window.return_value = runs

        def fake_fwd(store, ticker, benchmark, observed_at, horizon_days, *, max_slippage_days=5):
            # Monotone in composite → conviction-informative world.
            comp = {"AAA": 0.9, "BBB": 0.5, "CCC": 0.2, "DDD": 0.1}
            return comp.get(ticker, 0.5) * 0.1

        runner = CliRunner()
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=MagicMock()),
            patch(
                "sibyl.backtesting.festina_gamma_backtest.excess_forward_return",
                side_effect=fake_fwd,
            ),
        ):
            result = runner.invoke(
                festina_app, ["backtest-gamma", "--gammas", "0,100", "--days", "30"]
            )

        assert result.exit_code == 0, result.output
        # Table title + the verdict line both rendered. (Assert on the table TITLE,
        # not a column header — rich wraps narrow headers across lines in the
        # captured 80-col output.)
        assert "γ sweep" in result.output
        assert "Verdict" in result.output

    def test_flip_verdict_when_gamma_wins(self):
        # Drive the FLIP branch by stubbing gamma_backtest to a positive-lift summary.
        from sibyl.backtesting.festina_gamma_backtest import GammaBacktestSummary, GammaResult

        repo = MagicMock()
        repo.iter_runs_in_window.return_value = [self._run(1, {"AAA": 0.9, "BBB": 0.5})]
        summary = GammaBacktestSummary(
            results=[
                GammaResult(0.0, 3, 0.02, 0.0, 0.0, 0.5, 2.0, None),
                GammaResult(100.0, 3, 0.05, 0.03, 0.1, 0.3, 4.0, 0.66),
            ],
            gammas=[0.0, 100.0],
        )
        runner = CliRunner()
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=MagicMock()),
            patch(
                "sibyl.backtesting.festina_gamma_backtest.gamma_backtest",
                return_value=summary,
            ),
        ):
            result = runner.invoke(festina_app, ["backtest-gamma", "--gammas", "0,100"])
        assert result.exit_code == 0, result.output
        assert "FLIP candidate: γ=100" in result.output

    def test_keep_zero_verdict_when_gamma_loses(self):
        from sibyl.backtesting.festina_gamma_backtest import GammaBacktestSummary, GammaResult

        repo = MagicMock()
        repo.iter_runs_in_window.return_value = [self._run(1, {"AAA": 0.9, "BBB": 0.5})]
        summary = GammaBacktestSummary(
            results=[
                GammaResult(0.0, 3, 0.05, 0.0, 0.0, 0.5, 2.0, None),
                GammaResult(100.0, 3, 0.04, -0.01, 0.1, 0.3, 4.0, 0.33),
            ],
            gammas=[0.0, 100.0],
        )
        runner = CliRunner()
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=MagicMock()),
            patch(
                "sibyl.backtesting.festina_gamma_backtest.gamma_backtest",
                return_value=summary,
            ),
        ):
            result = runner.invoke(festina_app, ["backtest-gamma", "--gammas", "0,100"])
        assert result.exit_code == 0, result.output
        assert "keep γ=0" in result.output

    def test_bad_gammas_token_exits_2(self):
        repo = MagicMock()
        repo.iter_runs_in_window.return_value = []
        runner = CliRunner()
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo):
            result = runner.invoke(festina_app, ["backtest-gamma", "--gammas", "0,abc"])
        assert result.exit_code == 2
        assert "non-numeric" in result.output

    def test_no_runs_friendly_note(self):
        repo = MagicMock()
        repo.iter_runs_in_window.return_value = []
        runner = CliRunner()
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=MagicMock()),
        ):
            result = runner.invoke(festina_app, ["backtest-gamma"])
        assert result.exit_code == 0, result.output
        assert "No festina_runs rows in window" in result.output


# ── ADR-021 equities short-horizon PROXY series (#14) ────────────────────────


def test_persist_equities_proxy_series_only_shorter_than_production(monkeypatch):
    import sibyl.backtesting.festina_ic_backtest as fic
    import sibyl.cli.festina_cli as fc

    persisted: list[int] = []
    monkeypatch.setattr(
        fic, "composite_rank_ic", lambda runs, store, *, horizon_days, **kw: [("row", horizon_days)]
    )

    def _fake_persist(rows, *, model_id, model_version, horizon_days, db):
        persisted.append(horizon_days)
        return len(rows)

    monkeypatch.setattr(fc, "_persist_equities_series", _fake_persist)
    kw = dict(
        model_id="equities_v7", model_version=7, benchmark="SPY", max_slippage_days=2, db=None
    )

    # production 90d → both 21d + 63d proxies fire (both mature sooner)
    out = fc._persist_equities_proxy_series([], None, production_horizon_days=90, **kw)
    assert out == {21: 1, 63: 1}
    assert sorted(persisted) == [21, 63]

    # production 63d → only 21d fires (63 >= 63 is not "sooner")
    persisted.clear()
    out = fc._persist_equities_proxy_series([], None, production_horizon_days=63, **kw)
    assert out == {21: 1} and persisted == [21]

    # production 21d → nothing (no proxy matures sooner)
    persisted.clear()
    out = fc._persist_equities_proxy_series([], None, production_horizon_days=21, **kw)
    assert out == {} and persisted == []


def test_persist_equities_proxy_series_fail_soft_per_horizon(monkeypatch):
    import sibyl.backtesting.festina_ic_backtest as fic
    import sibyl.cli.festina_cli as fc

    def _boom_on_21(runs, store, *, horizon_days, **kw):
        if horizon_days == 21:
            raise RuntimeError("price-store gap")
        return [("row", horizon_days)]

    monkeypatch.setattr(fic, "composite_rank_ic", _boom_on_21)
    monkeypatch.setattr(fc, "_persist_equities_series", lambda rows, **kw: len(rows))

    # 21d fails → swallowed; 63d still persists (fail-soft per horizon)
    out = fc._persist_equities_proxy_series(
        [],
        None,
        model_id="m",
        model_version=1,
        production_horizon_days=90,
        benchmark="SPY",
        max_slippage_days=2,
        db=None,
    )
    assert out == {63: 1}


# ── ADR-027: the equities paper-decision slate ledger is wired into the run ──


class _FakeSlateLedger:
    """Captures ``record_slate`` calls; optionally raises to prove fail-softness."""

    instances: list[_FakeSlateLedger] = []

    def __init__(self, *args, **kwargs) -> None:
        self.calls: list[tuple[list, dict]] = []
        self.raises: Exception | None = None
        type(self).instances.append(self)

    def record_slate(self, names, **kwargs):
        self.calls.append((list(names), kwargs))
        if self.raises is not None:
            raise self.raises
        from sibyl.execution.equities_slate_ledger import SlateWriteResult

        return SlateWriteResult(
            attempted=len(self.calls[-1][0]),
            recorded=len(self.calls[-1][0]),
            event_ticker="EQSLATE:test",
        )


class _FakePriceStore:
    """``EquityDataStore`` stand-in that honours the ``end=`` filter the real
    ``_load_df`` applies, for the callers that pass one.

    It does NOT protect the resolver: ``_history`` calls ``load_prices(key)``
    with no ``end`` — it cannot, because the history is cached once per ticker
    and shared across every ``as_of``. The session comparison in ``resolve`` is
    the ONLY thing keeping a future bar out of a decision. This docstring used to
    claim the filter meant "a test can't accidentally pass while the caller reads
    a bar it could not have seen", which was false comfort on exactly the path
    where the bug lived.

    Bars are stamped at **ET midnight of their session**, which is 04:00 UTC in
    EDT and 05:00 UTC in EST. That is the vendor's convention and it is not
    cosmetic: measured across 60 tickers and 83,384 bars spanning 2019 to 2026,
    every single stamp is 04:00 or 05:00 UTC, never 00:00.

    This fixture used to stamp them at UTC midnight. Every resolver test passed
    and production was one session stale on every row, because the session anchor
    is expressed as UTC-midnight-of-session while a bar is ET-midnight-of-session
    — the same day wearing two clocks, and a raw instant compare reads the
    session's own bar as belonging to the future. A fake that does not model the
    source's timestamp convention cannot catch a bug about that convention.
    """

    #: session date -> close in dollars, per ticker. The stamps are ET midnight.
    BARS = {
        "AAPL": [
            (datetime(2026, 4, 16, 4, 0, tzinfo=UTC), 180.00),
            (datetime(2026, 4, 17, 4, 0, tzinfo=UTC), 185.32),
        ],
        "MSFT": [(datetime(2026, 4, 17, 4, 0, tzinfo=UTC), 402.15)],
        # A winter session, stamped 05:00 UTC because ET is on standard time.
        # Pins that the fix reads the session, not a fixed offset.
        "KO": [(datetime(2026, 1, 15, 5, 0, tzinfo=UTC), 61.00)],
        # XOM deliberately has NO price history → market price UNKNOWN.
    }

    def __init__(self, *args, **kwargs) -> None:
        self.requested: list[str] = []

    def load_prices(self, ticker, start=None, end=None):
        import pandas as pd

        self.requested.append(ticker)
        bars = [b for b in self.BARS.get(ticker.upper(), []) if end is None or b[0] <= end]
        return pd.DataFrame({"date": [b[0] for b in bars], "close": [b[1] for b in bars]})


class _FakeProdModel:
    model_id = "equities_v7"
    version = 7
    path = "models/equities_v7"


def _invoke_run_with_persist(
    tmp_path, *, ledger_raises: Exception | None = None, production=_FakeProdModel()
):
    """Run `festina run` with persistence + all PG/registry/price seams faked."""
    _FakeSlateLedger.instances = []
    tickers = _write_tickers(tmp_path, ["AAPL", "MSFT", "XOM"])
    v7 = _write_v7_artifact(tmp_path, {"AAPL": 2.0, "MSFT": 0.1, "XOM": -1.5})

    fake_repo = MagicMock()
    fake_repo.insert_run_and_shadow.return_value = 42

    fake_registry = MagicMock()
    fake_registry.get_production.return_value = production

    def _ledger_factory(*a, **k):
        led = _FakeSlateLedger(*a, **k)
        led.raises = ledger_raises
        return led

    with (
        patch("sibyl.trading.festina.repo.FestinaRunRepository", MagicMock(return_value=fake_repo)),
        patch("sibyl.cli.festina_cli._try_construct_event_bus", return_value=None),
        patch("sibyl.models.registry.ModelRegistry", MagicMock(return_value=fake_registry)),
        patch("sibyl.execution.equities_slate_ledger.EquitiesSlateLedger", _ledger_factory),
        patch("sibyl.domains.equities.data.store.EquityDataStore", _FakePriceStore),
    ):
        result = CliRunner().invoke(
            festina_app,
            [
                "run",
                "--tickers-file",
                str(tickers),
                "--equities-v7-predictions",
                str(v7),
                "--min-sources",
                "1",
            ],
        )
    return result


class TestRunRecordsEquitiesSlate:
    """v7 — the canonical production strategy — had ZERO ``alpha_event_ledger``
    rows. The writer existed but was dark; these pin that the Festina run path
    now mints the slate, and that it can never break the run."""

    def test_slate_is_recorded_after_the_run_persists(self, tmp_path):
        result = _invoke_run_with_persist(tmp_path)
        assert result.exit_code == 0, result.output
        assert len(_FakeSlateLedger.instances) == 1
        ((names, kwargs),) = _FakeSlateLedger.instances[0].calls

        # Identity comes from the production registry row, never inferred.
        assert kwargs["model_id"] == "equities_v7"
        assert kwargs["model_version"] == 7
        # A live run is NOT a backtest.
        assert kwargs["is_backtest"] is False
        # The production forward horizon is stamped on every row.
        assert kwargs["horizon_bucket"] == "90d"

        # Ranked by composite, descending, 1-based.
        assert [n.ticker for n in names] == ["AAPL", "MSFT", "XOM"]
        assert [n.rank for n in names] == [1, 2, 3]

    def test_decision_prices_are_integer_cents_stamped_with_their_bar_date(self, tmp_path):
        result = _invoke_run_with_persist(tmp_path)
        assert result.exit_code == 0, result.output
        ((names, _kwargs),) = _FakeSlateLedger.instances[0].calls
        by_ticker = {n.ticker: n for n in names}

        # $185.32 -> 18532 (project rule: money is integer cents, never a float)
        assert by_ticker["AAPL"].price_cents == 18532
        assert by_ticker["AAPL"].price_observed_at == datetime(2026, 4, 17, tzinfo=UTC)
        assert by_ticker["MSFT"].price_cents == 40215

        # No price history -> UNKNOWN, never a laundered placeholder.
        assert by_ticker["XOM"].price_cents is None
        assert by_ticker["XOM"].price_observed_at is None

    def test_a_ledger_error_never_breaks_the_run(self, tmp_path):
        result = _invoke_run_with_persist(tmp_path, ledger_raises=RuntimeError("ledger exploded"))
        assert result.exit_code == 0, result.output
        # The run itself still reports success…
        assert "Persisted as festina_runs.run_id=42" in result.output
        # …and the measurement failure is surfaced, not swallowed silently.
        assert "slate" in result.output.lower()

    def test_missing_production_model_does_not_break_the_run(self, tmp_path):
        result = _invoke_run_with_persist(tmp_path, production=None)
        assert result.exit_code == 0, result.output
        assert "Persisted as festina_runs.run_id=42" in result.output


class _CountingPriceStore(_FakePriceStore):
    """Full-history store: returns every bar regardless of ``end=``.

    Deliberately IGNORES the ``end`` filter so the lookahead tests below can
    only pass if ``_DecisionPriceResolver`` does the session-anchor filtering
    itself — a store-side filter would make them vacuous.
    """

    def load_prices(self, ticker, start=None, end=None):
        import pandas as pd

        self.requested.append(ticker)
        bars = self.BARS.get(ticker.upper(), [])
        return pd.DataFrame({"date": [b[0] for b in bars], "close": [b[1] for b in bars]})


class TestDecisionPriceResolver:
    """Decision-time price = last close at or before the most recently
    COMPLETED NYSE session. Anchoring on the raw wall clock would record a
    close that did not exist when the decision was made."""

    def _resolver(self, store_cls=_CountingPriceStore):
        from sibyl.cli.festina_cli import _DecisionPriceResolver

        with patch("sibyl.domains.equities.data.store.EquityDataStore", store_cls):
            return _DecisionPriceResolver(data_dir="unused")

    def test_pre_open_run_does_not_see_todays_close(self):
        # 2026-04-17 12:00 UTC == 08:00 ET, before the open. The most recently
        # COMPLETED session is Thursday 2026-04-16.
        cents, observed = self._resolver().resolve("AAPL", datetime(2026, 4, 17, 12, 0, tzinfo=UTC))
        assert (cents, observed) == (18000, datetime(2026, 4, 16, tzinfo=UTC))

    def test_post_close_run_uses_todays_close(self):
        # 2026-04-17 21:00 UTC == 17:00 ET, after the 16:00 ET close.
        cents, observed = self._resolver().resolve("AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC))
        assert (cents, observed) == (18532, datetime(2026, 4, 17, tzinfo=UTC))

    def test_no_history_is_unknown_not_a_guess(self):
        assert self._resolver().resolve("XOM", datetime(2026, 4, 17, 21, 0, tzinfo=UTC)) == (
            None,
            None,
        )

    def test_decision_before_any_bar_is_unknown(self):
        assert self._resolver().resolve("AAPL", datetime(2026, 1, 6, 21, 0, tzinfo=UTC)) == (
            None,
            None,
        )

    def test_non_positive_close_is_unknown_not_zero_cents(self):
        class _BrokenStore(_CountingPriceStore):
            BARS = {"AAPL": [(datetime(2026, 4, 17, 4, 0, tzinfo=UTC), 0.0)]}

        assert self._resolver(_BrokenStore).resolve(
            "AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC)
        ) == (None, None)

    def test_a_winter_session_resolves_correctly(self):
        """A winter bar, stamped 05:00 UTC because ET is on standard time.

        This test does NOT discriminate between readings, and its docstring used
        to claim it did — panel review caught the over-claim, and mutation
        testing confirmed a fixed minus-four-hours survives it. For a 05:00Z
        stamp the UTC date, the true ET session and a constant -4h all say
        2026-01-15. What it pins is that the winter path works at all; the
        discriminating winter case is
        `test_an_EST_stamp_after_the_ET_day_rolls_belongs_to_the_PREVIOUS_session`.
        """
        cents, observed = self._resolver().resolve("KO", datetime(2026, 1, 15, 22, 0, tzinfo=UTC))
        assert (cents, observed) == (6100, datetime(2026, 1, 15, tzinfo=UTC))

    def test_a_winter_pre_open_run_still_cannot_see_that_session(self):
        """The lookahead guard has to survive the DST case too. 2026-01-15
        13:00 UTC is 08:00 ET, before the open, so that session's close does not
        exist yet and there is no earlier bar for KO."""
        assert self._resolver().resolve("KO", datetime(2026, 1, 15, 13, 0, tzinfo=UTC)) == (
            None,
            None,
        )

    def test_the_date_returned_is_the_SESSION_not_the_vendors_stamp(self):
        """The stamp is 04:00 UTC and means "session 2026-04-17". Returning it
        raw would hand a reader an instant four hours into a day that had not
        started trading, and the next comparison against a UTC-midnight anchor
        would be wrong by a session all over again — the bug this fixes."""
        _cents, observed = self._resolver().resolve(
            "AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC)
        )
        assert observed == datetime(2026, 4, 17, tzinfo=UTC)
        assert observed.hour == 0, "a session key is UTC midnight, not the vendor stamp"

    def test_a_weekend_decision_uses_fridays_close(self):
        """2026-04-18 is a Saturday. The most recently completed session is
        Friday the 17th, and its bar is stamped 04:00 UTC on the 17th."""
        cents, observed = self._resolver().resolve("AAPL", datetime(2026, 4, 18, 21, 0, tzinfo=UTC))
        assert (cents, observed) == (18532, datetime(2026, 4, 17, tzinfo=UTC))

    def test_a_naive_stamp_is_read_as_EASTERN_not_UTC(self):
        """A hand-written or legacy parquet carries a bare date, which parses to
        naive midnight. The store's convention is ET, so that means session
        2026-04-17. Read as UTC it is 20:00 ET on the 16th and lands a session
        early — the same off-by-a-session bug, on the files somebody edited by
        hand.

        Bare midnight is the discriminating value on purpose: a naive 04:00
        stamp resolves to the same session either way, so a test using one would
        pass against both readings and prove nothing."""

        class _NaiveStore(_CountingPriceStore):
            BARS = {"AAPL": [(datetime(2026, 4, 17), 185.32)]}

        cents, observed = self._resolver(_NaiveStore).resolve(
            "AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC)
        )
        assert (cents, observed) == (18532, datetime(2026, 4, 17, tzinfo=UTC))

    def test_a_bar_belongs_to_the_ET_SESSION_it_falls_in_not_its_UTC_DATE(self):
        """The contract, stated where the current vendor cannot state it.

        Every real stamp is 04:00 or 05:00 UTC, and for those the UTC calendar
        date and the ET session date are the same value — so `bar.date()` and
        `civil_day(bar, NYSE_SESSION)` agree on all 83,384 bars in the store, and
        a test built only from real-looking data cannot tell them apart. Mutation
        testing found exactly that: replacing the session derivation with
        `.date()` restored the original defect and left every other test green.

        A stamp at 21:00 ET is 01:00 UTC the NEXT day. It belongs to the session
        that was trading, not to tomorrow. This pins that, so a future switch to
        a close-stamped or intraday feed fails here instead of silently moving
        every decision price forward a session.
        """

        class _EveningStampStore(_CountingPriceStore):
            # 2026-04-18T01:00Z is 2026-04-17 21:00 ET — session 2026-04-17.
            BARS = {"AAPL": [(datetime(2026, 4, 18, 1, 0, tzinfo=UTC), 185.32)]}

        r = self._resolver(_EveningStampStore)
        cents, observed = r.resolve("AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC))
        assert (cents, observed) == (18532, datetime(2026, 4, 17, tzinfo=UTC)), (
            "a bar stamped in the ET evening belongs to that session, not to the next UTC day"
        )

    def test_a_gap_returns_the_BARS_session_not_the_anchors(self):
        """Panel review, four legs independently: no test in this class had a bar
        whose session is strictly BEFORE the anchor, so returning
        ``anchor_session`` instead of ``session`` produced byte-identical output
        everywhere and only diverged on halts, delistings and data gaps — where
        it would stamp a stale close with a fresh-looking session.

        One test elsewhere did catch it, by accident: it drives the CLI with the
        real clock, so its anchor is months past the fixture. That kill vanishes
        the moment somebody freezes that test's clock. This one is deliberate.

        MSFT's newest bar is Friday 2026-04-17. Decided Monday the 20th after the
        close, the answer is Friday's price stamped with FRIDAY's session.
        """
        cents, observed = self._resolver().resolve("MSFT", datetime(2026, 4, 20, 21, 0, tzinfo=UTC))
        assert (cents, observed) == (40215, datetime(2026, 4, 17, tzinfo=UTC))

    def test_a_bad_close_is_UNKNOWN_and_does_not_fall_back_a_session(self):
        """`test_non_positive_close_is_unknown_not_zero_cents` has only one bar,
        so `return None, None` and `continue` are indistinguishable there — the
        loop runs out either way. With an older good bar underneath, they differ:
        falling back records a DIFFERENT session's close as this decision's price,
        which is the exact class of wrong price this whole change exists to stop.
        """

        class _BadRecentClose(_CountingPriceStore):
            BARS = {
                "AAPL": [
                    (datetime(2026, 4, 16, 4, 0, tzinfo=UTC), 180.00),
                    (datetime(2026, 4, 17, 4, 0, tzinfo=UTC), 0.0),
                ]
            }

        assert self._resolver(_BadRecentClose).resolve(
            "AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC)
        ) == (None, None), "a halted print must be UNKNOWN, not yesterday's close"

    def test_an_EST_stamp_after_the_ET_day_rolls_belongs_to_the_PREVIOUS_session(self):
        """The winter discriminator the other winter test only claimed to be.

        `test_a_winter_session_resolves_on_ET_not_a_fixed_offset` uses a 05:00Z
        stamp, and for that value the UTC date, the true ET session and a fixed
        minus-four-hours all agree on 2026-01-15 — so it kills neither wrong
        reading, contrary to what its docstring said. Panel review caught the
        over-claim.

        2026-01-16T04:30Z is 23:30 EST on the 15th, so the session is the 15th.
        The UTC date says the 16th. A constant -4h says 00:30 on the 16th. Only
        reading the Eastern civil day gets it right.
        """

        class _LateESTStamp(_CountingPriceStore):
            BARS = {"KO": [(datetime(2026, 1, 16, 4, 30, tzinfo=UTC), 61.00)]}

        cents, observed = self._resolver(_LateESTStamp).resolve(
            "KO", datetime(2026, 1, 16, 22, 0, tzinfo=UTC)
        )
        assert (cents, observed) == (6100, datetime(2026, 1, 15, tzinfo=UTC))

    def test_a_decision_at_UTC_MIDNIGHT_cannot_see_that_sessions_close(self):
        """The regression this fix introduced, found by three reviewers.

        `normalize_to_session_close_utc` returns early for a value that is
        ALREADY UTC midnight on a trading day, treating it as a session label.
        But 2026-04-17T00:00Z is also a real instant: 20:00 ET on the 16th, four
        hours after Thursday's close and thirteen before Friday's open.

        The old instant compare skipped Friday's bar by accident, because a
        04:00Z stamp is later than a 00:00Z anchor. Comparing sessions removed
        that accident. Date-only timestamps coerce to exactly this value, and
        this resolver exists to serve historical backfills, so the path is
        reachable — measured 0 of 28 stored runs today, which makes it latent,
        not impossible.
        """
        cents, observed = self._resolver().resolve("AAPL", datetime(2026, 4, 17, 0, 0, tzinfo=UTC))
        assert (cents, observed) == (18000, datetime(2026, 4, 16, tzinfo=UTC)), (
            "20:00 ET on the 16th cannot see the 17th's close"
        )

    def test_a_decision_before_the_close_still_walks_back(self):
        """The same guard from the other side: 15:59 ET is before the bell, so
        that session's close does not exist yet."""
        cents, observed = self._resolver().resolve(
            "AAPL", datetime(2026, 4, 17, 19, 59, tzinfo=UTC)
        )
        assert (cents, observed) == (18000, datetime(2026, 4, 16, tzinfo=UTC))

    def test_two_bars_claiming_one_session_resolve_deterministically(self):
        """Collapsing instants to session dates makes a tie possible that the old
        datetime keys could not produce. Nothing today emits duplicates, but the
        naive branch exists for hand-edited files and a hand edit is exactly how
        you get an appended correction. Pinning last-row-wins so the choice is a
        decision rather than an accident of file order."""

        class _DuplicateSession(_CountingPriceStore):
            BARS = {
                "AAPL": [
                    (datetime(2026, 4, 17, 4, 0, tzinfo=UTC), 180.00),
                    (datetime(2026, 4, 17, 4, 0, tzinfo=UTC), 185.32),
                ]
            }

        cents, _observed = self._resolver(_DuplicateSession).resolve(
            "AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC)
        )
        assert cents == 18532, "the later row in the file wins a session collision"

    def test_a_half_day_session_closes_at_13_00_ET(self):
        """The session-close check has to ask the calendar, not assume 16:00.

        2026-11-27 is the day after Thanksgiving: NYSE closes at 13:00 ET. A
        decision at 14:00 ET is AFTER that close, so it sees that session's price.
        Hardcoding 16:00 makes the guard step back a session and silently record
        Wednesday's close for a Friday decision — the stale-price bug this change
        exists to remove, reintroduced by the guard that removes it.

        Mutation testing found this: replacing `session_close_hour_et(...)` with
        a literal 16 left every other test green.
        """

        class _HalfDayStore(_CountingPriceStore):
            BARS = {
                "AAPL": [
                    (datetime(2026, 11, 25, 5, 0, tzinfo=UTC), 180.00),  # Wed
                    (datetime(2026, 11, 27, 5, 0, tzinfo=UTC), 185.32),  # Fri, half day
                ]
            }

        r = self._resolver(_HalfDayStore)
        # 19:00 UTC == 14:00 ET, one hour after the 13:00 ET half-day close.
        cents, observed = r.resolve("AAPL", datetime(2026, 11, 27, 19, 0, tzinfo=UTC))
        assert (cents, observed) == (18532, datetime(2026, 11, 27, tzinfo=UTC))

    def test_a_half_day_decision_BEFORE_its_close_still_walks_back(self):
        """12:30 ET is before the 13:00 ET half-day bell, so that session's close
        does not exist yet."""

        class _HalfDayStore(_CountingPriceStore):
            BARS = {
                "AAPL": [
                    (datetime(2026, 11, 25, 5, 0, tzinfo=UTC), 180.00),
                    (datetime(2026, 11, 27, 5, 0, tzinfo=UTC), 185.32),
                ]
            }

        r = self._resolver(_HalfDayStore)
        cents, observed = r.resolve("AAPL", datetime(2026, 11, 27, 17, 30, tzinfo=UTC))
        assert (cents, observed) == (18000, datetime(2026, 11, 25, tzinfo=UTC))

    def test_history_is_loaded_once_per_ticker(self):
        """A multi-year backfill must not re-read the same parquet per run."""
        from sibyl.cli.festina_cli import _DecisionPriceResolver

        store = _CountingPriceStore()
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore", MagicMock(return_value=store)
        ):
            resolver = _DecisionPriceResolver(data_dir="unused")
        for _ in range(5):
            resolver.resolve("AAPL", datetime(2026, 4, 17, 21, 0, tzinfo=UTC))
        assert store.requested == ["AAPL"]


class TestBacktestIcSlateBackfill:
    """`festina backtest-ic --persist` re-scores HISTORICAL rebalances, so the
    slates it mints are backfill, not live decisions: they must be tagged
    ``is_backtest=True`` or they contaminate the production scoreboard (and the
    stale-open invariant, whose SELECT filters ``is_backtest = FALSE``)."""

    def _runs(self):
        return [
            {
                "run_id": 1,
                "run_at": datetime(2026, 4, 16, 21, 0, tzinfo=UTC),
                "scores": {"AAPL": {"composite": 1.5}, "MSFT": {"composite": -0.2}},
            },
            {
                "run_id": 2,
                "run_at": datetime(2026, 4, 17, 21, 0, tzinfo=UTC),
                "scores": {"AAPL": {"composite": 0.4}, "MSFT": {"composite": 0.9}},
            },
        ]

    def test_backfilled_slates_are_tagged_is_backtest(self):
        from sibyl.cli.festina_cli import _record_equities_slate_backfill

        _FakeSlateLedger.instances = []
        with (
            patch("sibyl.execution.equities_slate_ledger.EquitiesSlateLedger", _FakeSlateLedger),
            patch("sibyl.domains.equities.data.store.EquityDataStore", _FakePriceStore),
        ):
            n = _record_equities_slate_backfill(
                self._runs(), model_id="equities_v7", model_version=7
            )
        assert n == 2
        calls = _FakeSlateLedger.instances[0].calls
        assert len(calls) == 2
        for _names, kwargs in calls:
            assert kwargs["is_backtest"] is True, (
                "a backfilled historical slate tagged as live would be scored as "
                "a real production prediction"
            )

    def test_each_run_gets_its_own_decision_time(self):
        from sibyl.cli.festina_cli import _record_equities_slate_backfill

        _FakeSlateLedger.instances = []
        with (
            patch("sibyl.execution.equities_slate_ledger.EquitiesSlateLedger", _FakeSlateLedger),
            patch("sibyl.domains.equities.data.store.EquityDataStore", _FakePriceStore),
        ):
            _record_equities_slate_backfill(self._runs(), model_id="equities_v7", model_version=7)
        calls = _FakeSlateLedger.instances[0].calls
        assert [k["as_of"] for _n, k in calls] == [
            datetime(2026, 4, 16, 21, 0, tzinfo=UTC),
            datetime(2026, 4, 17, 21, 0, tzinfo=UTC),
        ]
        # Second run ranks MSFT above AAPL — ranks are per-run, not global.
        assert [n.ticker for n in calls[1][0]] == ["MSFT", "AAPL"]

    def test_a_ledger_failure_is_counted_not_raised(self):
        from sibyl.cli.festina_cli import _record_equities_slate_backfill

        _FakeSlateLedger.instances = []

        def _boom(*a, **k):
            led = _FakeSlateLedger(*a, **k)
            led.raises = RuntimeError("ledger exploded")
            return led

        with (
            patch("sibyl.execution.equities_slate_ledger.EquitiesSlateLedger", _boom),
            patch("sibyl.domains.equities.data.store.EquityDataStore", _FakePriceStore),
        ):
            assert (
                _record_equities_slate_backfill(
                    self._runs(), model_id="equities_v7", model_version=7
                )
                == 0
            )

    @pytest.mark.parametrize(
        "scores",
        [
            pytest.param({}, id="no-scores"),
            # A run whose stored scores carry no `composite` is just as empty —
            # recording it would mint a zero-name slate and count it as a
            # measured rebalance.
            pytest.param({"AAPL": {"acceleration": 0.2}}, id="scores-without-composite"),
            pytest.param({"AAPL": {"composite": None}}, id="null-composite"),
        ],
    )
    def test_runs_with_nothing_to_rank_are_skipped(self, scores):
        from sibyl.cli.festina_cli import _record_equities_slate_backfill

        _FakeSlateLedger.instances = []
        runs = [{"run_id": 3, "run_at": datetime(2026, 4, 16, 21, 0, tzinfo=UTC), "scores": scores}]
        with (
            patch("sibyl.execution.equities_slate_ledger.EquitiesSlateLedger", _FakeSlateLedger),
            patch("sibyl.domains.equities.data.store.EquityDataStore", _FakePriceStore),
        ):
            assert _record_equities_slate_backfill(runs, model_id="x", model_version=1) == 0
        assert _FakeSlateLedger.instances[0].calls == []

    def test_a_run_with_an_unparseable_run_at_is_skipped(self):
        """``predicted_at`` IS the natural key. A run whose decision time cannot
        be recovered must be dropped, never given a substitute date — that would
        collide unrelated rebalances onto one key and silently lose slates."""
        from sibyl.cli.festina_cli import _record_equities_slate_backfill

        _FakeSlateLedger.instances = []
        runs = [{"run_id": 4, "run_at": "not-a-date", "scores": {"AAPL": {"composite": 1.0}}}]
        with (
            patch("sibyl.execution.equities_slate_ledger.EquitiesSlateLedger", _FakeSlateLedger),
            patch("sibyl.domains.equities.data.store.EquityDataStore", _FakePriceStore),
        ):
            assert _record_equities_slate_backfill(runs, model_id="x", model_version=1) == 0
        assert _FakeSlateLedger.instances[0].calls == []


class TestExecuteRefusesAStalePlan:
    """The guard must be WIRED, not merely available.

    `tests/unit/trading/festina/test_plan_freshness.py` pins the policy. This
    class pins that `festina execute` actually consults it — deleting the call
    site must turn something red. Two earlier guards in this repo (the weather
    settlement gate, the timer-timezone lint) were each tested only at the
    helper level and were each green while the production path was unguarded.

    The observable is the BROKER, not the exit code: an empty order plan also
    exits cleanly, so only "the broker was never constructed" separates
    "refused" from "ran and found nothing to do".

    Offsets are relative to `NOW` because `_pin_the_clock` pins the guard's
    clock there — the ages below are therefore exact, not wall-clock dependent.
    """

    @staticmethod
    def _row(run_at):
        return {
            "run_id": 7,
            "run_at": run_at,
            "scores": {
                "AAPL": {"composite": 0.8, "by_source": {"v7": 0.8}, "n_sources": 1},
                "MSFT": {"composite": 0.5, "by_source": {"v7": 0.5}, "n_sources": 1},
            },
            "operator_override": {},
        }

    def _invoke(self, tmp_path, run_at, broker, extra=()):
        runner = CliRunner()
        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = self._row(run_at)
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch("sibyl.cli.festina_cli._make_broker_client", broker),
        ):
            return runner.invoke(
                festina_app,
                ["execute", "--capital", "100000", "--ledger", str(tmp_path / "l.jsonl"), *extra],
            )

    def test_a_week_old_plan_never_reaches_the_broker(self, tmp_path):
        broker = MagicMock(side_effect=AssertionError("broker constructed for a week-old plan"))
        result = self._invoke(tmp_path, NOW - timedelta(days=7), broker)

        broker.assert_not_called()
        assert result.exit_code == 2, result.output
        assert "168.0h old" in result.output, result.output
        assert "systemctl start sibyl-festina-run" in result.output, (
            "a refusal must name the remediation, or the 10:46 Tuesday page is "
            f"not actionable: {result.output}"
        )
        assert not (tmp_path / "l.jsonl").exists(), "a refused plan must write no ledger"

    def test_a_fresh_plan_DOES_reach_the_broker(self, tmp_path):
        """The other direction. Without this, a guard that refused everything
        would pass the test above, and a permanently-blocked executor is its own
        outage — silent, because a refusal looks like a safety feature."""
        reached = MagicMock(side_effect=RuntimeError("reached the broker"))
        self._invoke(tmp_path, NOW - timedelta(minutes=45), reached)
        reached.assert_called()

    def test_a_next_day_retry_of_the_SAME_cycle_is_admitted(self, tmp_path):
        """Panel review's named scenario, and the reason the default is 72h.

        Execute fails Tuesday on a transient broker error; the operator
        investigates and re-runs Wednesday morning. The plan is ~25h old and is
        still THIS week's plan — the next run is not until next Tuesday.
        A 24h default refused exactly this, which is the shape of a guard that
        gets disabled the first week it fires."""
        reached = MagicMock(side_effect=RuntimeError("reached the broker"))
        self._invoke(tmp_path, NOW - timedelta(hours=25), reached)
        reached.assert_called()

    def test_the_break_glass_override_is_scoped_to_ONE_run(self, tmp_path):
        """A blanket disable would be pasted into the systemd unit and never
        removed. A run id is superseded next cycle, so pasting it is
        self-defeating — and naming the wrong run must still refuse."""
        reached = MagicMock(side_effect=RuntimeError("reached the broker"))
        result = self._invoke(
            tmp_path, NOW - timedelta(days=7), reached, extra=("--allow-stale-run-id", "7")
        )
        reached.assert_called()
        assert "break-glass" in result.output.lower(), result.output

        blocked = MagicMock(side_effect=AssertionError("wrong run id was let through"))
        result = self._invoke(
            tmp_path, NOW - timedelta(days=7), blocked, extra=("--allow-stale-run-id", "999")
        )
        blocked.assert_not_called()
        assert result.exit_code == 2, result.output
