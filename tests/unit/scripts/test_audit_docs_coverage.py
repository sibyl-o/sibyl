"""Tests for scripts/audit_docs_coverage.py.

Builds fake `src/sibyl/<sub>/` trees under `tmp_path` and monkeypatches the
module's path constants (mirrors the `REPO_ROOT` monkeypatch pattern used by
`test_check_panes_against_routes.py`), so these tests never touch the real repo.
"""

from __future__ import annotations

import importlib
import json
import re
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


def test_global_doc_bare_basename_does_not_cover_but_qualified_does(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "domainx")
    (d / "README.md").write_text("# DomainX\n\nNo mention of any module here.\n")
    (d / "bare_only.py").write_text("def a():\n    pass\n")
    (d / "short_qualified.py").write_text("def b():\n    pass\n")
    (d / "full_qualified.py").write_text("def c():\n    pass\n")

    kc = tmp_path / "docs" / "KEY_CLASSES.md"
    kc.parent.mkdir(parents=True, exist_ok=True)
    kc.write_text(
        "Some doc mentions `bare_only.py` with no directory context at all.\n"
        "Another line references `domainx/short_qualified.py` explicitly.\n"
        "A third references `src/sibyl/domainx/full_qualified.py` with the full prefix.\n"
    )

    unmentioned = set(mod.detect())
    assert "src/sibyl/domainx/bare_only.py" in unmentioned, (
        "a bare basename mention in a GLOBAL doc must NOT count as coverage"
    )
    assert "src/sibyl/domainx/short_qualified.py" not in unmentioned, (
        "a dir/basename-qualified mention in a GLOBAL doc must count"
    )
    assert "src/sibyl/domainx/full_qualified.py" not in unmentioned, (
        "a src/sibyl/dir/basename-qualified mention in a GLOBAL doc must count"
    )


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


def test_update_baseline_default_is_shrink_only_and_declines_new_entries(
    tmp_path, monkeypatch, capsys
):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "seed")
    (d / "README.md").write_text("# Seed\n\nNothing mentioned.\n")
    (d / "orphan.py").write_text("def x():\n    pass\n")

    rc = mod.cmd_update_baseline(admit_new=False)
    assert rc == 0
    baseline = mod.load_baseline()
    assert "src/sibyl/seed/orphan.py" not in baseline, (
        "--update-baseline without --admit-new must NOT add new entries"
    )
    out = capsys.readouterr().out
    assert "src/sibyl/seed/orphan.py" in out, "declined entries must be printed"
    assert "DECLINED" in out
    assert "--admit-new" in out


def test_update_baseline_admit_new_adds_entries_loudly(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "seed")
    (d / "README.md").write_text("# Seed\n\nNothing mentioned.\n")
    (d / "orphan.py").write_text("def x():\n    pass\n")

    rc = mod.cmd_update_baseline(admit_new=True)
    assert rc == 0
    baseline = mod.load_baseline()
    assert "src/sibyl/seed/orphan.py" in baseline
    assert baseline["src/sibyl/seed/orphan.py"]["note"]  # non-empty, shrinking-backlog framing
    out = capsys.readouterr().out
    assert "ADMITTED" in out
    assert "src/sibyl/seed/orphan.py" in out


def test_update_baseline_prunes_covered_and_missing_entries(tmp_path, monkeypatch):
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    d = _mkdir(tmp_path / "src" / "sibyl" / "prune")
    (d / "README.md").write_text("# Prune\n\nMentions `known.py` right here.\n")
    (d / "known.py").write_text("def f():\n    pass\n")

    mod.BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    mod.BASELINE_PATH.write_text(
        json.dumps(
            {
                # now covered by the README mention above -> must be pruned
                "src/sibyl/prune/known.py": {"note": "stale"},
                # file no longer exists -> must be pruned
                "src/sibyl/prune/gone.py": {"note": "stale"},
            }
        )
        + "\n"
    )

    mod.cmd_update_baseline(admit_new=False)
    baseline = mod.load_baseline()
    assert baseline == {}


def test_check_fails_loudly_when_nothing_was_scanned(monkeypatch, capsys):
    """A gate that cannot fail is worse than no gate.

    ROOT is derived from __file__, so a relocated/vendored copy makes every
    scan loop iterate zero times. Before this guard, `--check` printed
    "✓ no unacknowledged undocumented modules" and exited 0 having scanned
    NOTHING — observed for real by invoking the script from outside the repo.
    """
    # _load_module(), not a bare import: `scripts/` only reaches sys.path via that
    # helper, so a bare import here silently depends on some OTHER test having run
    # first. pytest-randomly shuffles order, so scheduling this test first would
    # ImportError — an order-dependent flake, and a flaky test erodes trust in the
    # very gate it guards.
    mod = _load_module()

    monkeypatch.setattr(mod, "_scan", lambda: mod.ScanResult(0, 0, []))
    rc = mod.cmd_check()
    out = capsys.readouterr().out
    assert rc == 1, "scanning nothing must FAIL, not silently pass"
    assert "nothing to check" in out
    assert "ERROR, not a pass" in out


