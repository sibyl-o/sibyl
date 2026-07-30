"""Tests for scripts/audit_docs_coverage.py.

Builds fake `src/sibyl/<sub>/` trees under `tmp_path` and monkeypatches the
module's path constants (mirrors the `REPO_ROOT` monkeypatch pattern used by
`test_check_panes_against_routes.py`), so these tests never touch the real repo.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("audit_docs_coverage")
    return importlib.reload(mod)


def _patch_root(monkeypatch: pytest.MonkeyPatch, mod, root: Path) -> None:
    monkeypatch.setattr(mod, "ROOT", root)
    monkeypatch.setattr(mod, "SRC", root / "src" / "sibyl")
    monkeypatch.setattr(mod, "KEY_CLASSES_PATH", root / "docs" / "KEY_CLASSES.md")
    monkeypatch.setattr(mod, "RULES_DIR", root / ".claude" / "rules")
    monkeypatch.setattr(mod, "BASELINE_PATH", root / "docs_coverage_baseline.json")


def _mkdir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


# --- Part 1: mention-anywhere ratchet ----------------------------------------


def test_prose_mention_counts_as_covered(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "foo")
    (d / "README.md").write_text(
        "# Foo\n\nSome prose mentions `bar.py` as the inline helper for this subsystem.\n"
    )
    (d / "bar.py").write_text("def helper():\n    pass\n")
    (d / "baz.py").write_text("def other():\n    pass\n")

    unmentioned = set(mod.detect())
    assert "src/sibyl/foo/bar.py" not in unmentioned, (
        "prose mention (no table row) must count as covered"
    )
    assert "src/sibyl/foo/baz.py" in unmentioned, "a module mentioned nowhere must be flagged"


def test_mention_inside_another_rows_cell_counts_but_true_omission_fails(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "pkg")
    (d / "README.md").write_text(
        "# Pkg\n\n"
        "| File | Purpose |\n"
        "|---|---|\n"
        "| `alpha.py` | Handles alpha stuff; see beta.py for the helper it wraps. |\n"
    )
    (d / "alpha.py").write_text("def run():\n    pass\n")
    (d / "beta.py").write_text("def helper():\n    pass\n")
    (d / "gamma.py").write_text("def untouched():\n    pass\n")

    unmentioned = set(mod.detect())
    assert "src/sibyl/pkg/alpha.py" not in unmentioned
    assert "src/sibyl/pkg/beta.py" not in unmentioned, (
        "known limitation, documented honestly: a mention inside ANOTHER row's cell still counts"
    )
    assert "src/sibyl/pkg/gamma.py" in unmentioned, "mentioned nowhere must still fail"


def test_dir_without_readme_is_skipped_entirely(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    documented = _mkdir(tmp_path / "src" / "sibyl" / "documented")
    (documented / "README.md").write_text("# Documented\n\nMentions `known.py` right here.\n")
    (documented / "known.py").write_text("def f():\n    pass\n")

    nodoc = _mkdir(tmp_path / "src" / "sibyl" / "nodoc")
    (nodoc / "orphan.py").write_text("def g():\n    pass\n")

    result = mod._scan()
    assert result.n_subsystems == 1, "a dir with no README.md must never be demanded/counted"
    assert result.n_modules == 1
    assert not any("nodoc" in m for m in result.unmentioned)


def test_init_and_private_modules_are_skipped(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "skiptest")
    (d / "README.md").write_text("# Skiptest\n\nMentions `foo.py`.\n")
    (d / "__init__.py").write_text("")
    (d / "_private.py").write_text("def hidden():\n    pass\n")
    (d / "foo.py").write_text("def visible():\n    pass\n")

    result = mod._scan()
    assert result.n_modules == 1, "__init__.py and _-prefixed modules must never be candidates"
    assert result.unmentioned == []


# --- ratchet gate (--check / baseline) ---------------------------------------


def test_check_passes_when_baselined_and_fails_when_not(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "gated")
    (d / "README.md").write_text("# Gated\n\nNo mention of the orphan here.\n")
    (d / "orphan.py").write_text("def x():\n    pass\n")

    # Not in the baseline yet -> must fail.
    mod.BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    mod.BASELINE_PATH.write_text("{}\n")
    rc = mod.cmd_check()
    assert rc == 1
    out = capsys.readouterr().out
    assert "src/sibyl/gated/orphan.py" in out

    # Baseline it -> must pass.
    mod.BASELINE_PATH.write_text(
        json.dumps({"src/sibyl/gated/orphan.py": {"note": "TODO: acknowledged for the test"}})
        + "\n"
    )
    rc = mod.cmd_check()
    assert rc == 0


def test_update_baseline_seeds_new_entries_with_a_note(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "seed")
    (d / "README.md").write_text("# Seed\n\nNothing mentioned.\n")
    (d / "orphan.py").write_text("def x():\n    pass\n")

    mod.cmd_update_baseline()
    baseline = mod.load_baseline()
    assert "src/sibyl/seed/orphan.py" in baseline
    assert baseline["src/sibyl/seed/orphan.py"]["note"]  # non-empty, shrinking-backlog framing


# --- Part 2: advisory symbol-existence lint ----------------------------------


def test_symbol_lint_flags_missing_symbol_but_not_present_one(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "symtest")
    (d / "README.md").write_text(
        "# Symtest\n\n"
        "| File | Purpose |\n"
        "|---|---|\n"
        "| `sym.py` | `RealFunc` handles the real case; `FakeFunc` handles a renamed/removed one. |\n"
    )
    (d / "sym.py").write_text("def RealFunc():\n    pass\n")

    findings = mod._symbol_findings()
    tokens = {f.token for f in findings}
    assert "FakeFunc" in tokens, "an absent backticked identifier must be flagged"
    assert "RealFunc" not in tokens, "a present backticked identifier must NOT be flagged"

    rc = mod.cmd_symbols()
    out = capsys.readouterr().out
    assert rc == 0, "--symbols must always exit 0, even with findings"
    assert "FakeFunc" in out


def test_check_fails_loudly_when_nothing_was_scanned(monkeypatch, capsys):
    """A gate that cannot fail is worse than no gate.

    ROOT is derived from __file__, so a relocated/vendored copy makes every
    scan loop iterate zero times. Before this guard, `--check` printed
    "✓ no unacknowledged undocumented modules" and exited 0 having scanned
    NOTHING — observed for real by invoking the script from outside the repo.
    """
    import audit_docs_coverage as mod

    monkeypatch.setattr(mod, "_scan", lambda: mod.ScanResult(0, 0, []))
    rc = mod.cmd_check()
    out = capsys.readouterr().out
    assert rc == 1, "scanning nothing must FAIL, not silently pass"
    assert "nothing to check" in out
    assert "ERROR, not a pass" in out
