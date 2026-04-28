"""Tests for the kill-switch event dispatcher.

Pure-logic tests against the active-halt enumeration, prompt building,
manifest dedup, and the orchestrator that walks active halts. The
spawn path is stubbed via the shared event_dispatch helper module —
which has its own unit tests (see test_event_dispatch.py).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "killswitch_event_dispatch",
    Path(__file__).resolve().parents[3] / "scripts" / "killswitch_event_dispatch.py",
)
assert _SPEC is not None and _SPEC.loader is not None
_mod = importlib.util.module_from_spec(_SPEC)
sys.modules["killswitch_event_dispatch"] = _mod
_SPEC.loader.exec_module(_mod)


class TestListActiveHalts:
    def test_empty_dir_returns_empty(self, tmp_path: Path) -> None:
        ks_dir = tmp_path / "kill_switches"
        ks_dir.mkdir()
        assert _mod.list_active_halts(ks_dir) == []

    def test_missing_dir_returns_empty(self, tmp_path: Path) -> None:
        # Dir doesn't exist — must NOT raise.
        assert _mod.list_active_halts(tmp_path / "no-such-dir") == []

    def test_picks_up_files(self, tmp_path: Path) -> None:
        ks_dir = tmp_path / "kill_switches"
        ks_dir.mkdir()
        (ks_dir / "crypto").write_text("dd_breach: 15.84% > 15.0%\nstack: ...\n")
        (ks_dir / "nhl").write_text("dd_breach: 24.4%\n")
        rows = _mod.list_active_halts(ks_dir)
        assert {r["strategy"] for r in rows} == {"crypto", "nhl"}
        # First-line of file becomes reason.
        crypto = next(r for r in rows if r["strategy"] == "crypto")
        assert "dd_breach" in crypto["reason"]
        # halted_at is ISO 8601 UTC.
        assert crypto["halted_at"].endswith("+00:00")

    def test_skips_dotfiles(self, tmp_path: Path) -> None:
        ks_dir = tmp_path / "kill_switches"
        ks_dir.mkdir()
        (ks_dir / ".gitkeep").write_text("")
        (ks_dir / "crypto").write_text("real")
        rows = _mod.list_active_halts(ks_dir)
        assert {r["strategy"] for r in rows} == {"crypto"}


class TestFetchRecentTrades:
    def test_no_log_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert _mod.fetch_recent_trades("crypto") == ""

    def test_filters_by_strategy(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        log = tmp_path / "data" / "trades.jsonl"
        log.write_text(
            "\n".join(
                [
                    '{"strategy":"crypto","contract":"BTC-USDT","fill":-50}',
                    '{"strategy":"equities","contract":"AAPL","fill":+100}',
                    '{"strategy":"crypto","contract":"ETH-USDT","fill":-20}',
                    "",
                ]
            )
        )
        out = _mod.fetch_recent_trades("crypto")
        assert "BTC-USDT" in out
        assert "ETH-USDT" in out
        assert "AAPL" not in out

    def test_byte_capped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        # 50k chars of crypto rows — should be truncated to ~MAX_TRADE_TAIL_BYTES.
        line = '{"strategy":"crypto","contract":"X","fill":1}'
        log = tmp_path / "data" / "trades.jsonl"
        log.write_text("\n".join([line] * 1500))
        out = _mod.fetch_recent_trades("crypto", limit=10000)
        # Truncation happens at MAX_TRADE_TAIL_BYTES = 8000 — generous slack.
        assert len(out) <= 9000


class TestBuildPrompt:
    def test_includes_metadata_and_excerpt(self) -> None:
        p = _mod.build_prompt(
            strategy="crypto",
            halted_at="2026-04-28T12:00:00+00:00",
            reason="dd_breach: 15.84% > 15.0%",
            recent_trades_excerpt='{"contract":"BTC-USDT","fill":-50}',
            review_path_str="data/killswitch/diagnosis_crypto.md",
        )
        assert "crypto" in p
        assert "2026-04-28T12:00:00+00:00" in p
        assert "dd_breach: 15.84%" in p
        assert "BTC-USDT" in p
        assert "diagnosis_crypto.md" in p
        # Must have the conservative-default guardrail.
        assert "Default to 'leave halted'" in p

    def test_handles_empty_excerpt(self) -> None:
        p = _mod.build_prompt(
            strategy="x",
            halted_at="t",
            reason="r",
            recent_trades_excerpt="",
            review_path_str="rp",
        )
        assert "(no recent trades found" in p


class TestManifestFor:
    def test_dedup_key_stable_per_halt(self, tmp_path: Path) -> None:
        active = {
            "strategy": "crypto",
            "halted_at": "2026-04-28T12:00:00+00:00",
            "reason": "dd_breach",
        }
        m1 = _mod.manifest_for(active, review_dir=tmp_path)
        m2 = _mod.manifest_for(active, review_dir=tmp_path)
        assert m1.dedup_key == m2.dedup_key
        # Key encodes both strategy + truncated timestamp so a re-trip
        # (different halted_at) gets its own dispatch.
        assert "crypto" in m1.dedup_key
        assert "20260428" in m1.dedup_key.replace("-", "").replace("T", "")

    def test_payload_carries_strategy_metadata(self, tmp_path: Path) -> None:
        active = {
            "strategy": "nhl",
            "halted_at": "2026-04-28T12:00:00+00:00",
            "reason": "calibration_drift",
        }
        m = _mod.manifest_for(active, review_dir=tmp_path)
        d = m.to_dict()
        assert d["strategy"] == "nhl"
        assert d["halted_at"] == "2026-04-28T12:00:00+00:00"
        assert d["reason"] == "calibration_drift"
        assert d["event_type"] == "killswitch_tripped"


class TestDispatchAll:
    def test_no_active_halts(self, tmp_path: Path) -> None:
        ks_dir = tmp_path / "kill_switches"
        ks_dir.mkdir()
        summary = _mod.dispatch_all(
            kill_switch_dir=ks_dir,
            dispatch_dir=tmp_path / "dispatch",
            review_dir=tmp_path / "reviews",
            dry_run=True,
        )
        assert summary["active_halts"] == 0
        assert summary["dispatched"] == 0

    def test_dry_run_for_each_active_halt(self, tmp_path: Path) -> None:
        ks_dir = tmp_path / "kill_switches"
        ks_dir.mkdir()
        (ks_dir / "crypto").write_text("dd_breach")
        (ks_dir / "nhl").write_text("calibration_drift")
        summary = _mod.dispatch_all(
            kill_switch_dir=ks_dir,
            dispatch_dir=tmp_path / "dispatch",
            review_dir=tmp_path / "reviews",
            dry_run=True,
        )
        assert summary["active_halts"] == 2
        # Dry-run never spawns; "dispatched" is 0.
        assert summary["dispatched"] == 0
        assert summary["skipped"] == 2
        # Each result carries a manifest preview.
        for r in summary["results"]:
            assert r["reason"] == "dry_run"
            assert "manifest" in r
