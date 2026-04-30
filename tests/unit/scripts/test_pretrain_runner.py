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


# ===========================================================================
# dispatch() pure function
# ===========================================================================


class TestDispatchSupported:
    @pytest.mark.parametrize("domain", _HAS_PRETRAINER)
    def test_module_available_status(self, domain):
        summary = mod.dispatch(domain, window_days=30, dry_run=False)
        assert summary["domain"] == domain
        assert summary["status"] == "stub_module_available"
        assert summary["stage"] == "P1-3"
        assert summary["window_days"] == 30
        assert "next_step" in summary

    @pytest.mark.parametrize("domain", _STUB_ONLY)
    def test_module_missing_status(self, domain):
        summary = mod.dispatch(domain, window_days=7, dry_run=False)
        assert summary["domain"] == domain
        assert summary["status"] == "stub_module_missing"
        assert summary["stage"] == "P1-3"
        assert summary["window_days"] == 7
        assert domain in summary["next_step"]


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
        assert "--use-pretrain" in cmd
        assert "30" in cmd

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
    def test_crypto_command_includes_pretrain_only_flag(self):
        cmd = mod.planned_command("crypto", 30)
        assert "--pretrain-only" in cmd
        assert "--use-pretrain" in cmd
        assert "30" in cmd

    def test_equities_command_includes_pretrain_flags(self):
        cmd = mod.planned_command("equities", 30)
        assert "--pretrain-only" in cmd
        assert "--use-pretrain" in cmd

    def test_unknown_domain_returns_no_op_echo(self):
        cmd = mod.planned_command("nfl", 7)
        # Stub domains return an echo command, not a sibyl train invocation
        assert cmd[0] == "echo"


# ===========================================================================
# main() exit codes + JSON summary line
# ===========================================================================


class TestMainExitCodes:
    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_supported_domain_exit_zero(self, domain, monkeypatch, capsys):
        """All supported domains must exit 0 so systemd timers don't
        trigger Restart= loops on intentional stubs."""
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
    def test_main_emits_parseable_json_line(self, domain, monkeypatch, capsys):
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
        assert parsed["status"].startswith("stub_") or parsed["status"] == "dry_run"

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
