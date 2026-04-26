"""Tests for scripts/mac_session_debrief.py — the Mac-side Stop hook.

The script is meant to run in <1s and never raise to the Claude-Code UI.
We test the pure helpers (build_debrief, _resolve_token) and the
fallback path; the portal post is exercised via mock since the script
uses urllib (no httpx dep) for fast import.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Load the script as a module so we can call its helpers directly.
_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "mac_session_debrief.py"


@pytest.fixture(scope="module")
def debrief_module():
    spec = importlib.util.spec_from_file_location("mac_session_debrief", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mac_session_debrief"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── _resolve_token ────────────────────────────────────────────────


class TestResolveToken:
    def test_env_takes_precedence(self, debrief_module, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "envtoken")
        monkeypatch.setenv("SIBYL_DASHBOARD_OPENCLAW_KEY", "envkey")
        bearer, api_key = debrief_module._resolve_token()
        assert bearer == "envtoken"
        assert api_key == "envkey"

    def test_token_file_fallback(self, debrief_module, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("SIBYL_DASHBOARD_TOKEN", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_OPENCLAW_KEY", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_ADMIN_KEY", raising=False)
        token_file = tmp_path / "dashboard_token"
        token_file.write_text("SIBYL_DASHBOARD_TOKEN=fileT\nSIBYL_DASHBOARD_OPENCLAW_KEY=fileK\n")
        monkeypatch.setattr(debrief_module, "TOKEN_FILE", token_file)
        bearer, api_key = debrief_module._resolve_token()
        assert bearer == "fileT"
        assert api_key == "fileK"

    def test_admin_key_fallback(self, debrief_module, monkeypatch) -> None:
        # OPENCLAW_KEY missing → ADMIN_KEY fills the api_key slot
        monkeypatch.delenv("SIBYL_DASHBOARD_OPENCLAW_KEY", raising=False)
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "admin-key")
        bearer, api_key = debrief_module._resolve_token()
        assert bearer == "t"
        assert api_key == "admin-key"

    def test_both_missing(self, debrief_module, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_DASHBOARD_TOKEN", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_OPENCLAW_KEY", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_ADMIN_KEY", raising=False)
        # Token file points at a non-existent path
        monkeypatch.setattr(debrief_module, "TOKEN_FILE", Path("/no/such/file"))
        bearer, api_key = debrief_module._resolve_token()
        assert bearer is None
        assert api_key is None


# ── build_debrief ─────────────────────────────────────────────────


class TestBuildDebrief:
    def test_shape_with_commits(self, debrief_module, monkeypatch) -> None:
        monkeypatch.setattr(
            debrief_module,
            "_recent_commits",
            lambda hours=6: [
                {"sha": "abc1234", "subject": "fix: thing"},
                {"sha": "def5678", "subject": "feat: other"},
            ],
        )
        monkeypatch.setattr(
            debrief_module, "_files_touched", lambda hours=6: ["src/x.py", "tests/y.py"]
        )
        monkeypatch.setattr(debrief_module, "_branch", lambda: "main")
        monkeypatch.setattr(
            debrief_module,
            "_git_status_summary",
            lambda: {"modified": 2, "added": 1, "untracked": 0},
        )
        monkeypatch.setattr(debrief_module, "_latest_session_id", lambda: "s-001")

        d = debrief_module.build_debrief()
        assert d["source"] == "mac:claude-code"
        assert d["kind"] == "session_debrief"
        assert d["summary"] == "fix: thing"
        assert d["detail"]["branch"] == "main"
        assert d["detail"]["commit_count"] == 2
        assert d["detail"]["files_touched_count"] == 2
        assert d["detail"]["git_status"]["modified"] == 2
        assert d["links"]["session_id"] == "s-001"

    def test_long_subject_truncated_in_summary(self, debrief_module, monkeypatch) -> None:
        long = "x" * 200
        monkeypatch.setattr(
            debrief_module,
            "_recent_commits",
            lambda hours=6: [{"sha": "abc", "subject": long}],
        )
        monkeypatch.setattr(debrief_module, "_files_touched", lambda hours=6: [])
        monkeypatch.setattr(debrief_module, "_branch", lambda: "main")
        monkeypatch.setattr(
            debrief_module,
            "_git_status_summary",
            lambda: {"modified": 0, "added": 0, "untracked": 0},
        )
        monkeypatch.setattr(debrief_module, "_latest_session_id", lambda: None)
        d = debrief_module.build_debrief()
        assert len(d["summary"]) <= 121  # 120 + ellipsis
        assert d["summary"].endswith("…")

    def test_no_commits_no_files(self, debrief_module, monkeypatch) -> None:
        monkeypatch.setattr(debrief_module, "_recent_commits", lambda hours=6: [])
        monkeypatch.setattr(debrief_module, "_files_touched", lambda hours=6: [])
        monkeypatch.setattr(debrief_module, "_branch", lambda: "main")
        monkeypatch.setattr(
            debrief_module,
            "_git_status_summary",
            lambda: {"modified": 0, "added": 0, "untracked": 0},
        )
        monkeypatch.setattr(debrief_module, "_latest_session_id", lambda: None)
        d = debrief_module.build_debrief()
        assert "no commits" in d["summary"].lower()


# ── post_to_portal (urllib mocked) ───────────────────────────────


class TestPostToPortal:
    def test_returns_lesson_id_on_success(self, debrief_module, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_OPENCLAW_KEY", "k")
        fake_resp = MagicMock()
        fake_resp.read.return_value = json.dumps({"ok": True, "lesson_id": 42}).encode()
        fake_resp.__enter__ = MagicMock(return_value=fake_resp)
        fake_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=fake_resp):
            lid = debrief_module.post_to_portal({"source": "x", "kind": "y"})
        assert lid == 42

    def test_returns_none_when_token_missing(self, debrief_module, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_DASHBOARD_TOKEN", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_OPENCLAW_KEY", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_ADMIN_KEY", raising=False)
        monkeypatch.setattr(debrief_module, "TOKEN_FILE", Path("/no/such/file"))
        lid = debrief_module.post_to_portal({"source": "x", "kind": "y"})
        assert lid is None

    def test_returns_none_on_http_failure(self, debrief_module, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_OPENCLAW_KEY", "k")
        with patch("urllib.request.urlopen", side_effect=OSError("ECONNREFUSED")):
            lid = debrief_module.post_to_portal({"source": "x", "kind": "y"})
        assert lid is None

    def test_returns_none_when_response_not_ok(self, debrief_module, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_OPENCLAW_KEY", "k")
        fake_resp = MagicMock()
        fake_resp.read.return_value = json.dumps({"ok": False, "error": "bad"}).encode()
        fake_resp.__enter__ = MagicMock(return_value=fake_resp)
        fake_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=fake_resp):
            lid = debrief_module.post_to_portal({"source": "x", "kind": "y"})
        assert lid is None


# ── write_local_fallback ──────────────────────────────────────────


class TestFallback:
    def test_writes_jsonl_under_session_dir(self, debrief_module, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(debrief_module, "SESSIONS_ROOT", tmp_path)
        payload = {"source": "x", "kind": "session_debrief", "summary": "y"}
        out_path = debrief_module.write_local_fallback(payload, "s-007")
        assert out_path.exists()
        line = out_path.read_text().strip()
        loaded = json.loads(line)
        assert loaded["source"] == "x"
        assert out_path.parent.name == "s-007"

    def test_appends_on_repeat_invocation(self, debrief_module, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(debrief_module, "SESSIONS_ROOT", tmp_path)
        debrief_module.write_local_fallback({"summary": "first"}, "s-1")
        out_path = debrief_module.write_local_fallback({"summary": "second"}, "s-1")
        lines = out_path.read_text().strip().splitlines()
        assert len(lines) == 2

    def test_no_session_id_uses_unknown(self, debrief_module, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(debrief_module, "SESSIONS_ROOT", tmp_path)
        out_path = debrief_module.write_local_fallback({"summary": "x"}, None)
        assert out_path.parent.name == "unknown"


# ── main() integration ────────────────────────────────────────────


class TestMain:
    def test_portal_success_returns_zero(self, debrief_module, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(debrief_module, "SESSIONS_ROOT", tmp_path)
        monkeypatch.setattr(debrief_module, "post_to_portal", lambda payload: 99)
        monkeypatch.setattr(debrief_module, "build_debrief", lambda: {"links": {"session_id": "s"}})
        assert debrief_module.main() == 0
        # No fallback file should have been written
        assert not list(tmp_path.glob("**/debrief.jsonl"))

    def test_portal_failure_writes_fallback(
        self, debrief_module, monkeypatch, tmp_path, capsys
    ) -> None:
        monkeypatch.setattr(debrief_module, "SESSIONS_ROOT", tmp_path)
        monkeypatch.setattr(debrief_module, "post_to_portal", lambda payload: None)
        monkeypatch.setattr(
            debrief_module,
            "build_debrief",
            lambda: {"links": {"session_id": "fb-001"}, "summary": "x"},
        )
        rc = debrief_module.main()
        assert rc == 0
        assert (tmp_path / "fb-001" / "debrief.jsonl").exists()
        # stderr should mention the fallback path
        captured = capsys.readouterr()
        assert "portal unreachable" in captured.err
