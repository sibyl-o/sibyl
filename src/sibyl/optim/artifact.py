"""Optimizable artifacts — the thing the harness mutates.

An :class:`Artifact` exposes a set of named text values, can re-render a mutated
set as a **git patch** (never writing the file itself), and declares which tests
guard it. The prompt case is :class:`StringConstantsArtifact`, which targets
module-level *string-literal constants* (e.g. the four prompt constants in
``analysis_prompts.py``).

Design choices
--------------
* **AST location, literal re-render.** ``read()`` parses the module and returns
  the *evaluated value* of each target constant (so the mutator reasons about
  prompt text, not Python syntax). ``render_diff()`` replaces each changed
  constant's whole statement span with a freshly-rendered literal. Constants
  whose value is unchanged are left byte-for-byte untouched (no spurious diff).
* **Only plain string-literal constants are touchable.** A constant whose RHS is
  a call/expression (e.g. a triple-quoted literal followed by a ``.replace(...)``
  call) is *not* a string ``Constant`` in the AST and is rejected at :meth:`read`
  time — so the ``.format``/``.replace`` scaffolding around the prompts can never
  be mutated.
* **Robust quoting.** New values are rendered one source line per content line
  using ``json.dumps(..., ensure_ascii=False)`` as the per-segment quoter, which
  is always a valid Python string literal and keeps diffs line-local.
* **Proper git patch.** The emitted diff carries ``diff --git`` + ``index
  <old>..<new>`` blob-SHA lines, so ``git apply --3way`` is fully supported.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class Artifact(Protocol):
    """The minimal surface the harness needs from an optimizable thing."""

    key: str
    file_path: Path
    test_paths: tuple[str, ...]

    def read(self) -> dict[str, str]:
        """Return the current optimizable values: symbol → text."""
        ...

    def render_diff(self, new_value: dict[str, str]) -> str:
        """Return a git patch realizing ``new_value`` (empty string if no change)."""
        ...

    def render_new_text(self, new_value: dict[str, str]) -> str:
        """Return the full mutated file text (for tests to run against)."""
        ...

    def version_symbol(self) -> str | None:
        """Name of the version constant bumped on acceptance, or None."""


# ── rendering helpers ──────────────────────────────────────────────────


def _pyquote(segment: str) -> str:
    """A valid double-quoted Python string literal for ``segment``.

    ``json.dumps`` with ``ensure_ascii=False`` escapes backslashes, quotes, and
    control characters (incl. newlines/tabs) while leaving printable unicode
    intact — and its output is always parseable as a Python ``str`` literal.
    """
    return json.dumps(segment, ensure_ascii=False)


def _render_assignment(name: str, value: str) -> list[str]:
    """Render ``NAME = <literal>`` as a list of source lines (no trailing newline).

    Single-line values render inline; multi-line values render as a parenthesized
    implicit-concatenation, one source line per content line, so a one-line prompt
    edit shows as a one-line diff.
    """
    if "\n" not in value:
        return [f"{name} = {_pyquote(value)}"]

    segments = value.split("\n")
    # Re-attach the split newline to every segment except the last.
    pieces = [seg + "\n" for seg in segments[:-1]]
    if segments[-1] != "":
        pieces.append(segments[-1])
    lines = [f"{name} = ("]
    lines += [f"    {_pyquote(p)}" for p in pieces]
    lines.append(")")
    return lines


def _bump_version(version: str) -> str:
    """Bump the trailing numeric component (``"1.0"`` → ``"1.1"``)."""
    parts = version.split(".")
    if len(parts) >= 2 and parts[-1].isdigit():
        parts[-1] = str(int(parts[-1]) + 1)
        return ".".join(parts)
    return f"{version}-opt"


def _git_blob_sha(data: bytes) -> str:
    """git's blob object id: ``sha1("blob <len>\\0<content>")``."""
    h = hashlib.sha1()
    h.update(b"blob " + str(len(data)).encode() + b"\x00" + data)
    return h.hexdigest()


def make_git_patch(rel_path: str, old_text: str, new_text: str) -> str:
    """A ``git apply``-able patch (with index line) from old→new file text."""
    if old_text == new_text:
        return ""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    body = "".join(
        difflib.unified_diff(
            old_lines, new_lines, fromfile=f"a/{rel_path}", tofile=f"b/{rel_path}", n=3
        )
    )
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    new_sha = _git_blob_sha(new_text.encode("utf-8"))
    header = f"diff --git a/{rel_path} b/{rel_path}\nindex {old_sha[:7]}..{new_sha[:7]} 100644\n"
    return header + body


