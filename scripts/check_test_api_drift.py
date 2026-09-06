#!/usr/bin/env python3
"""Detect ``monkeypatch.setattr`` calls whose target attribute no longer exists.

This is the failure mode that bit three IBKR test refactors in a row
(kwarg → ``_probe`` attr → ``tick()`` method). Each time, a production rename
landed cleanly but the test suite kept patching the old name, so the tests
passed locally by patching a stub onto a no-longer-real attribute. CI was
green; the actual code path was untested.

What this script does
---------------------
Scan every ``tests/**/*.py`` for ``monkeypatch.setattr(...)`` calls in either
form:

* **String form** — ``monkeypatch.setattr("pkg.mod.attr", value)``
* **Object form** — ``monkeypatch.setattr(mod, "attr", value)``

For each call, resolve the target module by parsing the test file's imports,
import the module, and confirm the attribute exists. Fail when it doesn't.

Calls whose target can't be statically resolved (``self.foo``, locally-built
objects, factory results) are reported as ``UNRESOLVED`` and ignored. The
goal is to catch the easy 90% — name-level drift — not the entire long tail.

Exit codes
----------
0  — no resolvable drift detected.
1  — at least one ``setattr`` call targets a missing attribute.
2  — unexpected error (bad repo root, import system blown up, etc.).

Usage
-----
::

    uv run python scripts/check_test_api_drift.py
    uv run python scripts/check_test_api_drift.py --json
    uv run python scripts/check_test_api_drift.py --show-unresolved
"""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
import sys
import warnings
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_ROOTS: tuple[Path, ...] = (REPO_ROOT / "tests",)


# Modules whose import side-effects are too heavy / GPU-requiring / network-
# bound to load in a CI lint job. Hits here are skipped with a NOTE.
SKIP_MODULES: frozenset[str] = frozenset(
    {
        # torch is optional and pulls in CUDA wheels we don't want in this lint.
        "torch",
    }
)


@dataclass(frozen=True)
class Finding:
    file: Path
    lineno: int
    target: str  # "pkg.mod.attr" form for display
    kind: str  # MISSING | UNRESOLVED | UNIMPORTABLE | SKIPPED


