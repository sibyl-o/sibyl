"""Tests for SSL #4 — CI-fail dispatcher.

The shell-out paths (``gh run view``) are integration concerns. Here we
exercise the pure logic: log truncation, dedup keys, prompt building,
manifest persistence, dispatch dedup, and the end-to-end orchestration
with monkeypatched fetchers + spawner.
"""

from __future__ import annotations

# scripts/ isn't on the package path; pytest runs from repo root which
# adds CWD, so importing the script as a module works.
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ci_fail_dispatch",
    Path(__file__).resolve().parents[3] / "scripts" / "ci_fail_dispatch.py",
)
assert _SPEC is not None and _SPEC.loader is not None
_mod = importlib.util.module_from_spec(_SPEC)
sys.modules["ci_fail_dispatch"] = _mod
_SPEC.loader.exec_module(_mod)


class TestTruncateLog:
    def test_short_log_passes_through(self) -> None:
        excerpt, total = _mod.truncate_log("hello\nworld", max_bytes=100)
        assert excerpt == "hello\nworld"
        assert total == len(b"hello\nworld")

    def test_long_log_keeps_tail(self) -> None:
        log = "x" * 100_000
        excerpt, total = _mod.truncate_log(log, max_bytes=1000)
        assert total == 100_000
        # Truncation marker present.
        assert "[truncated" in excerpt
        # Tail of the original log is still in the excerpt.
        assert excerpt.endswith("xxx")

    def test_truncate_drops_first_partial_line(self) -> None:
        # First line in the kept window may be mid-line; the function
        # drops it after the truncation marker.
        log = "head ignored\n" + ("tail line\n" * 1000)
        excerpt, _ = _mod.truncate_log(log, max_bytes=100)
        # The truncation marker should come first.
        assert excerpt.startswith("...[truncated")
        # The full excerpt must end with one of the tail lines.
        assert "tail line" in excerpt


class TestDedupKey:
    def test_key_is_stable(self) -> None:
        k1 = _mod.dedup_key("abc123def456", 9999)
        k2 = _mod.dedup_key("abc123def456", 9999)
        assert k1 == k2

    def test_different_run_ids_differ(self) -> None:
        assert _mod.dedup_key("abc", 1) != _mod.dedup_key("abc", 2)

    def test_different_shas_differ(self) -> None:
        assert _mod.dedup_key("aaaaaaaaaaaa", 1) != _mod.dedup_key("bbbbbbbbbbbb", 1)

    def test_starts_with_short_sha(self) -> None:
        sha = "abcdef1234567890abcdef"
        key = _mod.dedup_key(sha, 7)
        assert key.startswith(sha[:12])
        assert "_7_" in key


class TestBuildPrompt:
    def test_includes_workflow_and_commit(self) -> None:
        prompt = _mod.build_prompt(
            workflow="CI",
            commit_sha="abcdef1234567890",
            head_branch="main",
            failed_jobs=["lint", "typecheck"],
            log_excerpt="ruff check failed: E501",
        )
        assert "CI" in prompt
        assert "abcdef123456" in prompt
        assert "main" in prompt
        assert "lint, typecheck" in prompt
        assert "ruff check failed: E501" in prompt
        assert "open a PR" in prompt

    def test_handles_empty_jobs(self) -> None:
        prompt = _mod.build_prompt(
            workflow="Test",
            commit_sha="x" * 40,
            head_branch="feat/x",
            failed_jobs=[],
            log_excerpt="something broke",
        )
        assert "(unknown" in prompt

    def test_does_not_suggest_amend(self) -> None:
        # Guardrail: the prompt explicitly tells the fixer not to amend.
        prompt = _mod.build_prompt(
            workflow="CI",
            commit_sha="x" * 40,
            head_branch="main",
            failed_jobs=[],
            log_excerpt="fail",
        )
        assert "amend" in prompt.lower() or "force-push" in prompt.lower()
        assert "Do not change CI config" in prompt


