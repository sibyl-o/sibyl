"""Unit tests for scripts/service_watchdog.py.

Mocks every subprocess / LLM / webhook call — no live systemctl, no
journalctl, no network. Real-world motivating scenario:
``sibyl-paper-crypto.service`` stuck in
``activating (auto-restart) (Result: timeout)`` since 17:50 EDT
yesterday — this suite locks in detection of exactly that pattern.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "service_watchdog.py"

spec = importlib.util.spec_from_file_location("service_watchdog", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
# Register before exec_module so dataclass(frozen=True) decoration works
# on Python 3.13 (frozen dataclasses consult sys.modules during decoration).
sys.modules["service_watchdog"] = mod
spec.loader.exec_module(mod)


# ─── Sample fixtures ─────────────────────────────────────────────────────


SAMPLE_SHOW_OUTPUT_LOOPING = """ActiveState=activating
SubState=auto-restart
NRestarts=87
Result=timeout
ExecMainStatus=0
"""


SAMPLE_SHOW_OUTPUT_HEALTHY = """ActiveState=active
SubState=running
NRestarts=0
Result=success
ExecMainStatus=0
"""


SAMPLE_SHOW_OUTPUT_FAILED_BUT_NOT_LOOPING = """ActiveState=failed
SubState=failed
NRestarts=2
Result=exit-code
ExecMainStatus=1
"""


SAMPLE_LIST_UNITS_OUTPUT = """sibyl-paper-crypto.service           loaded activating auto-restart Sibyl paper crypto trader
sibyl-monitor.service                loaded active     running       Sibyl monitor
sibyl-festina-execute.service        loaded active     running       Festina executor
sibyl-tournament-rank.timer          loaded active     waiting       Tournament rank timer
"""


SAMPLE_JOURNAL = """Apr 24 17:50:01 host systemd[1]: sibyl-paper-crypto.service: Main process exited, code=exited, status=0/SUCCESS
Apr 24 17:50:01 host systemd[1]: sibyl-paper-crypto.service: Scheduled restart job, restart counter is at 86.
Apr 24 17:50:03 host python[12345]: ConfigError: paper_crypto.toml: missing required key 'venues'
"""


# ─── parse_show_output ───────────────────────────────────────────────────


class TestParseShowOutput:
    def test_parses_restart_loop_state(self) -> None:
        state = mod.parse_show_output(SAMPLE_SHOW_OUTPUT_LOOPING, "sibyl-paper-crypto.service")
        assert state.unit == "sibyl-paper-crypto.service"
        assert state.active_state == "activating"
        assert state.sub_state == "auto-restart"
        assert state.n_restarts == 87
        assert state.result == "timeout"
        assert state.is_restart_loop(threshold=5) is True

    def test_parses_healthy_state(self) -> None:
        state = mod.parse_show_output(SAMPLE_SHOW_OUTPUT_HEALTHY, "sibyl-monitor.service")
        assert state.active_state == "active"
        assert state.sub_state == "running"
        assert state.n_restarts == 0
        assert state.is_restart_loop(threshold=5) is False

    def test_parses_failed_but_not_in_loop(self) -> None:
        """failed != activating; should NOT count as a restart loop."""
        state = mod.parse_show_output(SAMPLE_SHOW_OUTPUT_FAILED_BUT_NOT_LOOPING, "sibyl-x.service")
        assert state.active_state == "failed"
        assert state.is_restart_loop(threshold=5) is False

    def test_handles_missing_nrestarts(self) -> None:
        text = "ActiveState=active\nSubState=running\n"
        state = mod.parse_show_output(text, "x.service")
        assert state.n_restarts == 0

    def test_handles_garbage_nrestarts(self) -> None:
        text = "ActiveState=activating\nSubState=auto-restart\nNRestarts=not-a-number\n"
        state = mod.parse_show_output(text, "x.service")
        assert state.n_restarts == 0


# ─── detect_restart_loops ────────────────────────────────────────────────


class TestDetectRestartLoops:
    def test_detects_unit_above_threshold(self) -> None:
        # show_fn is injected: returns looping state for the target unit only.
        def fake_show(unit: str) -> mod.UnitState:
            return mod.UnitState(
                unit=unit,
                active_state="activating",
                sub_state="auto-restart",
                n_restarts=87,
                result="timeout",
                exec_main_status="0",
            )

        units = ["sibyl-paper-crypto.service"]
        out = mod.detect_restart_loops(units, threshold=5, show_fn=fake_show)
        assert len(out) == 1
        assert out[0].unit == "sibyl-paper-crypto.service"
        assert out[0].n_restarts == 87

    def test_skips_unit_below_threshold(self) -> None:
        def fake_show(unit: str) -> mod.UnitState:
            return mod.UnitState(
                unit=unit,
                active_state="activating",
                sub_state="auto-restart",
                n_restarts=2,  # below default threshold
                result="timeout",
                exec_main_status="0",
            )

        out = mod.detect_restart_loops(["x.service"], threshold=5, show_fn=fake_show)
        assert out == []

    def test_skips_healthy_units(self) -> None:
        def fake_show(unit: str) -> mod.UnitState:
            return mod.UnitState(
                unit=unit,
                active_state="active",
                sub_state="running",
                n_restarts=0,
                result="success",
                exec_main_status="0",
            )

        out = mod.detect_restart_loops(
            ["sibyl-monitor.service", "sibyl-festina-execute.service"],
            threshold=5,
            show_fn=fake_show,
        )
        assert out == []


# ─── parse_llm_response ──────────────────────────────────────────────────


class TestParseLLMResponse:
    def test_parses_well_formed_response(self) -> None:
        text = (
            "The crypto paper trader is failing because the venues key is "
            "missing from configs/paper_crypto.toml.\n\n"
            '{"root_cause": "missing venues config", "severity": "high", '
            '"proposed_fix": "add venues=[...]", "should_auto_disable": true}'
        )
        pm = mod.parse_llm_response(text, "sibyl-paper-crypto.service")
        assert pm.parse_ok is True
        assert pm.root_cause == "missing venues config"
        assert pm.severity == "high"
        assert pm.should_auto_disable is True
        assert pm.unit == "sibyl-paper-crypto.service"

    def test_unparseable_falls_back_to_alert_only(self) -> None:
        # No JSON object at all → parse_ok=False, should_auto_disable=False.
        text = "I think the service is broken but I forgot to output JSON."
        pm = mod.parse_llm_response(text, "x.service")
        assert pm.parse_ok is False
        assert pm.should_auto_disable is False
        assert pm.severity == "medium"  # conservative fallback

    def test_string_truthy_should_disable_coerced(self) -> None:
        text = (
            "Analysis here.\n"
            '{"root_cause": "x", "severity": "critical", '
            '"proposed_fix": "y", "should_auto_disable": "true"}'
        )
        pm = mod.parse_llm_response(text, "x.service")
        assert pm.parse_ok is True
        assert pm.should_auto_disable is True

    def test_unknown_severity_falls_back_to_medium(self) -> None:
        text = (
            "Analysis.\n"
            '{"root_cause": "x", "severity": "catastrophic", '
            '"proposed_fix": "y", "should_auto_disable": false}'
        )
        pm = mod.parse_llm_response(text, "x.service")
        assert pm.severity == "medium"


# ─── append_postmortem ───────────────────────────────────────────────────


class TestAppendPostmortem:
    def test_appends_jsonl(self, tmp_path: Path) -> None:
        from datetime import UTC, datetime

        now = datetime(2026, 4, 24, 12, 0, 0, tzinfo=UTC)
        pm = mod.Postmortem(
            unit="sibyl-paper-crypto.service",
            timestamp=now.isoformat(),
            root_cause="x",
            severity="high",
            proposed_fix="y",
            should_auto_disable=True,
            raw_response="raw",
            parse_ok=True,
        )
        path = mod.append_postmortem(pm, tmp_path, now=now)
        assert path.exists()
        assert path.name == "postmortems_2026-04-24.jsonl"
        line = path.read_text(encoding="utf-8").strip()
        loaded = json.loads(line)
        assert loaded["unit"] == "sibyl-paper-crypto.service"
        assert loaded["severity"] == "high"

    def test_keys_by_unit_when_multiple(self, tmp_path: Path) -> None:
        """Two postmortems on the same day end up as two JSONL lines."""
        from datetime import UTC, datetime

        now = datetime(2026, 4, 24, 12, 0, 0, tzinfo=UTC)
        for unit in ("a.service", "b.service"):
            pm = mod.Postmortem(
                unit=unit,
                timestamp=now.isoformat(),
                root_cause="x",
                severity="medium",
                proposed_fix="y",
                should_auto_disable=False,
                raw_response="",
                parse_ok=True,
            )
            mod.append_postmortem(pm, tmp_path, now=now)
        target = tmp_path / "postmortems_2026-04-24.jsonl"
        lines = [json.loads(ln) for ln in target.read_text().splitlines() if ln.strip()]
        assert {ln["unit"] for ln in lines} == {"a.service", "b.service"}


# ─── load_config ─────────────────────────────────────────────────────────


class TestLoadConfig:
    def test_missing_file_uses_defaults(self, tmp_path: Path) -> None:
        cfg = mod.load_config(tmp_path / "does-not-exist.toml")
        assert cfg.retry_threshold == mod.DEFAULT_RETRY_THRESHOLD
        assert "sibyl-monitor.service" in cfg.essential_units

    def test_parses_essential_allowlist(self, tmp_path: Path) -> None:
        path = tmp_path / "watchdog.toml"
        path.write_text(
            "[defaults]\n"
            "retry_threshold = 7\n"
            "time_window_s = 1800\n"
            'essential_units = ["sibyl-monitor.service", "sibyl-festina-execute.service"]\n',
            encoding="utf-8",
        )
        cfg = mod.load_config(path)
        assert cfg.retry_threshold == 7
        assert cfg.time_window_s == 1800
        assert cfg.is_essential("sibyl-monitor.service") is True
        assert cfg.is_essential("sibyl-paper-crypto.service") is False


# ─── End-to-end run_watchdog ─────────────────────────────────────────────


class _FakeNotifier:
    """Stand-in for WebhookNotifier — records calls without HTTP."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.severities: list[str | None] = []

    def notify_sync(
        self,
        event_type: str,
        message: str,
        details: dict[str, Any],
        severity: str | None = None,
    ) -> bool:
        # `severity` mirrors the real WebhookNotifier signature — the watchdog
        # now routes its postmortem severity through it. A fake that lags the
        # real signature turns a TypeError into a swallowed "alert failed"
        # (the real notify is wrapped in except Exception), i.e. a green test
        # over a dead alert path.
        self.calls.append((event_type, message, details))
        self.severities.append(severity)
        return True


