"""Tests for PipelineRunner and Unix-style supervisor wrappers."""

from __future__ import annotations

import time

import pytest

from sibyl.supervisor.unix_runner import (
    AnalystRunner,
    PipelineConfig,
    PipelineRunner,
    RetrainerRunner,
    RunInput,
    RunResult,
    WatcherRunner,
)

# ── Config tests ─────────────────────────────────────────────────────────────


class TestConfig:
    def test_defaults(self):
        cfg = PipelineConfig()
        assert cfg.timeout_s == 300.0
        assert cfg.dry_run is False
        assert cfg.stop_on_error is True
        assert cfg.max_retries == 1
        assert cfg.log_intermediate is True

    def test_custom_values(self):
        cfg = PipelineConfig(timeout_s=60.0, dry_run=True, max_retries=3)
        assert cfg.timeout_s == 60.0
        assert cfg.dry_run is True
        assert cfg.max_retries == 3

    def test_frozen(self):
        cfg = PipelineConfig()
        with pytest.raises(AttributeError):
            cfg.timeout_s = 999.0  # type: ignore[misc]


# ── RunInput tests ───────────────────────────────────────────────────────────


class TestRunInput:
    def test_creation(self):
        inp = RunInput(data={"key": "val"}, metadata={"domain": "crypto"}, step_name="test")
        assert inp.data == {"key": "val"}
        assert inp.metadata == {"domain": "crypto"}
        assert inp.step_name == "test"

    def test_defaults(self):
        inp = RunInput(data={})
        assert inp.metadata == {}
        assert inp.step_name == ""

    def test_frozen(self):
        inp = RunInput(data={"a": 1})
        with pytest.raises(AttributeError):
            inp.step_name = "changed"  # type: ignore[misc]


# ── RunResult tests ──────────────────────────────────────────────────────────


class TestRunResult:
    def test_creation(self):
        res = RunResult(success=True, output={"x": 1})
        assert res.success is True
        assert res.output == {"x": 1}
        assert res.error is None
        assert res.duration_s == 0.0
        assert res.step_name == ""
        assert res.retries == 0

    def test_mutable(self):
        res = RunResult(success=False, output={})
        res.success = True
        res.step_name = "updated"
        assert res.success is True
        assert res.step_name == "updated"


# ── WatcherRunner tests ─────────────────────────────────────────────────────


