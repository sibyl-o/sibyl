"""Tests for the wiring-gap auditor (scripts/audit_wiring.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import audit_wiring as A  # noqa: E402

# The baseline-sync tests walk the entire repo; on a contended runner that
# blows the global 60s cap (fired 2026-08-10). Same per-module override
# convention as the R-worker/DL modules (pyproject addopts note).
pytestmark = pytest.mark.timeout(120)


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


def test_untracked_files_are_invisible_to_the_audit() -> None:
    """The audit must measure the repository, not the checkout.

    Self-hosted runners reuse their working directories, so untracked leftovers
    from earlier jobs pile up. When the scan was ``rglob``-based, one of those
    could change — or crash — the result, and the failure landed on whichever PR
    ran next: a five-file markdown-only redaction (#1570) was redded by a decode
    error raised while parsing somebody else's leftover.
    """
    tracked = A._tracked_files(A.SRC)

    # POSITIVE assertions FIRST, and they are the load-bearing ones. Without
    # them this test passes trivially whenever _tracked_files returns [] — which
    # it did, for real: an absolute path was compared against a repo-relative
    # prefix, so nothing ever matched, the audit reported ZERO dark modules, and
    # `--check` passed vacuously because zero detected means zero NEW.
    assert len(tracked) > 100, f"expected the real src tree, got {len(tracked)} file(s)"
    assert A.SRC / "db.py" in tracked, "a known tracked module must be present"

    intruder = A.SRC / "zz_untracked_probe_do_not_commit.py"
    assert not intruder.exists(), "stale probe from an earlier run — remove it"
    intruder.write_text("def leftover():\n    pass\n")
    try:
        # Bust the cache. Without this the second call returns the snapshot taken
        # BEFORE the intruder existed, so the assertion passes no matter what the
        # implementation does — it would still pass with the untracked-inclusive
        # rglob fallback. That made this the third consecutive version of this
        # test to be incapable of failing the property in its own name.
        A._TRACKED_CACHE = None
        assert intruder not in A._tracked_files(A.SRC)
    finally:
        intruder.unlink()
        A._TRACKED_CACHE = None  # do not leak a stale snapshot into later tests


def test_undecodable_file_does_not_kill_the_scan(tmp_path: Path) -> None:
    """One unreadable byte must not take the whole audit down."""
    bad = tmp_path / "binary.py"
    bad.write_bytes(b"\xff\xfe\x00\x01 not utf-8 \xc3\x28")
    assert A._public_symbols(bad) == {"binary"}
    assert A._import_ids(bad) == set()
    assert A._has_main(bad) is False


def _tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    """A fake repo for ``detect()``: every file written is tracked."""
    for rel, text in files.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    monkeypatch.setattr(A, "ROOT", tmp_path)
    monkeypatch.setattr(A, "SRC", tmp_path / "src" / "sibyl")
    monkeypatch.setattr(A, "TESTS", tmp_path / "tests")
    monkeypatch.setattr(A, "SCRIPTS", tmp_path / "scripts")
    monkeypatch.setattr(A, "DEPLOY", tmp_path / "deploy")
    monkeypatch.setattr(A, "_all_tracked", lambda: sorted(tmp_path.rglob("*.py")))


_PKG = {
    "src/sibyl/pkg/__init__.py": "from sibyl.pkg import sub_a\nfrom sibyl.pkg.sub_b import f\n",
    "src/sibyl/pkg/sub_a.py": "def _a():\n    pass\n",
    "src/sibyl/pkg/sub_b.py": "def f():\n    pass\n",
    "src/sibyl/pkg/sub_c.py": "def _c():\n    pass\n",
    "src/sibyl/other/__init__.py": "from sibyl.pkg import sub_c\n",
    "tests/test_pkg.py": "from sibyl.pkg import sub_a, sub_c\nfrom sibyl.pkg.sub_b import f\n",
}


def test_a_submodule_its_package_init_imports_is_wired(tmp_path, monkeypatch) -> None:
    """hunt_rules/__init__ imports one module per rule into its catalog; run_spec imports
    only the package. Both import forms count (``from pkg import sub``, ``from pkg.sub
    import f``). A sibling imported only by ANOTHER package's ``__init__`` does not."""
    _tree(tmp_path, monkeypatch, {**_PKG, "scripts/run.py": "from sibyl import pkg, other\n"})
    assert A.detect() == ["src/sibyl/pkg/sub_c.py"]


def test_the_package_itself_must_be_imported_by_a_runtime_file(tmp_path, monkeypatch) -> None:
    """An ``__init__`` nobody imports wires nothing."""
    _tree(tmp_path, monkeypatch, {**_PKG, "scripts/run.py": "import os\n"})
    assert A.detect() == [
        "src/sibyl/pkg/sub_a.py",
        "src/sibyl/pkg/sub_b.py",
        "src/sibyl/pkg/sub_c.py",
    ]


def test_the_real_package_init_wired_modules_are_not_flagged() -> None:
    current = set(A.detect())
    for rel in (
        "src/sibyl/research/hunt_rules/band_ttc_side.py",
        "src/sibyl/research/hunt_rules/tail_geometry_side.py",
        "src/sibyl/ingestion/exchange_adapters/kraken_lob.py",
    ):
        assert (A.ROOT / rel).is_file() and rel not in current