def _looping_state(unit: str, n_restarts: int = 87) -> Any:
    return mod.UnitState(
        unit=unit,
        active_state="activating",
        sub_state="auto-restart",
        n_restarts=n_restarts,
        result="timeout",
        exec_main_status="0",
    )


def _make_pm(unit: str, severity: str, should_disable: bool, parse_ok: bool = True) -> Any:
    return mod.Postmortem(
        unit=unit,
        timestamp="2026-04-24T12:00:00+00:00",
        root_cause="missing venues config",
        severity=severity,
        proposed_fix="add venues=[...]",
        should_auto_disable=should_disable,
        raw_response="raw",
        parse_ok=parse_ok,
    )


class TestRunWatchdog:
    def test_calls_llm_and_writes_postmortem(self, tmp_path: Path) -> None:
        captured_calls: list[dict[str, Any]] = []

        def fake_llm(*, state: Any, journal: str, model: str) -> Any:
            captured_calls.append({"unit": state.unit, "model": model, "journal": journal})
            return _make_pm(state.unit, "high", should_disable=True)

        disable_calls: list[str] = []

        def fake_disable(unit: str) -> tuple[bool, str]:
            disable_calls.append(unit)
            return True, ""

        notifier = _FakeNotifier()
        cfg = mod.WatchdogConfig(
            retry_threshold=5,
            essential_units=frozenset(),
        )
        result = mod.run_watchdog(
            config=cfg,
            output_dir=tmp_path,
            dry_run=False,
            list_fn=lambda: ["sibyl-paper-crypto.service"],
            show_fn=lambda u: _looping_state(u),
            journal_fn=lambda u, lines: SAMPLE_JOURNAL,
            llm_fn=fake_llm,
            disable_fn=fake_disable,
            notifier=notifier,
        )

        # LLM was called with the unit + journal.
        assert len(captured_calls) == 1
        assert captured_calls[0]["unit"] == "sibyl-paper-crypto.service"
        assert "sibyl-paper-crypto.service" in captured_calls[0]["journal"]

        # Postmortem written.
        assert result.postmortems_written == 1
        artifact = Path(result.artifact)
        assert artifact.exists()
        rec = json.loads(artifact.read_text().strip())
        assert rec["unit"] == "sibyl-paper-crypto.service"
        assert rec["severity"] == "high"

        # Disabled because severity=high, should_auto_disable=true, NOT essential.
        assert disable_calls == ["sibyl-paper-crypto.service"]
        assert result.units_disabled == 1
        assert result.actions[0]["wants_disable"] is True
        assert result.actions[0]["disabled"] is True

        # Webhook fired.
        assert len(notifier.calls) == 1
        assert "sibyl-paper-crypto.service" in notifier.calls[0][1]

    def test_dry_run_skips_disable_and_webhook(self, tmp_path: Path) -> None:
        disable_calls: list[str] = []
        notifier = _FakeNotifier()
        cfg = mod.WatchdogConfig(retry_threshold=5, essential_units=frozenset())

        def fake_llm(*, state: Any, journal: str, model: str) -> Any:
            return _make_pm(state.unit, "critical", should_disable=True)

        def fake_disable(unit: str) -> tuple[bool, str]:
            disable_calls.append(unit)
            return True, ""

        result = mod.run_watchdog(
            config=cfg,
            output_dir=tmp_path,
            dry_run=True,  # ← dry-run on
            list_fn=lambda: ["sibyl-paper-crypto.service"],
            show_fn=lambda u: _looping_state(u),
            journal_fn=lambda u, lines: SAMPLE_JOURNAL,
            llm_fn=fake_llm,
            disable_fn=fake_disable,
            notifier=notifier,
        )
        # Postmortem still written (dry-run still observes + records).
        assert result.postmortems_written == 1
        # But systemctl disable + webhook are skipped.
        assert disable_calls == []
        assert notifier.calls == []
        assert result.units_disabled == 0
        assert result.actions[0]["dry_run"] is True
        assert result.actions[0]["disabled"] is False

    def test_essential_unit_alerts_but_does_not_disable(self, tmp_path: Path) -> None:
        disable_calls: list[str] = []
        notifier = _FakeNotifier()
        cfg = mod.WatchdogConfig(
            retry_threshold=5,
            essential_units=frozenset({"sibyl-monitor.service"}),
        )

        def fake_llm(*, state: Any, journal: str, model: str) -> Any:
            return _make_pm(state.unit, "critical", should_disable=True)

        def fake_disable(unit: str) -> tuple[bool, str]:
            disable_calls.append(unit)
            return True, ""

        result = mod.run_watchdog(
            config=cfg,
            output_dir=tmp_path,
            dry_run=False,
            list_fn=lambda: ["sibyl-monitor.service"],
            show_fn=lambda u: _looping_state(u),
            journal_fn=lambda u, lines: SAMPLE_JOURNAL,
            llm_fn=fake_llm,
            disable_fn=fake_disable,
            notifier=notifier,
        )
        # Alert fired, but disable NOT called.
        assert disable_calls == []
        assert len(notifier.calls) == 1
        assert result.units_disabled == 0
        assert result.actions[0]["essential"] is True
        assert result.actions[0]["wants_disable"] is False
        # Postmortem still written.
        assert result.postmortems_written == 1

    def test_no_failing_units_writes_empty_file(self, tmp_path: Path) -> None:
        cfg = mod.WatchdogConfig(retry_threshold=5)

        def healthy(u: str) -> Any:
            return mod.UnitState(
                unit=u,
                active_state="active",
                sub_state="running",
                n_restarts=0,
                result="success",
                exec_main_status="0",
            )

        result = mod.run_watchdog(
            config=cfg,
            output_dir=tmp_path,
            dry_run=False,
            list_fn=lambda: ["sibyl-monitor.service", "sibyl-festina-execute.service"],
            show_fn=healthy,
            journal_fn=lambda u, lines: "",
            llm_fn=lambda **kw: pytest.fail("should not call LLM when nothing is failing"),
            disable_fn=lambda u: pytest.fail("should not disable healthy units"),
            notifier=_FakeNotifier(),
        )
        assert result.units_failing == 0
        assert result.postmortems_written == 0
        assert result.units_disabled == 0
        artifact = Path(result.artifact)
        assert artifact.exists()
        # Empty file is fine.
        assert artifact.read_text() == ""

    def test_low_severity_does_not_disable(self, tmp_path: Path) -> None:
        """should_auto_disable=true but severity=low → alert only, no disable."""
        disable_calls: list[str] = []
        notifier = _FakeNotifier()
        cfg = mod.WatchdogConfig(retry_threshold=5, essential_units=frozenset())

        def fake_llm(*, state: Any, journal: str, model: str) -> Any:
            return _make_pm(state.unit, "low", should_disable=True)

        def fake_disable(unit: str) -> tuple[bool, str]:
            disable_calls.append(unit)
            return True, ""

        result = mod.run_watchdog(
            config=cfg,
            output_dir=tmp_path,
            dry_run=False,
            list_fn=lambda: ["sibyl-x.service"],
            show_fn=lambda u: _looping_state(u),
            journal_fn=lambda u, lines: SAMPLE_JOURNAL,
            llm_fn=fake_llm,
            disable_fn=fake_disable,
            notifier=notifier,
        )
        assert disable_calls == []
        assert result.units_disabled == 0
        assert len(notifier.calls) == 1  # alert still fires
        assert result.actions[0]["wants_disable"] is False

    def test_llm_parse_failure_falls_back_to_alert(self, tmp_path: Path) -> None:
        """parse_ok=False should mean alert-only, never disable."""
        disable_calls: list[str] = []
        notifier = _FakeNotifier()
        cfg = mod.WatchdogConfig(retry_threshold=5, essential_units=frozenset())

        def fake_llm(*, state: Any, journal: str, model: str) -> Any:
            # parse_llm_response on garbage gives parse_ok=False,
            # severity=medium, should_auto_disable=False.
            return mod.parse_llm_response("LLM gave gibberish", state.unit)

        def fake_disable(unit: str) -> tuple[bool, str]:
            disable_calls.append(unit)
            return True, ""

        result = mod.run_watchdog(
            config=cfg,
            output_dir=tmp_path,
            dry_run=False,
            list_fn=lambda: ["sibyl-paper-crypto.service"],
            show_fn=lambda u: _looping_state(u),
            journal_fn=lambda u, lines: SAMPLE_JOURNAL,
            llm_fn=fake_llm,
            disable_fn=fake_disable,
            notifier=notifier,
        )
        # Postmortem written even on parse failure (so operator sees it).
        assert result.postmortems_written == 1
        artifact = Path(result.artifact)
        rec = json.loads(artifact.read_text().strip())
        assert rec["parse_ok"] is False
        # No auto-disable on parse failure.
        assert disable_calls == []
        assert result.units_disabled == 0
        # But alert fired.
        assert len(notifier.calls) == 1


