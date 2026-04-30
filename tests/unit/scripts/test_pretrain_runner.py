"""Unit tests for scripts/pretrain_runner.py.

Stage P1-3 ships a stub-only dispatcher; tests verify:
1. Each supported domain returns a structured summary dict
2. Each domain exits 0 (so systemd timers don't hit Restart= loops)
3. Unknown domains exit 1 with status='unknown_domain'
4. --dry-run surfaces the planned subprocess command for crypto/equities
5. JSON summary line is parseable for cron log aggregation
"""

from __future__ import annotations

import importlib.util
import json
import sys
from io import StringIO
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "pretrain_runner.py"

spec = importlib.util.spec_from_file_location("pretrain_runner", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["pretrain_runner"] = mod
spec.loader.exec_module(mod)


_ALL_DOMAINS = ["equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"]
_HAS_PRETRAINER = ["crypto", "equities"]
_STUB_ONLY = ["nfl", "mlb", "nhl", "weather", "economics"]


@pytest.fixture
def _mock_subprocess_ok(monkeypatch):
    """Replace _run_subprocess with a mock that returns success and
    records the invoked command."""
    calls: list = []

    def fake(cmd, timeout_s):
        calls.append({"cmd": list(cmd), "timeout_s": timeout_s})
        return {"returncode": 0, "stdout_tail": "ok", "stderr_tail": ""}

    monkeypatch.setattr(mod, "_run_subprocess", fake)
    return calls


@pytest.fixture
def _mock_subprocess_fail(monkeypatch):
    calls: list = []

    def fake(cmd, timeout_s):
        calls.append({"cmd": list(cmd), "timeout_s": timeout_s})
        return {"returncode": 2, "stdout_tail": "", "stderr_tail": "boom"}

    monkeypatch.setattr(mod, "_run_subprocess", fake)
    return calls


# ===========================================================================
# dispatch() pure function
# ===========================================================================


class TestDispatchSupported:
    def test_crypto_invokes_subprocess(self, _mock_subprocess_ok):
        """Stage 3f: crypto branch shells out to `sibyl train crypto
        --pretrain-only`. The crypto trainer's pretrain_only flag
        short-circuits before XGBoost/stacker/DL experts so the daily
        timer just refreshes the MAE encoder."""
        summary = mod.dispatch("crypto", window_days=30, dry_run=False)
        assert summary["domain"] == "crypto"
        assert summary["status"] == "ok"
        assert summary["stage"] == "3e"
        assert summary["returncode"] == 0
        # Subprocess was actually called once with the right shape
        assert len(_mock_subprocess_ok) == 1
        cmd = _mock_subprocess_ok[0]["cmd"]
        assert "sibyl" in cmd
        assert "train" in cmd
        assert "crypto" in cmd
        assert "--pretrain-only" in cmd
        # Output dir has the daily date stamp so successive runs
        # don't overwrite
        assert "--output" in cmd
        assert "models/pretrain_crypto_" in cmd[cmd.index("--output") + 1]

    def test_crypto_subprocess_failure_surfaced(self, _mock_subprocess_fail):
        """Non-zero exit becomes status='subprocess_failed' but
        dispatch still returns a structured dict."""
        summary = mod.dispatch("crypto", window_days=30, dry_run=False)
        assert summary["status"] == "subprocess_failed"
        assert summary["returncode"] == 2
        assert summary["stderr_tail"] == "boom"

    def test_equities_invokes_subprocess(self, _mock_subprocess_ok):
        """Stage 3g: equities branch shells out to `sibyl train equities
        --pretrain-only` which routes to the new EquityMAEPretrainer."""
        summary = mod.dispatch("equities", window_days=30, dry_run=False)
        assert summary["domain"] == "equities"
        assert summary["status"] == "ok"
        assert summary["stage"] == "3g"
        cmd = _mock_subprocess_ok[0]["cmd"]
        assert "sibyl" in cmd and "train" in cmd and "equities" in cmd
        assert "--pretrain-only" in cmd
        assert "--output" in cmd
        assert "models/pretrain_equities_" in cmd[cmd.index("--output") + 1]

    def test_equities_subprocess_failure_surfaced(self, _mock_subprocess_fail):
        summary = mod.dispatch("equities", window_days=30, dry_run=False)
        assert summary["status"] == "subprocess_failed"
        assert summary["returncode"] == 2

    @pytest.mark.parametrize("domain", _STUB_ONLY)
    def test_module_missing_status(self, domain):
        summary = mod.dispatch(domain, window_days=7, dry_run=False)
        assert summary["domain"] == domain
        assert summary["status"] == "stub_module_missing"
        # Stage 3h: each remaining stub carries a runtime-visible
        # rationale rather than a "next step" — these aren't
        # follow-ups, they're documented design choices.
        assert summary["stage"] == "3h"
        assert summary["window_days"] == 7
        assert "rationale" in summary
        assert summary["rationale"]  # non-empty


class TestDispatchUnknown:
    def test_unknown_domain_returns_unknown_status(self):
        summary = mod.dispatch("politics", window_days=7, dry_run=False)
        assert summary["status"] == "unknown_domain"
        assert summary["stage"] == "P1-3"
        assert "politics" in summary["message"]

    def test_empty_domain_unknown(self):
        summary = mod.dispatch("", window_days=7, dry_run=False)
        assert summary["status"] == "unknown_domain"


class TestDispatchDryRun:
    @pytest.mark.parametrize("domain", _HAS_PRETRAINER)
    def test_dry_run_surfaces_planned_command_with_module(self, domain):
        summary = mod.dispatch(domain, window_days=30, dry_run=True)
        assert summary["status"] == "dry_run"
        assert summary["has_pretrainer_module"] is True
        cmd = summary["planned_command"]
        assert isinstance(cmd, list)
        assert "uv" in cmd[0] or "uv" == cmd[0]
        assert "sibyl" in cmd
        assert domain in cmd
        # Stage 3f: --pretrain-only short-circuits the full retrain.
        # Equities surfaces the same future-form even though the
        # equities trainer doesn't have the flag yet (Stage 3g).
        assert "--pretrain-only" in cmd
        # 30 appears either as standalone --window-days arg (equities)
        # or embedded in the output directory name (crypto). Either is
        # fine — what matters is that the window_days param threaded
        # through to the planned command.
        assert any("30" in part for part in cmd)

    @pytest.mark.parametrize("domain", _STUB_ONLY)
    def test_dry_run_for_stub_only_domains(self, domain):
        summary = mod.dispatch(domain, window_days=7, dry_run=True)
        assert summary["status"] == "dry_run"
        assert summary["has_pretrainer_module"] is False
        cmd = summary["planned_command"]
        # Stub command echoes; content includes the domain name
        assert isinstance(cmd, list)
        assert any(domain in part for part in cmd)


# ===========================================================================
# planned_command()
# ===========================================================================


class TestPlannedCommand:
    def test_crypto_command_uses_pretrain_only_flag(self):
        """Stage 3f: crypto invokes `sibyl train crypto --pretrain-only`.
        The flag short-circuits before XGBoost so the daily encoder
        refresh is fast (vs the full DL-expert retrain --pretrain
        alone would trigger)."""
        cmd = mod.planned_command("crypto", 30)
        assert "sibyl" in cmd
        assert "train" in cmd
        assert "crypto" in cmd
        assert "--pretrain-only" in cmd
        # Output dir is dated so successive runs don't overwrite
        assert "--output" in cmd

    def test_crypto_output_dir_contains_window_days(self):
        cmd = mod.planned_command("crypto", 30)
        out_idx = cmd.index("--output")
        out_path = cmd[out_idx + 1]
        assert "30" in out_path  # window_days suffix

    def test_equities_command_uses_pretrain_only_flag(self):
        """Stage 3g: equities --pretrain-only routes to EquityMAEPretrainer
        with a dated --output dir (mirrors crypto's per-day pattern)."""
        cmd = mod.planned_command("equities", 30)
        assert "sibyl" in cmd and "train" in cmd and "equities" in cmd
        assert "--pretrain-only" in cmd
        assert "--output" in cmd
        out_idx = cmd.index("--output")
        out_path = cmd[out_idx + 1]
        assert "30" in out_path  # window_days suffix

    def test_unknown_domain_returns_no_op_echo(self):
        cmd = mod.planned_command("nfl", 7)
        # Stub domains return an echo command, not a sibyl train invocation
        assert cmd[0] == "echo"


# ===========================================================================
# main() exit codes + JSON summary line
# ===========================================================================


class TestMainExitCodes:
    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_supported_domain_exit_zero(self, domain, monkeypatch, capsys, _mock_subprocess_ok):
        """All supported domains must exit 0 so systemd timers don't
        trigger Restart= loops on intentional stubs (or real subprocess
        failures, since those still log structured output for debugging)."""
        monkeypatch.setattr(
            sys,
            "argv",
            ["pretrain_runner", "--domain", domain, "--window-days", "30"],
        )
        rc = mod.main()
        assert rc == 0

    def test_unknown_domain_exit_one(self, monkeypatch):
        monkeypatch.setattr(
            sys,
            "argv",
            ["pretrain_runner", "--domain", "politics", "--window-days", "7"],
        )
        rc = mod.main()
        assert rc == 1

    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_main_emits_parseable_json_line(self, domain, monkeypatch, capsys, _mock_subprocess_ok):
        # _mock_subprocess_ok ensures crypto's real-subprocess branch
        # doesn't try to invoke the real sibyl CLI during tests.
        monkeypatch.setattr(
            sys,
            "argv",
            ["pretrain_runner", "--domain", domain, "--window-days", "30"],
        )
        mod.main()
        out = capsys.readouterr().out.strip()
        # Last line must be parseable JSON with status + domain
        last_line = out.splitlines()[-1]
        parsed = json.loads(last_line)
        assert parsed["domain"] == domain
        assert parsed["status"] in (
            "ok",  # crypto real subprocess
            "subprocess_failed",  # crypto fail (won't hit with _ok mock)
            "stub_module_available",  # equities stub
            "stub_module_missing",  # nfl/mlb/nhl/weather/economics
            "dry_run",
        )

    def test_unknown_domain_emits_json_summary(self, monkeypatch, capsys):
        """Even on exit 1, we still emit a parseable summary line so
        operators grepping journalctl get structured output."""
        monkeypatch.setattr(
            sys,
            "argv",
            ["pretrain_runner", "--domain", "unknownx", "--window-days", "30"],
        )
        rc = mod.main()
        assert rc == 1
        out = capsys.readouterr().out.strip()
        last_line = out.splitlines()[-1]
        parsed = json.loads(last_line)
        assert parsed["status"] == "unknown_domain"

    def test_dry_run_emits_planned_command_in_summary(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys,
            "argv",
            ["pretrain_runner", "--domain", "crypto", "--window-days", "30", "--dry-run"],
        )
        rc = mod.main()
        assert rc == 0
        out = capsys.readouterr().out.strip()
        last_line = out.splitlines()[-1]
        parsed = json.loads(last_line)
        assert parsed["status"] == "dry_run"
        assert "planned_command" in parsed
