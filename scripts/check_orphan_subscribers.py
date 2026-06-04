#!/usr/bin/env python3
"""Lint: SettlementBus subscriber classes must be wired (constructed) in src.

A class implementing the ``SettlementSubscriber`` protocol (i.e. defining an
``on_settlement`` method) only does anything if some production code
*constructs* it and calls ``bus.subscribe(it)``. A fully-built subscriber that
is never constructed is dead weight that *looks* live — the exact shape of
``ModelPerformanceMonitor`` (dead-code audit 2026-06-04): a complete rolling
accuracy/Brier monitor whose sole "call site" was its own docstring.

This guard flags any ``on_settlement``-defining class that is never *called*
(AST ``Call`` node) anywhere in ``src/sibyl/`` — using the AST, not a regex, so
a construction that exists only inside the class's own docstring example does
NOT count as wiring. ``typing.Protocol`` definitions, base classes subclassed
elsewhere, and public ``__init__`` exports are skipped (intentional, not dead).

Resolutions for a flagged class:
  * Wire it — construct it + ``bus.subscribe(...)`` in production code.
  * Annotate ``# allow-orphan: <reason>`` on the line above the ``class``.
  * Accept it as known debt — ``scripts/check_orphan_subscribers.py --write-baseline``.

Baseline: ``scripts/check_orphan_subscribers.baseline.txt``. The guard only
fails on orphans NOT in the baseline, so it catches *new* unwired subscribers
without forcing a cleanup of pre-existing ones.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "sibyl"
BASELINE_PATH = Path(__file__).resolve().parent / "check_orphan_subscribers.baseline.txt"

# The SettlementSubscriber protocol method. A class defining this is a
# settlement-bus subscriber and must be constructed + subscribed to function.
PROTOCOL_METHODS = {"on_settlement"}


def _base_names(node: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for b in node.bases:
        if isinstance(b, ast.Name):
            names.add(b.id)
        elif isinstance(b, ast.Attribute):
            names.add(b.attr)
    return names


def _subscriber_classes(path: Path) -> list[tuple[str, int, str | None]]:
    """Return (class_name, lineno, exempt_reason|None) for subscriber classes.

    A subscriber class defines a PROTOCOL_METHODS method and is NOT itself a
    ``typing.Protocol`` declaration.
    """
    try:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (SyntaxError, OSError):
        return []
    lines = text.splitlines()
    out: list[tuple[str, int, str | None]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if "Protocol" in _base_names(node):
            continue  # the protocol definition itself, not a subscriber
        methods = {
            n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if not (methods & PROTOCOL_METHODS):
            continue
        # An '# allow-orphan: <reason>' on the line above the class (or above
        # its first decorator) is an explicit, documented exemption.
        first_line = node.decorator_list[0].lineno if node.decorator_list else node.lineno
        exempt: str | None = None
        if first_line - 2 >= 0:
            prev = lines[first_line - 2].strip()
            m = re.match(r"#\s*allow-orphan:\s*(.+)", prev)
            if m:
                exempt = m.group(1).strip()
        out.append((node.name, node.lineno, exempt))
    return out


def _constructed_names(src_files: list[Path]) -> set[str]:
    """Set of every name that is *called* anywhere in src (AST ``Call`` nodes).

    AST-based on purpose: a construction inside a docstring/comment (e.g.
    ``ModelPerformanceMonitor`` only appears in its own docstring example) is a
    string literal, NOT a ``Call`` node, so it does not count as wiring — while
    a genuine ``SettlementToLiveBridge(...)`` in the same file it is defined in
    DOES count. A regex ``ClassName(`` could not tell these apart.
    """
    names: set[str] = set()
    for py in src_files:
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except (SyntaxError, OSError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    names.add(func.id)
                elif isinstance(func, ast.Attribute):
                    names.add(func.attr)
    return names


def _is_base_class(class_name: str, src_files: list[Path]) -> bool:
    """True if some src class subclasses ``class_name`` — then it's a base, and
    the SUBCLASS is the real subscriber (checked on its own)."""
    pat = re.compile(r"^\s*class\s+\w+\s*\([^)]*\b" + re.escape(class_name) + r"\b", re.MULTILINE)
    for py in src_files:
        try:
            if pat.search(py.read_text(encoding="utf-8")):
                return True
        except OSError:
            continue
    return False


def _exported_in_init(class_name: str, src_files: list[Path]) -> bool:
    """True if ``class_name`` is named in any package ``__init__.py`` — a public
    API export / re-export, which is intentional even if not internally built."""
    esc = re.escape(class_name)
    needle = re.compile(r"['\"]" + esc + r"['\"]|\b" + esc + r"\b")
    for py in src_files:
        if py.name != "__init__.py":
            continue
        try:
            if needle.search(py.read_text(encoding="utf-8")):
                return True
        except OSError:
            continue
    return False


def find_orphans() -> list[str]:
    """Return sorted 'rel/path.py::ClassName' keys for unwired subscribers.

    A class is flagged only when it is a settlement subscriber that is (a) not a
    base class subclassed elsewhere, (b) not a public ``__init__`` export, and
    (c) never constructed in src/ outside its own file. That conjunction keeps
    the false-positive rate low: base classes (wired via a subclass) and public
    API surfaces are intentional, not dead.
    """
    src_files = list(SRC.rglob("*.py"))
    constructed = _constructed_names(src_files)
    orphans: list[str] = []
    for py in src_files:
        for name, _lineno, exempt in _subscriber_classes(py):
            if exempt is not None:
                continue
            if name in constructed:
                continue
            if _is_base_class(name, src_files):
                continue
            if _exported_in_init(name, src_files):
                continue
            rel = py.relative_to(REPO_ROOT).as_posix()
            orphans.append(f"{rel}::{name}")
    return sorted(orphans)


def _load_baseline() -> set[str]:
    if not BASELINE_PATH.exists():
        return set()
    return {
        ln.strip()
        for ln in BASELINE_PATH.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Overwrite the baseline with the current orphan set (accept as debt).",
    )
    parser.add_argument(
        "--ignore-baseline",
        action="store_true",
        help="Report every orphan, even baselined ones.",
    )
    args = parser.parse_args(argv)

    orphans = find_orphans()

    if args.write_baseline:
        header = (
            "# Orphaned SettlementBus subscribers — built but never constructed/\n"
            "# subscribed in src/. Each is known debt pending an operator decision\n"
            "# (wire it, or remove it). Regenerate after changes with:\n"
            "#   scripts/check_orphan_subscribers.py --write-baseline\n"
        )
        BASELINE_PATH.write_text(header + "\n".join(orphans) + ("\n" if orphans else ""))
        print(
            f"check_orphan_subscribers: wrote {len(orphans)} baseline entries "
            f"to {BASELINE_PATH.name}"
        )
        return 0

    baseline = set() if args.ignore_baseline else _load_baseline()
    new = [k for k in orphans if k not in baseline]
    if new:
        print(
            "check_orphan_subscribers: NEW orphaned subscriber(s) — defines "
            "on_settlement but is never constructed/subscribed in src/:",
            file=sys.stderr,
        )
        for k in new:
            print(f"  {k}", file=sys.stderr)
        print(
            "\nFix: wire it (construct + bus.subscribe(...) in production), OR add "
            "`# allow-orphan: <reason>` above the class, OR accept it as debt with "
            "`scripts/check_orphan_subscribers.py --write-baseline`.",
            file=sys.stderr,
        )
        return 1

    print(f"check_orphan_subscribers: {len(orphans)} unwired subscriber(s), all baselined ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