# ─── list_sibyl_units (parsing only — subprocess is mocked) ──────────────


class TestListSibylUnits:
    def test_parses_listed_units(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(args: list[str], *, timeout: float = 15.0) -> tuple[int, str, str]:
            assert args[0] == "list-units"
            return 0, SAMPLE_LIST_UNITS_OUTPUT, ""

        monkeypatch.setattr(mod, "run_systemctl", fake_run)
        units = mod.list_sibyl_units()
        assert "sibyl-paper-crypto.service" in units
        assert "sibyl-monitor.service" in units
        assert "sibyl-tournament-rank.timer" in units
        assert all(u.startswith("sibyl-") for u in units)

    def test_returns_empty_on_systemctl_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(args: list[str], *, timeout: float = 15.0) -> tuple[int, str, str]:
            return 1, "", "no such unit"

        monkeypatch.setattr(mod, "run_systemctl", fake_run)
        assert mod.list_sibyl_units() == []


# ────────────────────── POSTMORTEM_PROMPT format guard ──────────────────────
#
# Regression guard for 2026-05-25: the prompt embeds a literal JSON example
# `{"root_cause": ...}` inside a markdown code fence. Python's str.format()
# treats `{` as a placeholder, so unescaped braces in the JSON example raised
# `KeyError: '"root_cause"'` every time the watchdog tried to format the
# prompt for a real unit. Fix: escape literal braces as `{{` / `}}`.


class TestPostmortemPromptFormats:
    def test_prompt_formats_without_keyerror(self) -> None:
        """The prompt's literal JSON example must not collide with str.format()."""
        result = mod.POSTMORTEM_PROMPT.format(
            unit="sibyl-test.service",
            active_state="failed",
            sub_state="dead",
            n_restarts=5,
            result="exit-code",
            exec_main_status="1",
            n_journal=200,
            journal="example journal\nmore lines",
        )
        # Should contain the LLM-facing JSON example verbatim.
        assert '{"root_cause":' in result
        assert '"should_auto_disable": true}' in result
        # Should substitute placeholders properly.
        assert "sibyl-test.service" in result
        assert "ActiveState: failed" in result
        assert "Recent journal (last 200 lines)" in result


class TestAlertSeverityCarriesPostmortem:
    """Sweep 2026-07-30: `alert()` computed an LLM-postmortem severity, then
    posted `system` at the registry default (info) — burying restart-loops,
    including AUTO-DISABLED units, in the digest channel. A restart-looping
    unit is never `failed`, so the liveness sweeper doesn't page for it
    either: this was the only chance to page and it whispered."""

    @staticmethod
    def _alert(pm_severity: str, disabled: bool, output_dir=None, unit="sibyl-foo.service"):
        from unittest.mock import MagicMock

        notifier = MagicMock()
        pm = mod.Postmortem(
            unit=unit,
            timestamp="2026-07-30T20:00:00+00:00",
            root_cause="rc",
            severity=pm_severity,
            proposed_fix="fix",
            should_auto_disable=False,
            raw_response="raw",
            parse_ok=True,
        )
        state = mod.UnitState(
            unit=unit,
            active_state="activating",
            sub_state="auto-restart",
            n_restarts=9,
            result="",
            exec_main_status="0",
        )
        mod.alert(
            pm=pm,
            state=state,
            disabled=disabled,
            notifier=notifier,
            # MUST be isolated: alert() persists a per-unit page-cooldown
            # stamp, and without this the tests write into the repo's real
            # data/watchdog/ and leak state into each other.
            output_dir=output_dir,
        )
        return notifier.notify_sync.call_args

    def test_high_severity_postmortem_pages_critical(self, tmp_path):
        _args, kwargs = self._alert("high", disabled=False, output_dir=tmp_path)
        assert kwargs["severity"] == "critical"

    def test_medium_maps_to_warning_and_low_to_info(self, tmp_path):
        med = self._alert("medium", disabled=False, output_dir=tmp_path, unit="a.service")
        low = self._alert("low", disabled=False, output_dir=tmp_path, unit="b.service")
        assert med[1]["severity"] == "warning"
        assert low[1]["severity"] == "info"

    def test_auto_disable_always_pages_critical(self, tmp_path):
        """The watchdog just STOPPED a service — that pages regardless of what
        the postmortem thought of the underlying fault."""
        _args, kwargs = self._alert("low", disabled=True, output_dir=tmp_path)
        assert kwargs["severity"] == "critical"

    def test_repeat_critical_is_cooldown_suppressed(self, tmp_path):
        """A 15-min timer + an ESSENTIAL unit (exempt from auto-disable) would
        otherwise page every tick forever; critical bypasses the notifier's
        own dedup, so the cooldown has to live here (panel review)."""
        first = self._alert("high", disabled=False, output_dir=tmp_path)
        assert first[1]["severity"] == "critical"
        second = self._alert("high", disabled=False, output_dir=tmp_path)
        # Each _alert builds a fresh mock: a suppressed page means notify_sync
        # was never called on it, so call_args is None.
        assert second is None, "repeat critical page should have been suppressed"

    def test_escalation_pages_through_the_cooldown(self, tmp_path):
        """A severity CHANGE is new information — never suppressed."""
        self._alert("medium", disabled=False, output_dir=tmp_path)
        esc = self._alert("high", disabled=False, output_dir=tmp_path)
        assert esc[1]["severity"] == "critical"

    def test_auto_disable_pages_even_within_the_cooldown(self, tmp_path):
        """The one-shot state change must never be swallowed by a cooldown
        started by the preceding detection pages."""
        self._alert("high", disabled=False, output_dir=tmp_path)
        disabled = self._alert("high", disabled=True, output_dir=tmp_path)
        assert disabled[1]["severity"] == "critical"
