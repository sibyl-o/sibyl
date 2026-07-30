#!/usr/bin/env python3
"""Docs-coverage ratchet — catch modules that go silently undocumented forever.

The failure mode this closes: a subsystem grows new modules over several PRs and
its README quietly stops mentioning them — nobody notices because nothing was ever
"broken", the gap just compounds. The trigger case: 14 of 16 modules in one
subsystem (`monitoring/`) had accumulated with zero mention anywhere, across ~6 PRs,
before anyone looked (see `docs/SESSION_LOG.md`, backfilled by the commit right
before this ratchet).

Design (6-leg panel review, 2026-07-30). The obvious design — "every module needs a
row in its directory README's Component Table" — was REJECTED for three reasons:

  1. Rubber-stamp equilibrium: a row-coverage gate is satisfied by
     `| foo.py | foo helpers |`, which is worse than no row at all — it extinguishes
     the visible gap while conveying nothing.
  2. It contradicts a stated repo convention: `deploy/README.md` explicitly declares
     its table "a curated, representative subset ... not exhaustive". Per CLAUDE.md's
     "Project Organization", directory READMEs are threshold-based, not exhaustive
     module indexes. A row-coverage rule would silently rewrite that convention.
  3. Naive grep-based checking is disproven in practice: `portal_routes.py` looked
     "covered" only because its name happened to occur inside ANOTHER row's prose —
     any check that greps the whole README for a filename passes falsely as a row-
     existence check.

So this is a MENTION-ANYWHERE ratchet instead: a module counts as documented if its
basename appears anywhere in a small fixed set of docs that should know about it —
prose is fine, a table row is not required. The point is "never silently forgotten",
not "has a table row". A known, accepted limitation of this looser bar: a mention
inside someone ELSE's row (or another domain's same-named file, e.g. every domain
has a `model.py`) still counts — same shape as the `portal_routes.py` false-positive
above, just deliberately embraced here rather than fixed, because fixing it means
rebuilding the rejected row-coverage design.

Only subsystem dirs that ALREADY have a README.md are considered — this never
demands a README where the repo's threshold-based convention says none belongs
(see CLAUDE.md "Project Organization": READMEs are added only for dirs that are
genuine subsystems — 3+ collaborating modules, non-obvious architecture, etc).

Modes:
  (default / --report)  full report — subsystems scanned, modules considered,
                         unmentioned modules (baseline-flagged vs new)
  --check                CI gate: exit 1 on a NEW unmentioned module not in the
                         baseline (`docs/docs_coverage_baseline.json`)
  --update-baseline      re-seed the baseline from the current scan (preserves
                         existing notes; new entries get a TODO note)
  --symbols              ADVISORY ONLY, ALWAYS exits 0. A separate, unrelated-to-
                         the-ratchet drift signal: for each Component Table row
                         (`| \\`file.py\\` | ... |`), extract backticked tokens from
                         the purpose cell that look like Python identifiers and
                         check each against the names actually defined in that file
                         (ast-based: module-level classes/functions/assigned
                         constants). This catches a named symbol that doesn't exist
                         or was renamed. It is NOT wired into --check: backticked
                         tokens in prose include plenty of non-symbols (env vars,
                         SQL, states, other modules' names) and the false-positive
                         rate hasn't been measured yet.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "sibyl"
KEY_CLASSES_PATH = ROOT / "docs" / "KEY_CLASSES.md"
RULES_DIR = ROOT / ".claude" / "rules"
BASELINE_PATH = ROOT / "docs" / "docs_coverage_baseline.json"

_ROW_RE = re.compile(r"^\|\s*`([A-Za-z_][A-Za-z0-9_./-]*\.py)`\s*\|(.*)\|\s*$")
_TOKEN_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*(?:\(\))?)`")


def _read_text(p: Path) -> str:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def _subsystem_dirs() -> list[Path]:
    """Every dir under src/sibyl/ that directly contains a README.md.

    Deliberately NOT every dir under src/sibyl — a dir with no README is a dir the
    repo's own convention says doesn't need one, so it's out of scope entirely.
    """
    return sorted({p.parent for p in SRC.rglob("README.md")})


def _modules(d: Path) -> list[Path]:
    """Non-private *.py modules directly in `d` (not recursive into subdirs)."""
    return sorted(
        f for f in d.glob("*.py") if f.name != "__init__.py" and not f.name.startswith("_")
    )


def _rules_text() -> str:
    if not RULES_DIR.is_dir():
        return ""
    return "\n".join(_read_text(p) for p in sorted(RULES_DIR.glob("*.md")))


@dataclass
class ScanResult:
    n_subsystems: int
    n_modules: int
    unmentioned: list[str] = field(default_factory=list)


def _scan() -> ScanResult:
    key_classes_text = _read_text(KEY_CLASSES_PATH)
    rules_text = _rules_text()
    dirs = _subsystem_dirs()
    unmentioned: list[str] = []
    n_modules = 0
    for d in dirs:
        readme_text = _read_text(d / "README.md")
        claude_text = _read_text(d / "CLAUDE.md")
        for f in _modules(d):
            n_modules += 1
            basename = f.name
            sources = (readme_text, claude_text, key_classes_text, rules_text)
            mentioned = any(basename in text for text in sources)
            if not mentioned:
                unmentioned.append(str(f.relative_to(ROOT)))
    return ScanResult(n_subsystems=len(dirs), n_modules=n_modules, unmentioned=sorted(unmentioned))


def detect() -> list[str]:
    """Return repo-relative paths of modules mentioned nowhere in scope."""
    return _scan().unmentioned


def load_baseline() -> dict[str, dict]:
    if not BASELINE_PATH.is_file():
        return {}
    return json.loads(BASELINE_PATH.read_text())


def cmd_check() -> int:
    # Fail LOUD when there was nothing to scan. ROOT is derived from __file__,
    # so a relocated/vendored copy — or any layout change — makes every loop
    # below iterate zero times, and the gate would print its reassuring ✓ while
    # protecting nothing. A check that cannot fail is worse than no check: it
    # turns an unprotected repo into one that only LOOKS protected. Observed
    # for real during review by invoking the script from outside the repo:
    # "0 subsystem dir(s) ... 0 unmentioned", then exit 0.
    scan = _scan()
    if not scan.n_subsystems or not scan.n_modules:
        print(
            f"✗ docs-coverage audit: scanned {scan.n_subsystems} subsystem(s) / "
            f"{scan.n_modules} module(s) — nothing to check.\n\n"
            f"  This is an ERROR, not a pass: ROOT resolved to {ROOT}, which does\n"
            "  not look like the repo. Run the script from inside its checkout."
        )
        return 1
    current = set(scan.unmentioned)
    baseline = load_baseline()
    new = sorted(current - set(baseline))
    gone = sorted(set(baseline) - current)
    if new:
        print("✗ docs-coverage audit: NEW undocumented module(s) not in the baseline:\n")
        for m in new:
            print(f"    {m}")
        rel = BASELINE_PATH.relative_to(ROOT)
        print(
            "\n  Mention it somewhere in its subsystem's README.md (prose is fine — no\n"
            '  table row required; see CLAUDE.md "Project Organization": directory\n'
            "  READMEs are threshold-based, not exhaustive module indexes), or add it\n"
            f"  to {rel} with a note explaining why it's still undocumented. Helper:\n"
            "    uv run python scripts/audit_docs_coverage.py --update-baseline   (then edit note)"
        )
        return 1
    msg = "✓ docs-coverage audit: no unacknowledged undocumented modules."
    if gone:
        msg += f"  ({len(gone)} baseline entries now documented — prune them.)"
    print(msg)
    return 0


def cmd_report() -> int:
    result = _scan()
    baseline = load_baseline()
    print(
        f"Docs-coverage audit — {result.n_subsystems} subsystem dir(s) w/ README scanned, "
        f"{result.n_modules} candidate module(s), {len(result.unmentioned)} unmentioned\n"
    )
    for m in result.unmentioned:
        entry = baseline.get(m)
        flag = "" if entry is not None else "  ← NOT in baseline (would fail --check)"
        print(f"  {m}{flag}")
        if entry and entry.get("note"):
            print(f"      ⤷ {entry['note'][:110]}")
    if not result.unmentioned:
        print("  (none)")
    return 0


def cmd_update_baseline() -> int:
    current = detect()
    baseline = load_baseline()
    out: dict[str, dict] = {}
    added = 0
    todo = (
        "TODO: mention this module in its subsystem README/CLAUDE.md, docs/KEY_CLASSES.md, "
        "or a .claude/rules/*.md file — or replace this TODO with why it stays undocumented. "
        "This baseline is a shrinking backlog, not a permanent allowlist."
    )
    for m in current:
        if m in baseline:
            out[m] = baseline[m]
        else:
            out[m] = {"note": todo}
            added += 1
    BASELINE_PATH.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
    pruned = len(baseline) - (len(out) - added)
    print(f"baseline updated: {len(out)} entries (+{added} new, {pruned} pruned).")
    if added:
        print("  → classify the new TODO entries (mention the module, or write a real note) first.")
    return 0


# --- Part 2: advisory symbol-existence lint (report-only, never gated) --------


def _defined_names(p: Path) -> set[str]:
    """Module-level ClassDef/FunctionDef/AsyncFunctionDef names + assigned NAME constants."""
    try:
        tree = ast.parse(_read_text(p))
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


@dataclass
class SymbolFinding:
    file: str  # repo-relative path of the module the row is about
    token: str  # the backticked token as written (may include a trailing "()")


def _symbol_findings() -> list[SymbolFinding]:
    findings: list[SymbolFinding] = []
    for d in _subsystem_dirs():
        readme_text = _read_text(d / "README.md")
        for line in readme_text.splitlines():
            m = _ROW_RE.match(line.strip())
            if not m:
                continue
            filename, cell = m.group(1), m.group(2)
            target = d / filename
            if not target.is_file():
                continue  # row's file doesn't live in this dir — out of scope here
            defined = _defined_names(target)
            for tok in _TOKEN_RE.findall(cell):
                ident = tok[:-2] if tok.endswith("()") else tok
                if ident not in defined:
                    findings.append(SymbolFinding(file=str(target.relative_to(ROOT)), token=tok))
    return findings


def cmd_symbols() -> int:
    findings = _symbol_findings()
    print(
        "Symbol lint (ADVISORY — report-only, false-positive rate not yet measured; "
        "NOT wired into --check)\n"
    )
    if not findings:
        print("  0 findings.")
        return 0
    by_file: dict[str, list[str]] = {}
    for f in findings:
        by_file.setdefault(f.file, []).append(f.token)
    for rel, toks in sorted(by_file.items()):
        print(f"  {rel}  ({len(toks)})")
        for t in toks:
            print(f"    `{t}`")
    print(f"\n{len(findings)} total finding(s) across {len(by_file)} file(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="audit_docs_coverage", description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument(
        "--check",
        action="store_true",
        help="CI gate: fail on new unacknowledged undocumented modules.",
    )
    g.add_argument("--report", action="store_true", help="Full report (default).")
    g.add_argument("--update-baseline", action="store_true", help="Re-seed baseline from the scan.")
    g.add_argument(
        "--symbols",
        action="store_true",
        help="Advisory symbol-existence lint (report-only, always exits 0, not gated).",
    )
    args = ap.parse_args(argv)
    if args.check:
        return cmd_check()
    if args.update_baseline:
        return cmd_update_baseline()
    if args.symbols:
        return cmd_symbols()
    return cmd_report()


if __name__ == "__main__":
    raise SystemExit(main())
