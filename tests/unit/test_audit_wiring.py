"""Tests for the wiring-gap auditor (scripts/audit_wiring.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import audit_wiring as A  # noqa: E402


def test_public_symbols_excludes_private(tmp_path: Path) -> None:
    f = tmp_path / "m.py"
    f.write_text("class Foo:\n    pass\n\ndef bar():\n    pass\n\ndef _hidden():\n    pass\n")
    syms = A._public_symbols(f)
    assert {"Foo", "bar", "m"} <= syms
    assert "_hidden" not in syms


def test_import_ids_captures_module_and_names(tmp_path: Path) -> None:
    f = tmp_path / "m.py"
    f.write_text("from sibyl.x.y import Z\nimport os\nimport numpy as np\n")
    ids = A._import_ids(f)
    assert {"sibyl", "x", "y", "Z", "os", "numpy", "np"} <= ids


def test_has_main(tmp_path: Path) -> None:
    f = tmp_path / "m.py"
    f.write_text('def main():\n    pass\n\n\nif __name__ == "__main__":\n    main()\n')
    assert A._has_main(f) is True
    f.write_text("def main():\n    pass\n")
    assert A._has_main(f) is False


def test_baseline_is_in_sync_so_check_passes() -> None:
    """The committed baseline must acknowledge every current dark module —
    otherwise the ratchet is stale. This is the same invariant `--check` enforces."""
    assert A.main(["--check"]) == 0


def test_check_fires_when_nothing_acknowledged(monkeypatch: pytest.MonkeyPatch) -> None:
    """With an empty baseline, every dark module is 'new' → the gate must fail."""
    monkeypatch.setattr(A, "load_baseline", lambda: {})
    assert A.cmd_check() == 1


def test_detect_returns_known_dark_set() -> None:
    current = A.detect()
    assert isinstance(current, list) and len(current) > 0
    # the module we deliberately left dark today (the strategy, not the snapshot)
    # OR any other — assert the set is non-trivial and paths are repo-relative
    assert all(m.startswith("src/sibyl/") and m.endswith(".py") for m in current)