def test_baseline_writer_keeps_non_ascii_unescaped_on_disk(tmp_path, monkeypatch):
    """Assert the BYTES, not the parsed value.

    Every note in the live baseline carries an em-dash. Escaping it is lossless to
    `json.loads` -- the escaped six-character form parses back to the same single
    character -- so a round-trip assertion through `load_baseline` passes whether
    or not the writer escaped it. The damage is only visible on disk: with
    `ensure_ascii` left at its default, the first `--update-baseline` run rewrites
    all 271 live entries with escaped notes, inside exactly the diff
    `_write_baseline` exists to keep legible.

    The fixture is deliberately more than one entry, and carries non-ASCII on BOTH
    sides of the colon. A single ASCII-keyed entry cannot observe the things this
    writer actually promises: a half-fix that drops `ensure_ascii=False` from the
    key alone passes, and so does a dropped `sorted()` -- which is the dangerous
    one, because reordering loads fine and reformats all 271 lines silently.
    """
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    # out of order on purpose: the writer sorts
    entries = {
        "src/sibyl/z.py": {"note": "b — two"},
        "src/sibyl/naïve.py": {"note": "non-ASCII on the KEY side"},
        "src/sibyl/a.py": {"note": "a — one"},
    }

    mod.BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    mod._write_baseline(entries)

    # Full-file equality pins every promise at once: sort order, one entry per
    # line, two-space indent, comma placement, trailing newline, and UTF-8 on
    # both key and value.
    expected = (
        "{\n"
        '  "src/sibyl/a.py": {"note": "a — one"},\n'
        '  "src/sibyl/naïve.py": {"note": "non-ASCII on the KEY side"},\n'
        '  "src/sibyl/z.py": {"note": "b — two"}\n'
        "}\n"
    )
    assert mod.BASELINE_PATH.read_bytes() == expected.encode("utf-8")

    # no \uXXXX escape anywhere, not merely no em-dash escape. The negative
    # lookbehind matters: a note containing the LITERAL six characters —
    # serializes as \\u2014, and a bare pattern would match at the second
    # backslash and fail a correctly-written file.
    raw = mod.BASELINE_PATH.read_text(encoding="utf-8")
    assert re.search(r"(?<!\\)\\u[0-9a-fA-F]{4}", raw) is None, (
        "a character was escaped; the live baseline would churn on the next run"
    )

    # still valid JSON, and still the same object after a round trip
    assert mod.load_baseline() == entries


def test_baseline_io_pins_encoding_and_newline_explicitly(tmp_path, monkeypatch):
    """Assert the CALL, not the bytes -- the pins are invisible to a byte test here.

    `encoding="utf-8"` and `newline="\\n"` are this platform's defaults, so deleting
    them leaves the output byte-identical and every byte-equality assertion green.
    Measured, not assumed: with both pins removed from `_write_baseline` and the one
    in `load_baseline` removed too, the whole suite still passed 11/11. The failure
    those pins prevent -- a cp1252 host writing 0x97 for the em-dash, or `newline=None`
    committing CRLF and reformatting all 271 lines on the next run from another OS --
    only materializes on a host that cannot run this suite.

    So this test spies on the kwargs instead. It is coupled to the call shape rather
    than to behaviour, which is the right trade for a pin whose effect is
    platform-conditional: the alternative is a guarantee nothing checks.
    """
    mod = _load_module()
    _patch_root(monkeypatch, mod, tmp_path)

    seen: dict[str, dict] = {}
    real_write, real_read = Path.write_text, Path.read_text

    def spy_write(self, data, *args, **kwargs):
        if self == mod.BASELINE_PATH:
            seen["write"] = kwargs
        return real_write(self, data, *args, **kwargs)

    def spy_read(self, *args, **kwargs):
        if self == mod.BASELINE_PATH:
            seen["read"] = kwargs
        return real_read(self, *args, **kwargs)

    mod.BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "write_text", spy_write)
    monkeypatch.setattr(Path, "read_text", spy_read)

    mod._write_baseline({"src/sibyl/x/y.py": {"note": "pinned — or not"}})
    mod.load_baseline()

    assert seen["write"].get("encoding") == "utf-8", "write encoding not pinned"
    assert seen["write"].get("newline") == "\n", "write newline not pinned (CRLF risk)"
    assert seen["read"].get("encoding") == "utf-8", "read encoding not pinned"
