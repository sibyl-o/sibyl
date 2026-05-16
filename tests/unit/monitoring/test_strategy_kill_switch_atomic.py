"""Regression test for atomic halt-file writes (audit C4 / Phase B #17).

The 2026-05-15 pipeline audit's #17 follow-up asked for atomic write of
``halt_file()`` to mirror ``clear_halt``'s archive-rename pattern.
That work is **already shipped** at ``monitoring/strategy_kill_switch.py:152-155``
(the comment block there cites audit 2026-05-02 W2/W3/W4 §3.2 directly).

This test locks the contract in regression form: a write produces the
target file via ``.tmp`` → ``rename``, never via direct ``write_text``.
If a future refactor reverts to the bare write, this test fails fast.

The torn-state risk is real: a partial JSON file would parse as
``{"halted_at": ...`` truncated mid-read, and ``is_halted()`` returns
True only on file-existence — meaning a torn file would make readers
believe halt is active but the JSON parse would crash any downstream
that tries to read the reason. Atomic rename guarantees the reader sees
either the old file in full or the new file in full.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from sibyl.monitoring.strategy_kill_switch import halt_file, is_halted


def test_halt_file_writes_via_tmp_rename(tmp_path: Path, monkeypatch) -> None:
    """halt_file must use a .tmp + rename, not a direct write_text."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

    captured_calls: list[str] = []

    real_write_text = Path.write_text
    real_replace = Path.replace

    def tracking_write_text(self: Path, *args, **kwargs):
        captured_calls.append(f"write_text:{self.name}")
        return real_write_text(self, *args, **kwargs)

    def tracking_replace(self: Path, target):
        captured_calls.append(f"replace:{self.name}->{Path(target).name}")
        return real_replace(self, target)

    with patch.object(Path, "write_text", tracking_write_text):
        with patch.object(Path, "replace", tracking_replace):
            halt_file("test_strategy", "dd_exceeded=20.0%")

    # The atomic-write contract: write_text targets a .tmp file, then
    # replace renames the .tmp onto the final .halted file.
    write_calls = [c for c in captured_calls if c.startswith("write_text:")]
    replace_calls = [c for c in captured_calls if c.startswith("replace:")]

    assert len(write_calls) == 1, (
        f"expected exactly one write_text in halt_file path, got: {captured_calls}"
    )
    assert ".tmp" in write_calls[0], (
        f"halt_file must write to a .tmp file first, got: {write_calls[0]}"
    )
    assert len(replace_calls) == 1, (
        f"expected exactly one Path.replace (atomic rename), got: {captured_calls}"
    )
    assert ".tmp->" in replace_calls[0] and ".halted" in replace_calls[0], (
        f"replace must rename .tmp onto .halted, got: {replace_calls[0]}"
    )


def test_halt_file_resulting_state_is_readable(tmp_path: Path, monkeypatch) -> None:
    """End-to-end: after halt_file() the strategy is halted and the JSON parses."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

    halt_file("crypto", "dd_exceeded=15.0%")

    assert is_halted("crypto")
    halt_path = tmp_path / "kill_switches" / "crypto.halted"
    assert halt_path.is_file()
    payload = json.loads(halt_path.read_text())
    assert payload["strategy"] == "crypto"
    assert payload["reason"] == "dd_exceeded=15.0%"
    assert payload["cleared_at"] is None
    assert payload["halted_at"]  # ISO timestamp populated


def test_no_torn_tmp_file_after_successful_write(tmp_path: Path, monkeypatch) -> None:
    """The .tmp file must NOT linger after a successful rename."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))

    halt_file("nfl", "operator_test")

    halt_dir = tmp_path / "kill_switches"
    tmp_files = list(halt_dir.glob("*.tmp"))
    assert tmp_files == [], f"unexpected .tmp leftover after halt_file: {tmp_files}"
