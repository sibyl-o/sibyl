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

So this is a MENTION-ANYWHERE ratchet, DIRECTORY-SCOPED (panel follow-up review,
2026-07-30): a module counts as documented if EITHER —

  * its basename appears anywhere in ITS OWN directory's `README.md` or `CLAUDE.md`
    (prose is fine, a table row is not required — the point is "never silently
    forgotten", not "has a table row"); OR
  * a PATH-QUALIFIED mention — the parent directory plus the basename, e.g.
    `monitoring/incident_store.py` (also accepted with the full `src/sibyl/`
    prefix) — appears in one of the global docs (`docs/KEY_CLASSES.md`,
    `.claude/rules/*.md`).

A BARE basename mention in a global doc no longer counts. The original
mention-anywhere design let a single `model.py` mention anywhere in
`docs/KEY_CLASSES.md` "cover" all ~26 same-named files across domains, making the
gate unfalsifiable for exactly the common basenames most likely to collide. The
still-accepted looser case is a mention inside ANOTHER row's cell within the SAME
directory's own README (e.g. `alpha.py`'s row prose says "see beta.py") — that
stays mention-anywhere, not row-exact, because fixing that shape means rebuilding
the rejected row-coverage design from point 1 above.

Only subsystem dirs that ALREADY have a README.md are considered — this never
demands a README where the repo's threshold-based convention says none belongs
(see CLAUDE.md "Project Organization": READMEs are added only for dirs that are
genuine subsystems — 3+ collaborating modules, non-obvious architecture, etc).

Modes:
  (default / --report)  full report — subsystems scanned, modules considered,
                         unmentioned modules (baseline-flagged vs new)
  --check                CI gate: exit 1 on a NEW unmentioned module not in the
                         baseline (`docs/docs_coverage_baseline.json`)
  --update-baseline      SHRINK-ONLY by default: prunes baseline entries that are
                         now covered or whose file no longer exists, and REFUSES to
                         add new unmentioned modules (prints what it declined). Pass
                         --admit-new to permit additions — the real failure mode for
                         a solo operator is reflexively re-baselining on every
                         pre-push failure, which grows the backlog silently and
                         makes the gate decorative; shrink-only-by-default forces
                         growth to be a deliberate, visible act instead.
  --admit-new            Modifier for --update-baseline: allow adding newly
                         unmentioned modules to the baseline, printing each one
                         loudly as it's admitted. No effect without --update-baseline.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "sibyl"
KEY_CLASSES_PATH = ROOT / "docs" / "KEY_CLASSES.md"
RULES_DIR = ROOT / ".claude" / "rules"
BASELINE_PATH = ROOT / "docs" / "docs_coverage_baseline.json"

_ADMIT_TODO = (
    "TODO: mention this module in its own directory's README.md/CLAUDE.md, or with a "
    "path-qualified mention (e.g. `monitoring/incident_store.py`) in docs/KEY_CLASSES.md "
    "or a .claude/rules/*.md file — or replace this TODO with why it stays undocumented. "
    "This baseline is a shrinking backlog, not a permanent allowlist."
)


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
    global_text = _read_text(KEY_CLASSES_PATH) + "\n" + _rules_text()
    dirs = _subsystem_dirs()
    unmentioned: list[str] = []
    n_modules = 0
    for d in dirs:
        readme_text = _read_text(d / "README.md")
        claude_text = _read_text(d / "CLAUDE.md")
        own_text = readme_text + "\n" + claude_text
        for f in _modules(d):
            n_modules += 1
            basename = f.name
            rel_from_root = f.relative_to(ROOT).as_posix()
            rel_from_src = f.relative_to(SRC).as_posix()
            mentioned = (
                basename in own_text or rel_from_root in global_text or rel_from_src in global_text
            )
            if not mentioned:
                unmentioned.append(rel_from_root)
    return ScanResult(n_subsystems=len(dirs), n_modules=n_modules, unmentioned=sorted(unmentioned))


def detect() -> list[str]:
    """Return repo-relative paths of modules mentioned nowhere in scope."""
    return _scan().unmentioned