class TestWatcherRunner:
    def test_dry_run(self):
        runner = WatcherRunner(config=PipelineConfig(dry_run=True))
        result = runner.run(RunInput(data={"domains": ["crypto", "nfl"]}))
        assert result.success is True
        assert result.output["dry_run"] is True
        assert result.duration_s >= 0

    def test_normal_no_alerts(self):
        runner = WatcherRunner()
        inp = RunInput(
            data={
                "domains": ["crypto"],
                "crypto_metrics": {"drawdown_pct": 0.05},
            },
        )
        result = runner.run(inp)
        assert result.success is True
        assert result.output["domains_scanned"] == ["crypto"]
        assert result.output["alerts"] == []
        assert result.output["refits_queued"] == []

    def test_normal_with_alert(self):
        runner = WatcherRunner()
        inp = RunInput(
            data={
                "domains": ["crypto"],
                "crypto_metrics": {"drawdown_pct": 0.20},
            },
        )
        result = runner.run(inp)
        assert result.success is True
        assert len(result.output["alerts"]) == 1
        assert "crypto" in result.output["refits_queued"]

    def test_invalid_input(self):
        runner = WatcherRunner()
        # RunInput.data is always a dict due to type annotation, but test
        # the validation guard by passing a non-dict value at runtime.
        bad_input = RunInput.__new__(RunInput)
        object.__setattr__(bad_input, "data", "not_a_dict")
        object.__setattr__(bad_input, "metadata", {})
        object.__setattr__(bad_input, "step_name", "bad")
        result = runner.run(bad_input)
        assert result.success is False
        assert "dict" in result.error

    def test_no_festina_probe_means_no_festina_signals(self):
        runner = WatcherRunner()  # no festina_probe injected
        result = runner.run(RunInput(data={"domains": []}))
        assert result.output["festina_stale"] is False
        assert result.output["festina_probe_error"] is False
        assert result.output["alerts"] == []

    def test_festina_stale_surfaces_as_alert(self):
        from unittest.mock import MagicMock

        probe = MagicMock()
        probe.check.return_value = MagicMock(
            is_stale=True,
            probe_error=False,
            message="latest Festina run was 15d 2h ago (threshold 10d); weekly cadence broken",
        )
        runner = WatcherRunner(festina_probe=probe)
        result = runner.run(RunInput(data={"domains": []}))
        assert result.output["festina_stale"] is True
        assert result.output["festina_probe_error"] is False
        assert any("festina: " in a and "cadence broken" in a for a in result.output["alerts"])

    def test_festina_probe_error_surfaces_separately(self):
        from unittest.mock import MagicMock

        probe = MagicMock()
        probe.check.return_value = MagicMock(
            is_stale=False,
            probe_error=True,
            message="probe failed: pg down",
        )
        runner = WatcherRunner(festina_probe=probe)
        result = runner.run(RunInput(data={"domains": []}))
        assert result.output["festina_stale"] is False
        assert result.output["festina_probe_error"] is True
        assert any("festina-probe:" in a for a in result.output["alerts"])

    def test_festina_probe_raising_does_not_break_watcher(self):
        from unittest.mock import MagicMock

        probe = MagicMock()
        probe.check.side_effect = RuntimeError("probe internals broken")
        runner = WatcherRunner(festina_probe=probe)
        result = runner.run(RunInput(data={"domains": ["crypto"]}))
        # Watcher still succeeds; festina-probe alert records the failure.
        assert result.success is True
        assert result.output["festina_probe_error"] is True
        assert any("unexpected error" in a for a in result.output["alerts"])

    def test_festina_stale_coexists_with_domain_alerts(self):
        from unittest.mock import MagicMock

        probe = MagicMock()
        probe.check.return_value = MagicMock(
            is_stale=True, probe_error=False, message="too old"
        )
        runner = WatcherRunner(festina_probe=probe)
        result = runner.run(
            RunInput(
                data={
                    "domains": ["crypto"],
                    "crypto_metrics": {"drawdown_pct": 0.20},
                }
            )
        )
        alerts = result.output["alerts"]
        assert any("crypto:" in a for a in alerts)
        assert any("festina:" in a for a in alerts)

    def test_probe_error_wins_over_is_stale_when_both_true(self):
        # Defensive: if a future probe ever sets both flags, we surface the
        # probe-error path (staleness is UNKNOWN, not definitely stale).
        from unittest.mock import MagicMock

        probe = MagicMock()
        probe.check.return_value = MagicMock(
            is_stale=True, probe_error=True, message="probe failed: bad state"
        )
        runner = WatcherRunner(festina_probe=probe)
        result = runner.run(RunInput(data={"domains": []}))
        assert result.output["festina_probe_error"] is True
        assert result.output["festina_stale"] is False
        festina_alerts = [a for a in result.output["alerts"] if "festina" in a]
        # Exactly one festina-related alert (the probe-error), not two.
        assert len(festina_alerts) == 1
        assert festina_alerts[0].startswith("festina-probe:")


# ── RetrainerRunner tests ────────────────────────────────────────────────────


class TestRetrainerRunner:
    def test_dry_run(self):
        runner = RetrainerRunner(config=PipelineConfig(dry_run=True))
        result = runner.run(RunInput(data={"refits_queued": ["crypto"]}))
        assert result.success is True
        assert result.output["dry_run"] is True

    def test_normal(self):
        runner = RetrainerRunner()
        result = runner.run(RunInput(data={"refits_queued": ["crypto", "nfl"]}))
        assert result.success is True
        assert result.output["retrained"] == ["crypto", "nfl"]
        assert result.output["skipped"] == []


# ── AnalystRunner tests ──────────────────────────────────────────────────────


class TestAnalystRunner:
    def test_dry_run(self):
        runner = AnalystRunner(config=PipelineConfig(dry_run=True))
        result = runner.run(RunInput(data={"retrained": ["crypto"]}))
        assert result.success is True
        assert result.output["dry_run"] is True

    def test_normal(self):
        runner = AnalystRunner()
        result = runner.run(RunInput(data={"retrained": ["crypto", "nfl"]}))
        assert result.success is True
        assert "2" in result.output["diagnosis"]


# ── PipelineRunner.pipe tests ────────────────────────────────────────────────


