"""Tests for the Architect daemon."""

import asyncio
import json

import pytest

from sibyl.architect.actions import ActionCatalog
from sibyl.architect.config import ArchitectConfig
from sibyl.architect.cross_domain import CrossDomainCorrelator
from sibyl.architect.daemon import ArchitectDaemon
from sibyl.architect.decision_engine import DecisionEngine
from sibyl.architect.feedback import FeedbackLoop
from sibyl.architect.reasoning import ReasoningEngine


def _make_watcher(emergencies=None, new_refits=None):
    """Create a mock watcher that returns a predefined result."""
    result = {
        "domains_scanned": ["crypto"],
        "new_refits": new_refits or [],
        "emergencies": emergencies or [],
        "domain_metrics": {},
    }
    return type("MockWatcher", (), {"run_cycle": lambda self: result})()


@pytest.fixture
def daemon(tmp_path):
    cfg = ArchitectConfig(
        db_path=":memory:",
        log_path=str(tmp_path / "architect_log.jsonl"),
        data_dir=str(tmp_path / "data"),
    )
    (tmp_path / "data").mkdir()
    d = ArchitectDaemon(config=cfg, once=True, dry_run=True)
    d.wire_watcher(_make_watcher())
    d.wire_cross_domain(CrossDomainCorrelator())
    d.wire_decision_engine(DecisionEngine())
    d.wire_reasoning(ReasoningEngine())
    d.wire_feedback(FeedbackLoop())
    d.wire_actions(ActionCatalog(dry_run=True))
    return d


class TestDaemonLifecycle:
    def test_start_stop(self, daemon):
        async def _run():
            await daemon.start()
            assert daemon.is_running
            await daemon.stop()
            assert not daemon.is_running

        asyncio.run(_run())

    def test_single_tick(self, daemon):
        async def _run():
            await daemon.start()
            result = await daemon.tick()
            await daemon.stop()
            return result

        result = asyncio.run(_run())
        assert result["tick"] == 1
        assert "timestamp" in result
        assert isinstance(result["actions"], list)

    def test_once_mode(self, daemon):
        async def _run():
            await daemon.start()
            await daemon.run()
            return daemon.tick_count

        count = asyncio.run(_run())
        assert count == 1

    def test_multiple_ticks(self, daemon):
        async def _run():
            await daemon.start()
            await daemon.tick()
            await daemon.tick()
            await daemon.tick()
            await daemon.stop()
            return daemon.tick_count

        count = asyncio.run(_run())
        assert count == 3


class TestDaemonTick:
    def test_tick_collects_state(self, daemon):
        async def _run():
            await daemon.start()
            result = await daemon.tick()
            await daemon.stop()
            return result

        result = asyncio.run(_run())
        assert "domains_scanned" in result

    def test_tick_runs_watcher(self, daemon):
        async def _run():
            await daemon.start()
            result = await daemon.tick()
            await daemon.stop()
            return result

        result = asyncio.run(_run())
        assert "watcher_summary" in result

    def test_tick_no_watcher(self, tmp_path):
        cfg = ArchitectConfig(
            db_path=":memory:",
            log_path=str(tmp_path / "log.jsonl"),
            data_dir=str(tmp_path / "data"),
        )
        (tmp_path / "data").mkdir()
        d = ArchitectDaemon(config=cfg, once=True)
        # No watcher wired

        async def _run():
            await d.start()
            result = await d.tick()
            await d.stop()
            return result

        result = asyncio.run(_run())
        assert result["watcher_summary"] == {}

    def test_tick_logs_to_jsonl(self, daemon, tmp_path):
        async def _run():
            await daemon.start()
            await daemon.tick()
            await daemon.stop()

        asyncio.run(_run())
        log_path = tmp_path / "architect_log.jsonl"
        assert log_path.exists()
        lines = log_path.read_text().strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["tick"] == 1

    def test_watcher_exception_handled(self, tmp_path):
        cfg = ArchitectConfig(
            db_path=":memory:",
            log_path=str(tmp_path / "log.jsonl"),
            data_dir=str(tmp_path / "data"),
        )
        (tmp_path / "data").mkdir()
        d = ArchitectDaemon(config=cfg, once=True)

        failing_watcher = type(
            "FailWatcher",
            (),
            {"run_cycle": lambda self: (_ for _ in ()).throw(RuntimeError("boom"))},
        )()
        d.wire_watcher(failing_watcher)

        async def _run():
            await d.start()
            result = await d.tick()
            await d.stop()
            return result

        result = asyncio.run(_run())
        assert result["watcher_summary"] == {"error": "watcher_failed"}


class TestAdaptiveInterval:
    def test_base_interval(self, daemon):
        result = {"watcher_summary": {}, "domains_scanned": ["crypto"], "cross_domain": {}}
        interval = daemon._compute_interval(result)
        assert interval == daemon.config.tick_interval_base_s

    def test_crisis_interval(self, daemon):
        result = {
            "watcher_summary": {"emergencies": ["crypto"]},
            "domains_scanned": ["crypto"],
            "cross_domain": {},
        }
        interval = daemon._compute_interval(result)
        assert interval == daemon.config.tick_interval_crisis_s

    def test_calm_interval(self, daemon):
        result = {
            "watcher_summary": {},
            "domains_scanned": [],
            "cross_domain": {},
        }
        interval = daemon._compute_interval(result)
        assert interval == daemon.config.tick_interval_calm_s


class TestDaemonProperties:
    def test_tick_count(self, daemon):
        assert daemon.tick_count == 0
        asyncio.run(daemon.start())
        assert daemon.tick_count == 0

    def test_is_running(self, daemon):
        assert daemon.is_running is False

    def test_config_access(self, daemon):
        assert daemon.config.dry_run is True

    def test_knowledge_graph_access(self, daemon):
        assert daemon.knowledge_graph is not None


class TestDaemonWiring:
    def test_wire_all_components(self, tmp_path):
        cfg = ArchitectConfig(
            db_path=":memory:",
            log_path=str(tmp_path / "log.jsonl"),
            data_dir=str(tmp_path / "data"),
        )
        (tmp_path / "data").mkdir()
        d = ArchitectDaemon(config=cfg)

        d.wire_watcher(_make_watcher())
        d.wire_cross_domain(CrossDomainCorrelator())
        d.wire_decision_engine(DecisionEngine())
        d.wire_reasoning(ReasoningEngine())
        d.wire_feedback(FeedbackLoop())
        d.wire_actions(ActionCatalog())

        assert d._watcher is not None
        assert d._cross_domain is not None
        assert d._decision_engine is not None

    def test_dry_run_override(self, tmp_path):
        cfg = ArchitectConfig(db_path=":memory:", dry_run=True)
        d = ArchitectDaemon(config=cfg, dry_run=False)
        assert d.config.dry_run is False

    def test_once_flag(self, tmp_path):
        d = ArchitectDaemon(once=True)
        assert d._once is True
        d2 = ArchitectDaemon(once=False)
        assert d2._once is False
