"""Unit tests for StringConstantsArtifact.

The load-bearing test is ``test_render_diff_applies_to_real_prompts``: it proves
the AST-located, freshly-rendered diff actually applies via ``git apply --3way``
against the *real* analysis_prompts.py and that the mutated constant round-trips.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from sibyl.optim.artifact import (
    StringConstantsArtifact,
    _bump_version,
    _pyquote,
    _render_assignment,
    diff_size,
    make_git_patch,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PROMPTS_REL = "src/sibyl/domains/equities/analysis_prompts.py"
PROMPTS_SRC = REPO_ROOT / PROMPTS_REL
PROMPT_SYMBOLS = (
    "EQUITY_ANALYSIS_SYSTEM_PROMPT",
    "_FILING_FIELDS",
    "_NEWS_FIELDS",
    "_COMPOSITE_FIELDS",
)


# ── quoting / rendering helpers ────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    [
        "plain",
        'has "double" quotes',
        "has 'single' quotes",
        "back\\slash and \\n literal-ish",
        "tab\there",
        "unicode — em dash and π",
        'triple """ inside',
        "trailing backslash \\",
    ],
)
def test_pyquote_roundtrips_through_python(value):
    rendered = _pyquote(value)
    assert ast.literal_eval(rendered) == value


def test_render_assignment_single_line():
    assert _render_assignment("X", "hello") == ['X = "hello"']


def test_render_assignment_multiline_roundtrips():
    value = "line one\nline two\nline three"
    lines = _render_assignment("X", value)
    module = "\n".join(lines)
    ns: dict = {}
    exec(module, ns)  # noqa: S102 — controlled, generated source
    assert ns["X"] == value


def test_render_assignment_trailing_newline_roundtrips():
    value = "a\nb\n"
    ns: dict = {}
    exec("\n".join(_render_assignment("X", value)), ns)  # noqa: S102
    assert ns["X"] == value


@pytest.mark.parametrize("v,expected", [("1.0", "1.1"), ("2.9", "2.10"), ("v3", "v3-opt")])
def test_bump_version(v, expected):
    assert _bump_version(v) == expected


def test_diff_size_counts_changed_lines():
    diff = (
        "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n"
        "@@ -1,2 +1,2 @@\n context\n-old line\n+new line\n"
    )
    assert diff_size(diff) == 2  # +++/--- excluded


def test_make_git_patch_empty_when_identical():
    assert make_git_patch("x", "same\n", "same\n") == ""


# ── against the real analysis_prompts.py ───────────────────────────────


@pytest.fixture
def prompts_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A tiny git repo containing a copy of the real analysis_prompts.py."""
    repo = tmp_path / "repo"
    dest = repo / PROMPTS_REL
    dest.parent.mkdir(parents=True)
    dest.write_text(PROMPTS_SRC.read_text())
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=repo, check=True)
    return repo, dest


def _artifact(repo: Path, dest: Path) -> StringConstantsArtifact:
    return StringConstantsArtifact(
        key="equities_analysis_prompts",
        file_path=dest,
        repo_dir=repo,
        symbols=PROMPT_SYMBOLS,
        test_paths=("tests/unit/domains/equities/test_analysis_prompts.py",),
        version_symbol="PROMPT_VERSION",
    )


def _eval_symbol(path: Path, symbol: str) -> str:
    """Pull the evaluated value of a module-level str constant from a file."""
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == symbol
            and isinstance(node.value, ast.Constant)
        ):
            return node.value.value
    raise KeyError(symbol)


def test_read_extracts_the_four_constants(prompts_repo):
    repo, dest = prompts_repo
    values = _artifact(repo, dest).read()
    assert set(values) == set(PROMPT_SYMBOLS)
    assert "senior equity research analyst" in values["EQUITY_ANALYSIS_SYSTEM_PROMPT"]
    assert "moat_durability" in values["_FILING_FIELDS"]
    assert "overall_conviction" in values["_COMPOSITE_FIELDS"]


def test_read_rejects_non_constant_symbol(prompts_repo):
    repo, dest = prompts_repo
    # FILING_ANALYSIS_PROMPT's RHS is a .replace() call → not a string Constant.
    art = StringConstantsArtifact(
        key="bad",
        file_path=dest,
        repo_dir=repo,
        symbols=("FILING_ANALYSIS_PROMPT",),
    )
    with pytest.raises(ValueError, match="not found as plain string constants"):
        art.read()


def test_render_diff_empty_when_unchanged(prompts_repo):
    repo, dest = prompts_repo
    art = _artifact(repo, dest)
    assert art.render_diff(art.read()) == ""


def test_render_diff_applies_to_real_prompts(prompts_repo):
    """THE SPIKE: generated patch applies via git apply --3way; value round-trips."""
    repo, dest = prompts_repo
    art = _artifact(repo, dest)
    values = art.read()

    new = dict(values)
    new["EQUITY_ANALYSIS_SYSTEM_PROMPT"] = (
        values["EQUITY_ANALYSIS_SYSTEM_PROMPT"] + " Be especially alert to channel stuffing."
    )
    patch = art.render_diff(new)
    assert patch.startswith("diff --git ")
    assert "index " in patch  # blob-sha line → --3way support
    assert diff_size(patch) > 0

    patch_file = repo / "change.patch"
    patch_file.write_text(patch)
    proc = subprocess.run(
        ["git", "apply", "--3way", "change.patch"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"git apply --3way failed: {proc.stderr}"

    # The constant now holds the mutated value, and PROMPT_VERSION was bumped.
    assert (
        _eval_symbol(dest, "EQUITY_ANALYSIS_SYSTEM_PROMPT") == new["EQUITY_ANALYSIS_SYSTEM_PROMPT"]
    )
    assert _eval_symbol(dest, "PROMPT_VERSION") == "1.1"
    # Untouched constants are byte-identical (no spurious diff).
    assert _eval_symbol(dest, "_FILING_FIELDS") == values["_FILING_FIELDS"]


def test_render_diff_multiline_constant_applies_and_roundtrips(prompts_repo):
    repo, dest = prompts_repo
    art = _artifact(repo, dest)
    values = art.read()

    new = dict(values)
    new["_FILING_FIELDS"] = values["_FILING_FIELDS"] + '\n- "new_field": float 0-1 (test)'
    patch = art.render_diff(new, bump_version=False)
    (repo / "m.patch").write_text(patch)
    proc = subprocess.run(
        ["git", "apply", "--3way", "m.patch"], cwd=repo, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert _eval_symbol(dest, "_FILING_FIELDS") == new["_FILING_FIELDS"]


def test_current_version(prompts_repo):
    repo, dest = prompts_repo
    assert _artifact(repo, dest).current_version() == "1.0"
