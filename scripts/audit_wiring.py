#!/usr/bin/env python3
"""Wiring-gap auditor — find code that is built & tested but plugged into no run path.

The failure mode: a module whose public symbols are exercised by the test suite
but imported by NO runtime file (and not invoked via a registry/CLI/systemd/ABC
route). "Validated, then forgot to wire it." This catches it mechanically.

It is a *ratchet*, not a blocker: a curated baseline (`configs/wiring_baseline.json`)
records every currently-known dark module with a class + reason. `--check` fails
only when a NEW dark module appears that isn't acknowledged in the baseline — so a
dev who adds a tested-but-unwired module must either wire it or write down why it's
dark. Existing debt (the DARK_FORGOTTEN backlog) is grandfathered and surfaced by
`--report`, never silently.

Modes:
  (default / --report)  full categorized report + the DARK_FORGOTTEN backlog
  --check               CI gate: exit 1 on unacknowledged new dark modules
  --update-baseline     re-seed the baseline from the current scan (preserves
                        existing class/reason; new entries get class=UNCLASSIFIED)

Detection deliberately OVER-flags (candidates), then a curated baseline carries the
adversarially-verified classification. Static "no caller" lies on dynamic wiring;
the baseline is where that human/agent judgment lives.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "sibyl"
TESTS = ROOT / "tests"
SCRIPTS = ROOT / "scripts"
DEPLOY = ROOT / "deploy"
BASELINE_PATH = ROOT / "configs" / "wiring_baseline.json"


def _tracked_files(subdir: Path, suffix: str | None = ".py") -> list[Path]:
    """Files git TRACKS under ``subdir`` — not whatever happens to be on disk.

    ``rglob`` made this audit's result depend on workspace cleanliness. The
    self-hosted CI runners reuse their checkouts, so untracked artifacts from
    earlier jobs accumulate there and a file that is not part of the repository
    at all can change — or crash — the audit. The failure then lands on
    whichever PR happens to run next: on 2026-07-30 a five-file markdown-only
    redaction (#1570) was redded by a decode error raised while parsing
    somebody else's leftover, and passed on a clean worktree and on re-run.

    Tracked files are the same set on a laptop, a fresh clone, and a dirty
    runner, which is the property a repo-wide audit needs to be believable.

    Falls back to ``rglob`` outside a git checkout (a source tarball), where the
    tree is the only available answer.

    Backed by ONE cached ``git ls-files`` for the whole repo. The first version
    of this shelled out per call, and ``detect()`` calls it four times — that
    traded an in-process walk for four subprocess spawns and pushed the audit
    past its 60 s timeout on a loaded runner, i.e. it fixed a flake by adding
    one. A single cached listing is cheaper than the ``rglob`` it replaced.
    """
    return [
        p
        for p in _all_tracked()
        # is_relative_to, NOT a string prefix: _all_tracked() yields ABSOLUTE
        # paths, so comparing them against a repo-relative prefix silently
        # matches nothing and the audit reports zero dark modules — which then
        # passes `--check` vacuously, because zero detected means zero NEW.
        if p.is_relative_to(subdir) and (suffix is None or p.suffix == suffix) and p.is_file()
    ]


_TRACKED_CACHE: list[Path] | None = None


def _all_tracked() -> list[Path]:
    """Every tracked path in the repo, resolved once per process."""
    global _TRACKED_CACHE
    if _TRACKED_CACHE is not None:
        return _TRACKED_CACHE
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        _TRACKED_CACHE = [ROOT / name for name in out.split("\0") if name]
    except (OSError, subprocess.SubprocessError):
        # Not a git checkout (source tarball): the tree is the only answer.
        _TRACKED_CACHE = [p for p in ROOT.rglob("*") if p.is_file()]
    return _TRACKED_CACHE


# A module whose only references are config/schema/__init__ is NOT wired by them.
_DEFERRED_DIRS = ("/dl_experts/", "/learning/")  # ADR-005 DL deferral zone
_DL_HINT = re.compile(
    r"transformer|tabnet|tabpfn|tokeniz|contrastive|lstm|gnn|tcn|wavenet|mamba|kan_|itransformer"
)


def _is_nonruntime(p: Path) -> bool:
    s = str(p)
    return p.name == "__init__.py" or "/config/" in s or "schema" in p.name


def _import_ids(p: Path) -> set[str]:
    out: set[str] = set()
    try:
        tree = ast.parse(p.read_text())
    except (SyntaxError, OSError, UnicodeDecodeError):
        return out
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                out.update(a.name.split("."))
                if a.asname:
                    out.add(a.asname)
        elif isinstance(n, ast.ImportFrom):
            if n.module:
                out.update(n.module.split("."))
            for a in n.names:
                out.update(a.name.split("."))
                if a.asname:
                    out.add(a.asname)
    return out


def _public_symbols(p: Path) -> set[str]:
    syms = {p.stem}
    try:
        tree = ast.parse(p.read_text())
    except (SyntaxError, OSError, UnicodeDecodeError):
        return syms
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                syms.add(node.name)
    return syms


def _has_main(p: Path) -> bool:
    # The only unguarded read left in this module. Its two siblings above already
    # tolerate an undecodable file; an audit that walks the repo must never take
    # the whole run down over one byte it cannot read.
    try:
        txt = p.read_text()
    except (OSError, UnicodeDecodeError):
        return False
    return '__name__ == "__main__"' in txt or "__name__ == '__main__'" in txt


#: Decorators that wire a module by REGISTRATION rather than by import-of-symbol.
#: A module carrying one is invoked through its registry, so "no runtime file
#: imports its symbols" is not evidence that it is dark.
_REGISTRY_DECORATORS = ("register_check",)


def _is_type_checking_test(test: ast.expr) -> bool:
    """True for `TYPE_CHECKING` / `typing.TYPE_CHECKING` as an `if` test."""
    return getattr(test, "id", None) == "TYPE_CHECKING" or (
        getattr(test, "attr", None) == "TYPE_CHECKING"
    )


def _runtime_nodes(tree: ast.AST):
    """`ast.walk`, minus the bodies of `if TYPE_CHECKING:` blocks.

    A decorator under `if TYPE_CHECKING:` is in the AST but NEVER EXECUTES, so
    a plain `ast.walk` reported such a module as registry-wired -- fail-OPEN,
    the one direction that matters here, since it would exempt a module that
    genuinely has no runtime route. That widens the very blind spot this audit
    exists to close. The `orelse` branch DOES run at runtime, so it is walked.
    """
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(node, ast.If) and _is_type_checking_test(node.test):
                if child in node.body or child is node.test:
                    continue
            stack.append(child)


def _is_registry_wired(p: Path) -> bool:
    """True when the module registers itself into a runtime registry.

    Why this exemption exists. ``_is_nonruntime`` excludes EVERY ``__init__.py``
    from the runtime set, and ``sibyl/auditing/checks/*.py`` are wired solely by
    ``checks/__init__.py`` importing them for their ``@register_check``
    side-effect. So a check module is structurally invisible to the
    symbol-import test -- all ~48 of them are. They never surfaced only because
    none of them had a test; the first one to gain a test was reported as
    "tested but unwired", which is exactly backwards.

    Baselining it as DARK_TOOL/DARK_DEFERRED would have recorded a falsehood:
    the module is registered, reachable and runs. Narrow exemption instead, keyed
    on the decorator that does the wiring, so the audit keeps its teeth for
    modules that genuinely have no route.
    """
    try:
        tree = ast.parse(p.read_text())
    except (OSError, SyntaxError):
        return False
    for node in _runtime_nodes(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        for dec in node.decorator_list:
            fn = dec.func if isinstance(dec, ast.Call) else dec
            if (getattr(fn, "id", None) or getattr(fn, "attr", None)) in _REGISTRY_DECORATORS:
                return True
    return False


def detect() -> list[str]:
    """Return repo-relative paths of modules that are tested but not runtime-wired.

    Excludes the systematic non-gaps: CLI (Typer-assembled), systemd/`python -m`
    entrypoints, ADR-005 DL-deferral zone, and `__main__` standalones.
    """
    src_files = _tracked_files(SRC)
    runtime_files = [p for p in src_files if not _is_nonruntime(p)]
    if SCRIPTS.exists():
        runtime_files += _tracked_files(SCRIPTS)
    test_files = _tracked_files(TESTS) if TESTS.exists() else []

    runtime_ids: set[str] = set()
    for p in runtime_files:
        runtime_ids |= _import_ids(p)
    test_ids: set[str] = set()
    for p in test_files:
        test_ids |= _import_ids(p)

    # A package `__init__.py` is never a runtime file (`_is_nonruntime`), but a
    # submodule it imports runs whenever the package is imported: the hunt_rules
    # catalog `__init__` imports one module per rule, and only the package is
    # imported by name (run_spec). Count those submodules as wired, but only when
    # a runtime file imports the package itself.
    package_imports: dict[Path, set[str]] = {
        p.parent: _import_ids(p)
        for p in src_files
        if p.name == "__init__.py" and p.parent.name in runtime_ids
    }

    deploy_text = ""
    if DEPLOY.exists():
        for p in _tracked_files(DEPLOY, suffix=None):
            try:
                deploy_text += p.read_text()
            except (OSError, UnicodeDecodeError):
                pass

    out: list[str] = []
    for p in src_files:
        if p.name == "__init__.py":
            continue
        syms = _public_symbols(p)
        if syms & runtime_ids:
            continue  # imported by a runtime file
        if p.stem in package_imports.get(p.parent, set()):
            continue  # imported by its package __init__, which a runtime file imports
        if not (syms & test_ids):
            continue  # not tested → not "validated work"; out of scope here
        rel = str(p.relative_to(ROOT))
        dotted = "sibyl." + ".".join(p.relative_to(SRC).with_suffix("").parts)
        if rel in deploy_text or dotted in deploy_text or p.stem in deploy_text:
            continue  # deploy/systemd/cron entrypoint
        if "/cli/" in rel:
            continue  # Typer-assembled CLI command
        if any(d in rel for d in _DEFERRED_DIRS) or _DL_HINT.search(rel):
            continue  # ADR-005 DL deferral zone
        if _has_main(p):
            continue  # standalone __main__ entrypoint
        if _is_registry_wired(p):
            continue  # @register_check module — wired by the audit registry
        out.append(rel)
    return sorted(out)


def load_baseline() -> dict[str, dict]:
    if not BASELINE_PATH.is_file():
        return {}
    return json.loads(BASELINE_PATH.read_text())


def cmd_check() -> int:
    current = set(detect())
    baseline = load_baseline()
    new = sorted(current - set(baseline))
    gone = sorted(set(baseline) - current)
    if new:
        print("✗ wiring audit: NEW tested-but-unwired module(s) not in the baseline:\n")
        for m in new:
            print(f"    {m}")
        rel = BASELINE_PATH.relative_to(ROOT)
        print(
            f"\n  Wire it into a run path, or — if intentionally dark — add it to {rel}\n"
            "  with a class (DARK_TOOL / DARK_DEFERRED) and a reason. Helper:\n"
            "    uv run python scripts/audit_wiring.py --update-baseline   (then edit the reason)"
        )
        return 1
    msg = "✓ wiring audit: no unacknowledged dark modules."
    if gone:
        msg += f"  ({len(gone)} baseline entries now wired/removed — prune them.)"
    print(msg)
    return 0


def cmd_report() -> int:
    current = detect()
    baseline = load_baseline()
    by_class: dict[str, list[str]] = {}
    for m in current:
        cls = baseline.get(m, {}).get("class", "UNCLASSIFIED")
        by_class.setdefault(cls, []).append(m)
    order = ["DARK_FORGOTTEN", "UNCLASSIFIED", "DARK_TOOL", "DARK_DEFERRED", "WIRED_FP"]
    print(f"Wiring audit — {len(current)} tested-but-not-runtime-imported modules\n")
    for cls in order + [c for c in by_class if c not in order]:
        items = by_class.get(cls, [])
        if not items:
            continue
        print(f"  {cls}  ({len(items)})")
        if cls in ("DARK_FORGOTTEN", "UNCLASSIFIED"):
            for m in items:
                reason = baseline.get(m, {}).get("reason", "")
                print(f"    {m}")
                if reason:
                    print(f"        ⤷ {reason[:110]}")
        print()
    forgotten = by_class.get("DARK_FORGOTTEN", [])
    if forgotten:
        print(f"➜ {len(forgotten)} DARK_FORGOTTEN modules are built+tested but call nothing.")
    return 0


def cmd_update_baseline() -> int:
    current = detect()
    baseline = load_baseline()
    out: dict[str, dict] = {}
    added = 0
    todo = "TODO: classify (wire it, or DARK_TOOL/DARK_DEFERRED + reason)"
    for m in current:
        if m in baseline:
            out[m] = baseline[m]
        else:
            out[m] = {"class": "UNCLASSIFIED", "reason": todo}
            added += 1
    BASELINE_PATH.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
    pruned = len(baseline) - (len(out) - added)
    print(f"baseline updated: {len(out)} entries (+{added} new UNCLASSIFIED, {pruned} pruned).")
    if added:
        print("  → classify the new UNCLASSIFIED entries before committing.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="audit_wiring", description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="CI gate: fail on new unacknowledged dark.")
    g.add_argument("--report", action="store_true", help="Full categorized report (default).")
    g.add_argument("--update-baseline", action="store_true", help="Re-seed baseline from the scan.")
    args = ap.parse_args(argv)
    if args.check:
        return cmd_check()
    if args.update_baseline:
        return cmd_update_baseline()
    return cmd_report()


if __name__ == "__main__":
    raise SystemExit(main())