class TestPipe:
    def test_three_steps_sequential(self):
        """Output of each step is piped as input to the next."""
        watcher = WatcherRunner()
        retrainer = RetrainerRunner()
        analyst = AnalystRunner()

        runner = PipelineRunner()
        results = runner.pipe(
            [
                ("watcher", watcher.run),
                ("retrainer", retrainer.run),
                ("analyst", analyst.run),
            ],
            RunInput(
                data={
                    "domains": ["crypto"],
                    "crypto_metrics": {"drawdown_pct": 0.20},
                },
            ),
        )

        assert len(results) == 3
        assert all(r.success for r in results)
        # Watcher found alert → retrainer picked it up → analyst diagnosed
        assert "crypto" in results[0].output["refits_queued"]
        assert "crypto" in results[1].output["retrained"]
        assert "diagnosis" in results[2].output

    def test_stop_on_error(self):
        """When stop_on_error=True, subsequent steps are skipped."""

        def failing_step(inp: RunInput) -> RunResult:
            return RunResult(success=False, output={}, error="boom")

        def ok_step(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"ok": True})

        runner = PipelineRunner(config=PipelineConfig(stop_on_error=True, max_retries=0))
        results = runner.pipe(
            [("step1", ok_step), ("step2", failing_step), ("step3", ok_step)],
            RunInput(data={}),
        )

        assert len(results) == 3
        assert results[0].success is True
        assert results[1].success is False
        assert results[1].error == "boom"
        assert results[2].success is False
        assert "skipped" in results[2].error

    def test_continue_on_error(self):
        """When stop_on_error=False, subsequent steps still run."""

        def failing_step(inp: RunInput) -> RunResult:
            return RunResult(success=False, output={"partial": True}, error="oops")

        def ok_step(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"ok": True})

        runner = PipelineRunner(
            config=PipelineConfig(stop_on_error=False, max_retries=0),
        )
        results = runner.pipe(
            [("step1", failing_step), ("step2", ok_step)],
            RunInput(data={}),
        )

        assert len(results) == 2
        assert results[0].success is False
        assert results[1].success is True


# ── PipelineRunner.run_step tests ────────────────────────────────────────────


class TestRunStep:
    def test_success(self):
        def ok(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"done": True})

        runner = PipelineRunner()
        result = runner.run_step("ok", ok, RunInput(data={}))
        assert result.success is True
        assert result.step_name == "ok"

    def test_timeout(self):
        def slow(inp: RunInput) -> RunResult:
            time.sleep(5)
            return RunResult(success=True, output={})

        runner = PipelineRunner(config=PipelineConfig(timeout_s=0.1, max_retries=0))
        result = runner.run_step("slow", slow, RunInput(data={}))
        assert result.success is False
        assert "timeout" in result.error

    def test_retry_on_failure(self):
        call_count = 0

        def flaky(inp: RunInput) -> RunResult:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                return RunResult(success=False, output={}, error="transient")
            return RunResult(success=True, output={"recovered": True})

        runner = PipelineRunner(config=PipelineConfig(max_retries=2))
        result = runner.run_step("flaky", flaky, RunInput(data={}))
        assert result.success is True
        assert result.retries == 2
        assert call_count == 3


# ── PipelineRunner.run_parallel tests ────────────────────────────────────────


class TestRunParallel:
    def test_three_parallel(self):
        def step_a(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"id": "a"})

        def step_b(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"id": "b"})

        def step_c(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"id": "c"})

        runner = PipelineRunner()
        results = runner.run_parallel(
            [("a", step_a), ("b", step_b), ("c", step_c)],
            RunInput(data={}),
        )

        assert len(results) == 3
        assert all(r.success for r in results)
        ids = {r.output["id"] for r in results}
        assert ids == {"a", "b", "c"}

    def test_mixed_results(self):
        def ok(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"ok": True})

        def fail(inp: RunInput) -> RunResult:
            return RunResult(success=False, output={}, error="nope")

        runner = PipelineRunner(config=PipelineConfig(max_retries=0))
        results = runner.run_parallel(
            [("ok1", ok), ("fail1", fail), ("ok2", ok)],
            RunInput(data={}),
        )

        assert len(results) == 3
        assert results[0].success is True
        assert results[1].success is False
        assert results[2].success is True


# ── Edge cases ───────────────────────────────────────────────────────────────


class TestEdgeCases:
    def test_empty_steps_pipe(self):
        runner = PipelineRunner()
        results = runner.pipe([], RunInput(data={}))
        assert results == []

    def test_empty_steps_parallel(self):
        runner = PipelineRunner()
        results = runner.run_parallel([], RunInput(data={}))
        assert results == []

    def test_single_step_pipe(self):
        def only(inp: RunInput) -> RunResult:
            return RunResult(success=True, output={"solo": True})

        runner = PipelineRunner()
        results = runner.pipe([("only", only)], RunInput(data={}))
        assert len(results) == 1
        assert results[0].success is True

    def test_all_fail(self):
        def fail(inp: RunInput) -> RunResult:
            return RunResult(success=False, output={}, error="bad")

        runner = PipelineRunner(config=PipelineConfig(stop_on_error=True, max_retries=0))
        results = runner.pipe(
            [("f1", fail), ("f2", fail), ("f3", fail)],
            RunInput(data={}),
        )

        assert len(results) == 3
        assert results[0].success is False
        assert results[0].error == "bad"
        # f2 and f3 should be skipped
        assert results[1].success is False
        assert "skipped" in results[1].error
        assert results[2].success is False
        assert "skipped" in results[2].error
