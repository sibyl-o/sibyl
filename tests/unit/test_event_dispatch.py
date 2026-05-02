"""Tests for the shared event-dispatch primitives.

These primitives back ``scripts/ci_fail_dispatch.py``,
``scripts/festina_review_dispatch.py``, and any future event-driven
dispatcher. We exercise the pure helpers (truncate, dedup, atomic
write) and the orchestration glue (dispatch_event) with stubs so we
don't actually shell out to ``claude`` or hit Telegram.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import sibyl.event_dispatch as ed
from sibyl.event_dispatch import (
    EventManifest,
    atomic_write_json,
    dedup_key_sha1,
    dispatch_event,
    manifest_path_for,
    now_iso,
    post_telegram_summary,
    run_claude_inline,
    spawn_worker_detached,
    truncate_text,
)


@dataclass
class _StubManifest(EventManifest):
    extra: str = ""

    @classmethod
    def make(cls, key: str = "k1", prompt: str = "do the thing") -> _StubManifest:
        return cls(
            schema_version=1,
            event_type="stub",
            dedup_key=key,
            triggered_at=now_iso(),
            prompt=prompt,
            review_path="data/stub/x.md",
        )


class TestTruncateText:
    def test_short_passthrough(self) -> None:
        out, total = truncate_text("hello", max_bytes=100)
        assert out == "hello"
        assert total == len(b"hello")

    def test_long_keeps_tail(self) -> None:
        text = "x" * 100_000
        out, total = truncate_text(text, max_bytes=1000)
        assert total == 100_000
        assert "[truncated" in out
        assert out.endswith("xxx")

    def test_drops_partial_first_line(self) -> None:
        text = "head ignored\n" + ("tail line\n" * 1000)
        out, _ = truncate_text(text, max_bytes=100)
        assert out.startswith("...[truncated")
        assert "tail line" in out

    def test_custom_marker(self) -> None:
        out, _ = truncate_text("x" * 500, max_bytes=100, marker="<<CUT>>")
        assert "<<CUT>>" in out


class TestDedupKey:
    def test_stable(self) -> None:
        assert dedup_key_sha1("seed") == dedup_key_sha1("seed")

    def test_different_seeds_differ(self) -> None:
        assert dedup_key_sha1("a") != dedup_key_sha1("b")

    def test_prefix(self) -> None:
        k = dedup_key_sha1("seed", prefix="ci")
        assert k.startswith("ci_")
        assert len(k) == len("ci_") + 16


class TestAtomicWrite:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "x.json"
        atomic_write_json(path, {"a": 1})
        assert json.loads(path.read_text()) == {"a": 1}

    def test_creates_parent_dir(self, tmp_path: Path) -> None:
        deep = tmp_path / "a" / "b" / "c.json"
        atomic_write_json(deep, {"ok": True})
        assert deep.is_file()

    def test_no_temp_left(self, tmp_path: Path) -> None:
        atomic_write_json(tmp_path / "x.json", {"a": 1})
        assert list(tmp_path.glob("*.tmp")) == []

    def test_handles_path_objects(self, tmp_path: Path) -> None:
        # default=str must coerce a Path inside the dict.
        atomic_write_json(tmp_path / "x.json", {"p": tmp_path / "subdir"})
        data = json.loads((tmp_path / "x.json").read_text())
        assert "subdir" in data["p"]


class TestDispatchEvent:
    def test_disabled_env_short_circuits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SIBYL_TEST_DISABLED", "1")
        result = dispatch_event(
            manifest=_StubManifest.make(),
            dispatch_dir=tmp_path,
            worker_cmd=["echo"],
            worker_log_path=tmp_path / "worker.log",
            disabled_env_var="SIBYL_TEST_DISABLED",
        )
        assert result["dispatched"] is False
        assert result["reason"] == "SIBYL_TEST_DISABLED"
        assert list(tmp_path.glob("*.json")) == []

    def test_dedup_blocks_second_dispatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_TEST_DISABLED", raising=False)
        spawned: list[Path] = []

        def _fake_spawn(*, cmd: list[str], log_path: Path, stdin_data: str | None = None) -> int:
            spawned.append(log_path)
            return 4242

        monkeypatch.setattr(ed, "spawn_worker_detached", _fake_spawn)

        manifest = _StubManifest.make(key="dedup-test")
        first = dispatch_event(
            manifest=manifest,
            dispatch_dir=tmp_path,
            worker_cmd=["echo"],
            worker_log_path=tmp_path / "worker.log",
        )
        assert first["dispatched"] is True
        assert len(spawned) == 1
        assert manifest_path_for(tmp_path, "dedup-test").is_file()

        second = dispatch_event(
            manifest=manifest,
            dispatch_dir=tmp_path,
            worker_cmd=["echo"],
            worker_log_path=tmp_path / "worker.log",
        )
        assert second["dispatched"] is False
        assert second["reason"] == "already_dispatched"
        assert len(spawned) == 1, "second dispatch must not spawn the worker"

    def test_dry_run_does_not_write_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_TEST_DISABLED", raising=False)
        result = dispatch_event(
            manifest=_StubManifest.make(key="dr"),
            dispatch_dir=tmp_path,
            worker_cmd=["echo"],
            worker_log_path=tmp_path / "worker.log",
            dry_run=True,
        )
        assert result["dispatched"] is False
        assert result["reason"] == "dry_run"
        assert list(tmp_path.glob("*.json")) == []
        assert "manifest" in result and result["manifest"]["dedup_key"] == "dr"

    def test_spawn_failure_still_returns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_TEST_DISABLED", raising=False)
        monkeypatch.setattr(
            ed,
            "spawn_worker_detached",
            lambda **_kw: None,  # spawn returned None (binary missing, etc.)
        )
        result = dispatch_event(
            manifest=_StubManifest.make(key="spawn-fail"),
            dispatch_dir=tmp_path,
            worker_cmd=["nonexistent-binary"],
            worker_log_path=tmp_path / "worker.log",
        )
        # Manifest still got written (caller can audit) but dispatched=False.
        assert result["dispatched"] is False
        assert manifest_path_for(tmp_path, "spawn-fail").is_file()


class TestSpawnWorkerDetached:
    def test_missing_binary_returns_none(self, tmp_path: Path) -> None:
        pid = spawn_worker_detached(
            cmd=["nonexistent-binary-12345"],
            log_path=tmp_path / "log",
        )
        assert pid is None

    def test_empty_cmd_returns_none(self, tmp_path: Path) -> None:
        pid = spawn_worker_detached(cmd=[], log_path=tmp_path / "log")
        assert pid is None

    def test_real_spawn_with_bash(self, tmp_path: Path) -> None:
        # /bin/true is Linux convention; macOS keeps it at /usr/bin/true.
        # shutil.which finds whichever ships on the host.
        import shutil

        true_path = shutil.which("true")
        if true_path is None:
            import pytest

            pytest.skip("/usr/bin/true not on PATH")
        pid = spawn_worker_detached(cmd=[true_path], log_path=tmp_path / "log")
        assert isinstance(pid, int) and pid > 0


class TestRunClaudeInline:
    def test_missing_fixer_returns_failure(self) -> None:
        result = run_claude_inline(prompt="x", fixer_cmd="nonexistent-fixer-12345")
        assert result["ok"] is False
        assert result["reason"] == "fixer_unavailable"

    def test_real_run_captures_stdout(self, tmp_path: Path) -> None:
        # Use /bin/cat as a stand-in: it echoes stdin to stdout, perfect
        # for exercising the input-pipe → capture path.
        out_path = tmp_path / "out.txt"
        result = run_claude_inline(
            prompt="hello world\n",
            output_path=out_path,
            fixer_cmd="/bin/cat",
        )
        assert result["ok"] is True
        assert "hello world" in result["stdout"]
        assert out_path.read_text().startswith("hello world")


class TestPostTelegramSummary:
    def test_truncates_long_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[str] = []

        def _fake_send(text: str, **_kw: Any) -> Any:
            sent.append(text)

            class _R:
                ok = True

            return _R()

        # Patch the import inside post_telegram_summary's function body.
        import sibyl.chat_ops.telegram_sender as ts

        monkeypatch.setattr(ts, "send_telegram_text", _fake_send)
        result = post_telegram_summary("x" * 10_000, max_chars=200)
        assert result is True
        # Truncation marker appends ~15 chars, which is fine — what we care
        # about is that the body was actually trimmed (not a full 10k blob).
        assert sent and len(sent[0]) <= 250
        assert "truncated" in sent[0]

    def test_send_failure_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _fake_send(text: str, **_kw: Any) -> Any:
            class _R:
                ok = False

            return _R()

        import sibyl.chat_ops.telegram_sender as ts

        monkeypatch.setattr(ts, "send_telegram_text", _fake_send)
        assert post_telegram_summary("hello") is False
