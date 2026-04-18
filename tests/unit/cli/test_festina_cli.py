"""CliRunner-based tests for `sibyl festina` commands.

Covers error paths that were entirely uncovered before: run with no
sources, empty tickers file, gate/briefing with no runs, persistence
failure. Uses `typer.testing.CliRunner` for end-to-end invocation
with mocked FestinaRunRepository where PG would otherwise be required.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from sibyl.cli.festina_cli import festina_app

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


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
