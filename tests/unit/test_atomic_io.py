"""Tests for atomic tmp-file-then-rename checkpoint I/O primitives."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from sibyl.atomic_io import atomic_torch_save, atomic_write_bytes, atomic_write_text


class TestAtomicWriteBytes:
    def test_roundtrip(self, tmp_path: Path) -> None:
        target = tmp_path / "data.bin"
        atomic_write_bytes(target, b"\x00\x01hello\xff")
        assert target.read_bytes() == b"\x00\x01hello\xff"

    def test_no_stray_tmp_file_after_success(self, tmp_path: Path) -> None:
        target = tmp_path / "data.bin"
        atomic_write_bytes(target, b"payload")
        leftovers = [p for p in tmp_path.iterdir() if p != target]
        assert leftovers == []

    def test_overwrite_existing_file(self, tmp_path: Path) -> None:
        target = tmp_path / "data.bin"
        atomic_write_bytes(target, b"first")
        atomic_write_bytes(target, b"second")
        assert target.read_bytes() == b"second"

    def test_failed_replace_leaves_original_intact_and_no_stray_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "data.bin"
        atomic_write_bytes(target, b"original")

        def _raise_replace(_src: str, _dst: str) -> None:
            raise OSError("simulated crash mid-replace")

        monkeypatch.setattr(os, "replace", _raise_replace)

        with pytest.raises(OSError, match="simulated crash mid-replace"):
            atomic_write_bytes(target, b"new-bytes-that-should-never-land")

        # Original file untouched.
        assert target.read_bytes() == b"original"
        # No tmp file left behind in the directory.
        leftovers = [p for p in tmp_path.iterdir() if p != target]
        assert leftovers == []

    def test_creates_parent_relative_tmp_same_filesystem(self, tmp_path: Path) -> None:
        """Regression guard: the tmp file must live in path.parent, not /tmp."""
        nested = tmp_path / "nested_dir"
        nested.mkdir()
        target = nested / "data.bin"
        atomic_write_bytes(target, b"x")
        # Only the final file should remain in the nested dir.
        assert list(nested.iterdir()) == [target]


class TestAtomicWriteText:
    def test_roundtrip(self, tmp_path: Path) -> None:
        target = tmp_path / "data.json"
        atomic_write_text(target, '{"a": 1}')
        assert target.read_text() == '{"a": 1}'

    def test_no_stray_tmp_file_after_success(self, tmp_path: Path) -> None:
        target = tmp_path / "data.json"
        atomic_write_text(target, "hello")
        leftovers = [p for p in tmp_path.iterdir() if p != target]
        assert leftovers == []

    def test_failed_replace_leaves_original_intact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "data.json"
        atomic_write_text(target, "original-text")

        def _raise_replace(_src: str, _dst: str) -> None:
            raise OSError("simulated crash mid-replace")

        monkeypatch.setattr(os, "replace", _raise_replace)

        with pytest.raises(OSError):
            atomic_write_text(target, "new-text")

        assert target.read_text() == "original-text"
        leftovers = [p for p in tmp_path.iterdir() if p != target]
        assert leftovers == []


class TestAtomicTorchSave:
    def test_returns_sha256_of_final_file(self, tmp_path: Path) -> None:
        torch = pytest.importorskip("torch")

        target = tmp_path / "weights.pt"
        obj = {"w": torch.tensor([1.0, 2.0, 3.0])}
        digest = atomic_torch_save(obj, target)

        assert target.exists()
        expected = hashlib.sha256(target.read_bytes()).hexdigest()
        assert digest == expected

    def test_no_stray_tmp_file_after_success(self, tmp_path: Path) -> None:
        torch = pytest.importorskip("torch")

        target = tmp_path / "weights.pt"
        atomic_torch_save({"w": torch.tensor([1.0])}, target)
        leftovers = [p for p in tmp_path.iterdir() if p != target]
        assert leftovers == []

    def test_failed_replace_leaves_original_intact_and_no_stray_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        torch = pytest.importorskip("torch")

        target = tmp_path / "weights.pt"
        atomic_torch_save({"w": torch.tensor([1.0])}, target)
        original_bytes = target.read_bytes()

        def _raise_replace(_src: str, _dst: str) -> None:
            raise OSError("simulated crash mid-replace")

        monkeypatch.setattr(os, "replace", _raise_replace)

        with pytest.raises(OSError):
            atomic_torch_save({"w": torch.tensor([2.0, 2.0])}, target)

        assert target.read_bytes() == original_bytes
        leftovers = [p for p in tmp_path.iterdir() if p != target]
        assert leftovers == []

    def test_torch_save_failure_cleans_up_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        torch = pytest.importorskip("torch")

        target = tmp_path / "weights.pt"

        def _raise_save(_obj: object, _f: object, *_a: object, **_kw: object) -> None:
            raise RuntimeError("simulated OOM-kill mid torch.save")

        monkeypatch.setattr(torch, "save", _raise_save)

        with pytest.raises(RuntimeError, match="simulated OOM-kill"):
            atomic_torch_save({"w": 1}, target)

        assert not target.exists()
        assert list(tmp_path.iterdir()) == []


class TestModeCarry:
    def test_fresh_file_is_world_readable_not_0600(self, tmp_path):
        # mkstemp mints 0600; a fresh artifact must land 0644 or the
        # root-run retrain writes files the sibyl-user daemons cannot read.
        from sibyl.atomic_io import atomic_write_bytes

        p = tmp_path / "fresh.json"
        atomic_write_bytes(p, b"{}")
        assert p.stat().st_mode & 0o7777 == 0o644

    def test_existing_mode_is_preserved(self, tmp_path):
        from sibyl.atomic_io import atomic_write_bytes

        p = tmp_path / "artifact.json"
        p.write_bytes(b"old")
        p.chmod(0o664)
        atomic_write_bytes(p, b"new")
        assert p.read_bytes() == b"new"
        assert p.stat().st_mode & 0o7777 == 0o664