def _build_name_map(tree: ast.AST) -> dict[str, str]:
    """Return ``{local_name: dotted_module_path}`` for a parsed test module."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    # ``import a.b.c as x`` → local "x" → full path "a.b.c"
                    out[alias.asname] = alias.name
                else:
                    # ``import a.b.c`` → local "a" → still "a" (we'll re-walk
                    # ``.b.c`` via the Attribute chain). If we mapped local
                    # "a" → "a.b.c" we'd double-count those segments.
                    out[alias.name.split(".")[0]] = alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            level = node.level or 0
            if level:
                # Relative imports are rare in tests; punt on them — the
                # name map just won't contain the entry and the call will
                # show up as UNRESOLVED.
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                # ``from pkg.mod import x`` → x lives at pkg.mod.x.
                out[local] = f"{module}.{alias.name}" if module else alias.name
    return out


def _resolve_target(arg: ast.expr, name_map: dict[str, str]) -> str | None:
    """Convert the first arg of monkeypatch.setattr() to a dotted path or None.

    Handles ``Name``, ``Attribute`` chains, and string constants. Anything else
    (Call, Subscript, Lambda) returns None — we can't follow it statically.
    """
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.Name):
        return name_map.get(arg.id, arg.id)
    if isinstance(arg, ast.Attribute):
        # Walk the chain: foo.bar.baz → (foo, bar, baz)
        parts: list[str] = []
        cur: ast.expr = arg
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if not isinstance(cur, ast.Name):
            return None
        parts.append(cur.id)
        parts.reverse()
        # Substitute the root if we have a known import alias for it.
        if parts[0] in name_map:
            parts[0] = name_map[parts[0]]
        return ".".join(parts)
    return None


def _split_target(target: str, has_explicit_attr: str | None) -> tuple[str, str] | None:
    """Return ``(module_path, attr_name)`` from a target + optional attr arg."""
    if has_explicit_attr is not None:
        # Object form: ``setattr(mod, "attr", value)``. ``target`` is the
        # module/object path; ``has_explicit_attr`` is the literal attr name.
        return target, has_explicit_attr
    # String form: split on the last dot.
    if "." not in target:
        return None
    module, _, attr = target.rpartition(".")
    return module, attr


def _try_import(module_path: str) -> object | None:
    """Import a module, falling back at most one segment.

    ``pkg.mod.SomeClass`` → try ``pkg.mod.SomeClass`` (fails, not a module),
    then ``pkg.mod`` (succeeds). One level only — if both fail, return None
    (UNIMPORTABLE). Falling back further would let ``a.b.c.d`` resolve to
    ``a`` and produce noisy false MISSINGs on real ImportErrors.
    """
    if not module_path:
        return None
    candidates = [module_path]
    if "." in module_path:
        candidates.append(module_path.rsplit(".", 1)[0])
    for candidate in candidates:
        if candidate in SKIP_MODULES or candidate.split(".")[0] in SKIP_MODULES:
            return _SKIPPED_SENTINEL
        try:
            return importlib.import_module(candidate)
        except (ImportError, ModuleNotFoundError, ValueError):
            continue
        except Exception:  # noqa: BLE001 - third-party import-time bombs
            # Any other import-time failure (e.g. environment-specific bombs)
            # is treated as "can't check this one — pass it through".
            return None
    return None


_SKIPPED_SENTINEL = object()


def _walk_attrs(obj: object, attr_chain: list[str]) -> bool:
    """Return True if every step of ``attr_chain`` resolves on ``obj``."""
    cur = obj
    for name in attr_chain:
        if not hasattr(cur, name):
            return False
        cur = getattr(cur, name)
    return True


def _declares_optional_attr(call: ast.Call) -> bool:
    """True when the call itself declares the patched ATTRIBUTE may be absent.

    pytest's signature is ``setattr(target, name, value, raising=True)``;
    ``raising=False`` suppresses the AttributeError when the attribute is not
    there. That is an author-time declaration of optionality, so a MISSING
    verdict on such a call is the documented case rather than drift.

    Deliberately keyword-only and literal-only. A positional
    ``setattr(os, "x", v, False)`` or a computed ``raising=flag`` is NOT
    exempted: this gate fails CLOSED on anything it cannot read statically, and
    the author's fix (write the literal keyword) is trivial.

    ``create=`` is deliberately NOT accepted. It is ``unittest.mock.patch``'s
    kwarg — pytest's ``setattr`` rejects it with TypeError — and ``scan_file``
    only matches a literal ``monkeypatch`` receiver, so such a call could never
    reach here anyway.
    """
    return any(
        kw.arg == "raising"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is False
        for kw in call.keywords
    )


def check_call(
    call: ast.Call,
    name_map: dict[str, str],
    file: Path,
) -> Finding | None:
    """Validate one ``monkeypatch.setattr(...)`` call. Returns None on OK."""
    if not call.args:
        return None

    first = _resolve_target(call.args[0], name_map)
    if first is None:
        return Finding(file, call.lineno, ast.unparse(call.args[0]), "UNRESOLVED")

    # Distinguish string-form (1-arg target) from object-form (target + attr).
    explicit_attr: str | None = None
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
        if isinstance(call.args[1].value, str):
            explicit_attr = call.args[1].value

    split = _split_target(first, explicit_attr)
    if split is None:
        return Finding(file, call.lineno, first, "UNRESOLVED")
    module_path, attr = split

    target_display = f"{module_path}.{attr}"
    mod = _try_import(module_path)
    if mod is _SKIPPED_SENTINEL:
        return Finding(file, call.lineno, target_display, "SKIPPED")
    if mod is None:
        return Finding(file, call.lineno, target_display, "UNIMPORTABLE")

    # ``module_path`` may have included an extra ``ClassName`` segment that
    # _try_import shrank to the actual module. Re-derive the attr chain by
    # comparing.
    actual_mod_name = getattr(mod, "__name__", module_path)
    remainder = module_path.removeprefix(actual_mod_name).lstrip(".")
    chain = [*([] if not remainder else remainder.split(".")), attr]

    if _walk_attrs(mod, chain):
        return None

    # The exemption lands HERE, on the MISSING verdict alone, and not earlier.
    # `raising=False` declares the ATTRIBUTE optional; it says nothing about
    # whether the target resolves or the module imports, so UNRESOLVED /
    # UNIMPORTABLE / SKIPPED above must still report. An earlier return dropped
    # those two streams as a side effect (UNRESOLVED 10->7, UNIMPORTABLE
    # 478->473) — signal loss well outside the rationale.
    #
    # Motivating case: `os.sched_getaffinity` is Linux-only, and
    # `tests/unit/scripts/test_rsi_a9_c4.py` patches it with `raising=False` to
    # drive `available_concurrency()`'s fallback chain. Flagging that made
    # `just pre-push` red on main for every macOS developer, on a test that is
    # correct, while CI (Linux) stayed green and never saw it.
    #
    # Known and accepted: this also exempts an attribute that exists today and
    # is renamed later, if the call already carried `raising=False`. That is
    # inherent to honouring the declaration.
    if _declares_optional_attr(call):
        return None
    return Finding(file, call.lineno, target_display, "MISSING")


def scan_file(path: Path) -> list[Finding]:
    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return []
    name_map = _build_name_map(tree)
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if (
            isinstance(f, ast.Attribute)
            and f.attr == "setattr"
            and isinstance(f.value, ast.Name)
            and f.value.id == "monkeypatch"
        ):
            result = check_call(node, name_map, path)
            if result is not None:
                findings.append(result)
    return findings


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human report.",
    )
    p.add_argument(
        "--show-unresolved",
        action="store_true",
        help="Print UNRESOLVED entries (static analysis couldn't follow the target).",
    )
    p.add_argument(
        "--show-unimportable",
        action="store_true",
        help="Print UNIMPORTABLE entries (target module raised on import).",
    )
    args = p.parse_args(argv)

    # Suppress noisy import-time warnings (deprecations, etc.).
    warnings.filterwarnings("ignore")
    # Make src/ importable.
    sys.path.insert(0, str(REPO_ROOT / "src"))
    os.environ.setdefault("SIBYL_AUTH_DISABLED", "1")

    test_files: list[Path] = []
    for root in TEST_ROOTS:
        if root.is_dir():
            test_files.extend(sorted(root.rglob("*.py")))

    all_findings: list[Finding] = []
    for path in test_files:
        try:
            all_findings.extend(scan_file(path))
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive
            print(f"WARN: scanning {path} crashed: {exc}", file=sys.stderr)

    by_kind: dict[str, list[Finding]] = defaultdict(list)
    for f in all_findings:
        by_kind[f.kind].append(f)

    if args.json:
        print(
            json.dumps(
                {
                    kind: [
                        {
                            "file": str(f.file.relative_to(REPO_ROOT)),
                            "line": f.lineno,
                            "target": f.target,
                        }
                        for f in sorted(group, key=lambda x: (str(x.file), x.lineno))
                    ]
                    for kind, group in by_kind.items()
                },
                indent=2,
            )
        )
        return 1 if by_kind.get("MISSING") else 0

    n_total = len(all_findings)
    n_missing = len(by_kind.get("MISSING", []))
    n_unresolved = len(by_kind.get("UNRESOLVED", []))
    n_unimportable = len(by_kind.get("UNIMPORTABLE", []))
    n_skipped = len(by_kind.get("SKIPPED", []))
    print(
        f"scanned {len(test_files)} test files; "
        f"MISSING={n_missing} UNRESOLVED={n_unresolved} "
        f"UNIMPORTABLE={n_unimportable} SKIPPED={n_skipped} (total findings={n_total})"
    )

    def _emit(kind: str, header: str) -> None:
        items = sorted(by_kind.get(kind, []), key=lambda x: (str(x.file), x.lineno))
        if not items:
            return
        print(f"\n{header} ({len(items)})")
        print("-" * 72)
        for f in items:
            print(f"  {f.file.relative_to(REPO_ROOT)}:{f.lineno}    {f.target}")

    _emit("MISSING", "✗ MISSING — monkeypatch.setattr target no longer exists")
    if args.show_unresolved:
        _emit("UNRESOLVED", "? UNRESOLVED — can't statically resolve the target")
    if args.show_unimportable:
        _emit("UNIMPORTABLE", "? UNIMPORTABLE — target module raised on import")

    if n_missing:
        print(
            "\nWhy this matters: the test patches an attribute that's been renamed "
            "or removed. The patched-in stub silently shadows nothing, so the test "
            "passes without exercising the real code path.",
        )
        return 1
    print("\nOK: every resolvable monkeypatch.setattr target exists on its module.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