class TestManifestPersistence:
    def test_write_and_dedup(self, tmp_path: Path) -> None:
        manifest = _mod.build_manifest(
            run_id=42,
            workflow="CI",
            commit_sha="abc" * 14,
            head_branch="main",
            repo="me/sibyl",
            log_text="ruff failed",
            failed_jobs=["lint"],
        )
        assert _mod.already_dispatched(tmp_path, manifest.dedup_key) is False
        _mod.write_manifest(tmp_path, manifest)
        assert _mod.already_dispatched(tmp_path, manifest.dedup_key) is True
        # File parses back to the same payload.
        data = json.loads((tmp_path / f"{manifest.dedup_key}.json").read_text())
        assert data["run_id"] == 42
        assert data["workflow"] == "CI"
        assert data["dedup_key"] == manifest.dedup_key

    def test_write_atomic_no_temp_left(self, tmp_path: Path) -> None:
        manifest = _mod.build_manifest(
            run_id=1,
            workflow="CI",
            commit_sha="abc",
            head_branch="x",
            repo="me/sibyl",
            log_text="",
            failed_jobs=[],
        )
        _mod.write_manifest(tmp_path, manifest)
        leftovers = list(tmp_path.glob("*.tmp"))
        assert leftovers == []


class TestBuildManifest:
    def test_attaches_log_size_metadata(self) -> None:
        log = "x" * 10_000
        manifest = _mod.build_manifest(
            run_id=99,
            workflow="CI",
            commit_sha="d" * 40,
            head_branch="main",
            repo="me/sibyl",
            log_text=log,
            failed_jobs=["test"],
        )
        assert manifest.log_bytes_total == 10_000
        assert manifest.log_bytes_attached <= 10_000
        # Schema version is pinned so consumers can branch on it.
        assert manifest.schema_version == 1


class TestDispatch:
    def test_disabled_env_short_circuits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SIBYL_CI_DISPATCH_DISABLED", "1")
        result = _mod.dispatch(
            run_id=1,
            workflow="CI",
            commit_sha="x" * 40,
            head_branch="main",
            repo="me/sibyl",
            dispatch_dir=tmp_path,
        )
        assert result["dispatched"] is False
        assert result["reason"] == "SIBYL_CI_DISPATCH_DISABLED"
        # No manifest written.
        assert list(tmp_path.glob("*.json")) == []

    def test_dedup_skips_second_dispatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_CI_DISPATCH_DISABLED", raising=False)
        # Pretend gh fetched logs.
        monkeypatch.setattr(_mod, "fetch_failing_log", lambda *a, **kw: "log!")
        monkeypatch.setattr(_mod, "fetch_failed_jobs", lambda *a, **kw: ["lint"])
        # Stub the spawner so we don't touch the real fixer binary.
        spawned: list[object] = []

        class _FakeProc:
            pid = 12345

        def _fake_spawn(*_a: object, **_kw: object) -> _FakeProc:
            spawned.append(object())
            return _FakeProc()

        monkeypatch.setattr(_mod, "spawn_fixer", _fake_spawn)

        first = _mod.dispatch(
            run_id=7,
            workflow="CI",
            commit_sha="a" * 40,
            head_branch="main",
            repo="me/sibyl",
            dispatch_dir=tmp_path,
        )
        assert first["dispatched"] is True
        assert len(spawned) == 1

        # Second call → blocked by dedup, no spawn.
        second = _mod.dispatch(
            run_id=7,
            workflow="CI",
            commit_sha="a" * 40,
            head_branch="main",
            repo="me/sibyl",
            dispatch_dir=tmp_path,
        )
        assert second["dispatched"] is False
        assert second["reason"] == "already_dispatched"
        assert len(spawned) == 1, "second dispatch must not spawn the fixer"

        # COR-6: a DIFFERENT run_id (the other gating workflow, CI vs Test) on
        # the SAME commit must also be deduped — only one fixer per commit.
        third = _mod.dispatch(
            run_id=99,  # different run_id (e.g. the Test workflow's run)
            workflow="Test",
            commit_sha="a" * 40,  # same commit
            head_branch="main",
            repo="me/sibyl",
            dispatch_dir=tmp_path,
        )
        assert third["dispatched"] is False
        assert third["reason"] == "already_dispatched_for_sha"
        assert len(spawned) == 1, "cross-workflow re-dispatch must not spawn a 2nd fixer"

    def test_dry_run_does_not_write_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_CI_DISPATCH_DISABLED", raising=False)
        monkeypatch.setattr(_mod, "fetch_failing_log", lambda *a, **kw: "log")
        monkeypatch.setattr(_mod, "fetch_failed_jobs", lambda *a, **kw: [])
        result = _mod.dispatch(
            run_id=3,
            workflow="CI",
            commit_sha="b" * 40,
            head_branch="main",
            repo="me/sibyl",
            dispatch_dir=tmp_path,
            dry_run=True,
        )
        assert result["dispatched"] is False
        assert result["reason"] == "dry_run"
        assert list(tmp_path.glob("*.json")) == []
        # Manifest still computed so caller can inspect it.
        assert "manifest" in result
        assert result["manifest"]["run_id"] == 3