def diff_size(diff: str) -> int:
    """Number of added + removed content lines in a unified diff."""
    n = 0
    for line in diff.splitlines():
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            n += 1
    return n


# ── the prompt artifact ──────────────────────────────────────────────────


class StringConstantsArtifact:
    """Optimize a set of module-level string-literal constants in one file."""

    def __init__(
        self,
        *,
        key: str,
        file_path: Path | str,
        repo_dir: Path | str,
        symbols: tuple[str, ...],
        test_paths: tuple[str, ...] = (),
        version_symbol: str | None = None,
    ) -> None:
        self.key = key
        self.file_path = Path(file_path)
        self.repo_dir = Path(repo_dir)
        self.symbols = tuple(symbols)
        self.test_paths = tuple(test_paths)
        self._version_symbol = version_symbol

    # -- internal AST index -------------------------------------------------

    def _source(self) -> str:
        return self.file_path.read_text()

    def _assign_spans(self, source: str) -> dict[str, tuple[int, int, str]]:
        """Map symbol → (start_line, end_line, value) for str-Constant assigns.

        Lines are 1-indexed inclusive. Only assignments whose RHS is a string
        ``ast.Constant`` are indexed (so ``.replace``/``.format`` RHS is skipped).
        """
        tree = ast.parse(source)
        out: dict[str, tuple[int, int, str]] = {}
        wanted = set(self.symbols)
        if self._version_symbol:
            wanted.add(self._version_symbol)
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if not isinstance(target, ast.Name) or target.id not in wanted:
                continue
            rhs = node.value
            if isinstance(rhs, ast.Constant) and isinstance(rhs.value, str):
                out[target.id] = (node.lineno, node.end_lineno or node.lineno, rhs.value)
        return out

    # -- Artifact protocol --------------------------------------------------

    def read(self) -> dict[str, str]:
        spans = self._assign_spans(self._source())
        missing = [s for s in self.symbols if s not in spans]
        if missing:
            raise ValueError(
                f"{self.key}: symbols not found as plain string constants in "
                f"{self.file_path}: {missing} (a constant whose RHS is a .format/"
                f".replace call is not optimizable — hoist its literal first)."
            )
        return {s: spans[s][2] for s in self.symbols}

    def current_version(self) -> str | None:
        if not self._version_symbol:
            return None
        spans = self._assign_spans(self._source())
        span = spans.get(self._version_symbol)
        return span[2] if span else None

    def version_symbol(self) -> str | None:
        return self._version_symbol

    def render_new_text(self, new_value: dict[str, str], *, bump_version: bool = True) -> str:
        """Return the full mutated file text (the on-disk content after applying).

        Unchanged constants keep their exact source span; only changed constants
        are re-rendered (plus the version bump). Returns the original source
        verbatim when nothing changed.
        """
        source = self._source()
        spans = self._assign_spans(source)
        current = {s: spans[s][2] for s in self.symbols if s in spans}

        changed = {s: v for s, v in new_value.items() if s in current and v != current[s]}
        if not changed:
            return source

        edits: list[tuple[int, int, list[str]]] = []
        for symbol, new_text in changed.items():
            start, end, _ = spans[symbol]
            edits.append((start, end, _render_assignment(symbol, new_text)))

        # Bump the version constant in the same edit (if present).
        if bump_version and self._version_symbol and self._version_symbol in spans:
            v_start, v_end, v_val = spans[self._version_symbol]
            edits.append(
                (v_start, v_end, _render_assignment(self._version_symbol, _bump_version(v_val)))
            )

        new_lines = source.splitlines(keepends=True)
        # Apply edits bottom-to-top so earlier line numbers stay valid.
        for start, end, repl in sorted(edits, key=lambda e: e[0], reverse=True):
            block = "\n".join(repl) + "\n"
            new_lines[start - 1 : end] = [block]
        return "".join(new_lines)

    def render_diff(self, new_value: dict[str, str], *, bump_version: bool = True) -> str:
        source = self._source()
        new_text = self.render_new_text(new_value, bump_version=bump_version)
        if new_text == source:
            return ""
        rel_path = self.file_path.relative_to(self.repo_dir).as_posix()
        return make_git_patch(rel_path, source, new_text)


__all__ = [
    "Artifact",
    "StringConstantsArtifact",
    "diff_size",
    "make_git_patch",
]