def load_baseline() -> dict[str, dict]:
    if not BASELINE_PATH.is_file():
        return {}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def _write_baseline(entries: dict[str, dict]) -> None:
    """Serialize sorted, one entry per line — so a diff shows exactly what grew/shrank.

    `json.dumps(..., indent=2)` would explode each entry across 3 lines, burying a
    single added/removed module inside brace noise. One line per key keeps `git diff`
    on the baseline file legible (and growth visually obvious, which is the point).

    ``ensure_ascii=False`` because every note contains an em-dash: the default would
    write ``\\u2014``, so the first run after this writer landed would escape every
    note in the file on top of the pending one-time reformat. The file is UTF-8 and
    ``load_baseline`` reads it as UTF-8, so escaping buys nothing and costs
    legibility in exactly the diff this function exists to keep legible.
    """
    items = sorted(entries.items())
    lines = ["{"]
    for i, (k, v) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        lines.append(
            f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}{comma}"
        )
    lines.append("}")
    # encoding/newline pinned, not defaulted: `ensure_ascii=False` above is what
    # makes this matter. While the file was pure ASCII the platform default was
    # unreachable; writing real UTF-8 activates it. Unpinned, a cp1252 host writes
    # byte 0x97 for the em-dash (invalid UTF-8, so `load_baseline` raises on the
    # next host) and `newline=None` translates \n to \r\n, which reformats all 271
    # lines on the next run from a different OS — the exact churn this writer exists
    # to prevent, arriving via line endings instead of escapes.
    BASELINE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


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
            "  READMEs are threshold-based, not exhaustive module indexes) — a bare\n"
            "  basename mention only counts there; a global doc mention (KEY_CLASSES.md\n"
            "  / .claude/rules/*.md) must be path-qualified, e.g. `monitoring/foo.py` —\n"
            f"  or add it to {rel} with a note explaining why it's still undocumented.\n"
            "  Helper:\n"
            "    uv run python scripts/audit_docs_coverage.py --update-baseline --admit-new"
        )
        return 1
    msg = "✓ docs-coverage audit: no unacknowledged undocumented modules."
    if gone:
        msg += (
            f"  ({len(gone)} baseline entries are now documented — run "
            "`just audit-docs --update-baseline` to shrink.)"
        )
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


def cmd_update_baseline(*, admit_new: bool) -> int:
    """Shrink-only by default: prune covered/gone entries, refuse new additions.

    `--admit-new` is the deliberate escape hatch. Without it, every declined
    addition is printed so the operator knows exactly what to go document (or
    re-run with --admit-new for).
    """
    current = set(detect())
    baseline = load_baseline()

    kept: dict[str, dict] = {}
    pruned: list[str] = []
    for path, entry in baseline.items():
        if path in current:
            kept[path] = entry
        else:
            pruned.append(path)

    new = sorted(current - set(baseline))
    admitted: list[str] = []
    declined: list[str] = []
    if admit_new:
        for m in new:
            kept[m] = {"note": _ADMIT_TODO}
            admitted.append(m)
    else:
        declined = new

    _write_baseline(kept)

    print(
        f"baseline updated: {len(kept)} entries "
        f"(pruned {len(pruned)}, admitted {len(admitted)}, declined {len(declined)})."
    )
    for p in sorted(pruned):
        print(f"  pruned (now covered or file gone): {p}")
    if admitted:
        print(f"\n{len(admitted)} new module(s) ADMITTED to the baseline:")
        for m in admitted:
            print(f"  + {m}")
    if declined:
        print(
            f"\n{len(declined)} new undocumented module(s) DECLINED "
            "(--update-baseline is shrink-only by default):"
        )
        for m in declined:
            print(f"  ✗ {m}")
        print(
            "\n  Document them (own directory's README.md/CLAUDE.md, or a path-qualified\n"
            "  mention in docs/KEY_CLASSES.md / .claude/rules/*.md), or admit them\n"
            "  deliberately:\n"
            "    uv run python scripts/audit_docs_coverage.py --update-baseline --admit-new"
        )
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
    g.add_argument(
        "--update-baseline",
        action="store_true",
        help="Prune baseline entries now covered or gone (shrink-only; see --admit-new).",
    )
    ap.add_argument(
        "--admit-new",
        action="store_true",
        help="With --update-baseline: also admit newly unmentioned modules (printed loudly).",
    )
    args = ap.parse_args(argv)
    if args.check:
        return cmd_check()
    if args.update_baseline:
        return cmd_update_baseline(admit_new=args.admit_new)
    return cmd_report()


if __name__ == "__main__":
    raise SystemExit(main())
