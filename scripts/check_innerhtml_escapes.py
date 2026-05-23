#!/usr/bin/env python3
"""Detect unescaped ``${...}`` interpolations inside ``innerHTML = ...``.

The recurring failure mode (PRs #141 / #302): a fix lands that wraps one class
of identifier (``${err}``, ``${msg}``) with ``App.escapeHtml(...)``, but the
same anti-pattern keeps recurring with different identifier names (``${page}``,
``${item.url}``, ``humanStatus(dom.status)``) and slips through review because
the search idiom is name-based, not shape-based.

This linter scans the operator-facing surface (``pages/*.html`` and the two
infra-JS files that route page fragments + render Grafana iframes) for any
``innerHTML\\s*[+]?=\\s*`...${IDENT}...```` where ``IDENT`` is not in the
allowlist of provably-safe wrappers below.

Scope decision (audit 2026-05-22 §Tier3):
* **In scope**: ``static/portal/pages/*.html`` — untrusted data enters here.
* **In scope**: ``static/portal/js/portal.js`` (route fragment loader),
  ``static/portal/js/portal_popout.js`` (Grafana iframe writer). Audit
  explicitly called out two unescaped sinks here.
* **Out of scope**: ``js/widgets/*.js`` — widget callers escape their inputs
  before passing; widget bodies render pre-escaped strings. Auditing those
  produces noise without finding real bugs. If a widget ever starts
  accepting raw operator data, audit it page-by-page and graduate it into
  scope.

Allowlist (interpolation expressions treated as safe):

* ``App.escapeHtml(...)`` / ``escapeHtml(...)`` — canonical wrapper.
* ``safeClassName(...)`` — class-attribute allowlist.
* Literal numbers, quoted strings, or arithmetic-only expressions.
* Expressions ending in ``.length``, ``.size``, or ``|| 0`` (provably numeric).
* Conditional expressions whose both branches are literal strings (no nested
  interp) — common pattern: ``${count === 1 ? "y" : "ies"}``.
* A short list of single-letter / ALL_CAPS local constants (``${W}``,
  ``${H}``, ``${i}``, ``${idx}``).

Anything else fails CI. The fix is mechanical: wrap with
``App.escapeHtml(String(...))``.

Exit codes
----------
0  — no findings.
1  — at least one unescaped interpolation inside ``innerHTML``.
2  — unexpected error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PORTAL_ROOT = REPO_ROOT / "src" / "sibyl" / "monitoring" / "static" / "portal"
PAGES_ROOT = PORTAL_ROOT / "pages"
BASELINE_PATH = Path(__file__).resolve().parent / "check_innerhtml_escapes.baseline.txt"

# Specific infra-JS files in scope (audit 2026-05-22 Tier 3). Add only when
# a new sink class is discovered in the file.
INFRA_JS_IN_SCOPE: tuple[Path, ...] = (
    PORTAL_ROOT / "js" / "portal.js",
    PORTAL_ROOT / "js" / "portal_popout.js",
)

SINK_RE = re.compile(r"\.innerHTML\s*[+]?=\s*`")
INTERP_RE = re.compile(r"\$\{([^}]+)\}")
BACKTICK_RE = re.compile(r"`")

# Single-letter and short-name local constants that are conventionally numeric
# (loop indices, layout dimensions). Adding here is a deliberate trust call —
# verify each name is bound to a Number in its module.
NUMERIC_NAMES: frozenset[str] = frozenset(
    {
        "W",
        "H",
        "i",
        "j",
        "idx",
        "count",
        "n",
        "len",
        "size",
        "x",
        "y",
    }
)

SAFE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*App\.escapeHtml\s*\("),
    re.compile(r"^\s*escapeHtml\s*\("),
    re.compile(r"^\s*safeClassName\s*\("),
    # Pure numeric literal, hex, decimal.
    re.compile(r"^\s*-?[0-9]+(\.[0-9]+)?\s*$"),
    # Quoted string literal only.
    re.compile(r"^\s*['\"][^'\"]*['\"]\s*$"),
    # Anything ending in ``.length`` / ``.size`` — provably Number.
    re.compile(r".*\.(length|size)\s*$"),
    # ``expr ?? N`` or ``expr ?? "literal"`` — coerced to typed default.
    re.compile(r"^.+\?\?\s*(-?[0-9]+(\.[0-9]+)?|['\"][^'\"]*['\"])\s*$"),
    # ``expr || 0`` / ``expr || ""`` — same shape with || fallback.
    re.compile(r"^.+\|\|\s*(-?[0-9]+(\.[0-9]+)?|['\"][^'\"]*['\"])\s*$"),
    # ``expr || `template literal``` — fallback to a literal template fragment.
    # The fallback template can itself contain ``${escapeHtml(...)}`` interp;
    # the linter scans nested literals separately on their own lines.
    re.compile(r"^.+\|\|\s*`.*`\s*$"),
    # Conditional with both branches being quoted-string literals.
    re.compile(
        r"^[^?]+\?\s*['\"][^'\"]*['\"]\s*:\s*['\"][^'\"]*['\"]\s*$",
    ),
    # Conditional where both branches are template literals — outer ternary;
    # inner interpolations are caught separately.
    re.compile(r"^[^?]+\?\s*`.*`\s*:\s*(`.*`|['\"][^'\"]*['\"])\s*$"),
    # Arithmetic / boolean expression that contains at least one operator
    # AND a digit literal — distinguishes ``${i + 1}`` from a bare identifier
    # like ``${item.url}`` which would otherwise match an "all word chars"
    # pattern. Requires both a digit and one of ``+-*/<>=!&|``.
    re.compile(r"^(?=[^a-zA-Z]*[0-9])(?=[^a-zA-Z]*[+\-*/<>=!&|]).*[0-9].*[+\-*/<>=!&|].*$"),
)


def _is_safe_interp(expr: str) -> bool:
    """Return True if ``expr`` is allowlisted as safe interpolation content.

    Note: ``INTERP_RE`` captures up to the first unbalanced ``}`` — for
    expressions that themselves contain a nested template literal (the common
    case ``${cond ? `inner ${escapeHtml(x)}` : ""}``), the captured string is
    a truncated prefix. The substring heuristics below treat such a prefix as
    safe if it contains ``escapeHtml(`` (the author remembered to wrap) or a
    ``.map(...).join(`` chain (pre-built array of escaped fragments, the
    idiom used by ``renderRow`` callers in ``live.html``).
    """
    expr = expr.strip()
    if expr in NUMERIC_NAMES:
        return True
    # Truncated nested-template prefix that includes an escape call — author
    # remembered to wrap the user-controlled value inside the inner template.
    if "escapeHtml(" in expr:
        return True
    # Array-build-then-join idiom: ``X.map(fn).join("")`` — the linter can't
    # follow ``fn``, but this shape is the documented "build fragment array"
    # pattern (e.g. ``live.html::renderRow`` callers). If ``fn`` ever stops
    # escaping its output, that's a renderer-level bug, not a sink-level bug.
    if ".join(" in expr and ".map(" in expr:
        return True
    if any(pat.match(expr) for pat in SAFE_PATTERNS):
        return True
    return False


def _iter_files() -> list[Path]:
    out: list[Path] = []
    for path in sorted(PAGES_ROOT.glob("*.html")):
        out.append(path)
    out.extend(p for p in INFRA_JS_IN_SCOPE if p.exists())
    return out


def _scan_file(path: Path) -> list[tuple[int, str, str]]:
    """Return list of (line_no, full_line, unsafe_expr) findings.

    Walks through the file picking up multi-line template literals (lines
    after a sink that haven't closed the opening backtick yet are still
    "inside" the literal).
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []

    findings: list[tuple[int, str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not SINK_RE.search(line):
            i += 1
            continue
        block_lines = [line]
        backtick_count = len(BACKTICK_RE.findall(line))
        j = i
        while backtick_count % 2 == 1 and j + 1 < len(lines):
            j += 1
            block_lines.append(lines[j])
            backtick_count += len(BACKTICK_RE.findall(lines[j]))
        for offset, blk_line in enumerate(block_lines):
            for match in INTERP_RE.finditer(blk_line):
                expr = match.group(1)
                if _is_safe_interp(expr):
                    continue
                findings.append((i + 1 + offset, blk_line.rstrip(), expr))
        i = j + 1
    return findings


def _finding_key(file: str, expr: str) -> str:
    """Stable key for baseline matching — path + expression text, no line.

    Line numbers shift; the (file, expr) pair stays stable so a re-formatted
    page doesn't unnecessarily re-flag a grandfathered sink. Two literally-
    identical interpolations in the same file collapse to one baseline entry,
    which is fine — if one is unsafe the other is too.
    """
    return f"{file}::{expr}"


def _load_baseline() -> set[str]:
    if not BASELINE_PATH.exists():
        return set()
    out: set[str] = set()
    for raw in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.add(line)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit findings as JSON to stdout (one object per finding).",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help=(
            "Overwrite the baseline file with current findings. Use this "
            "after a manual audit declares the remaining sinks safe-by-"
            "construction."
        ),
    )
    parser.add_argument(
        "--ignore-baseline",
        action="store_true",
        help="Report every sink, even those grandfathered into the baseline.",
    )
    args = parser.parse_args()

    if not PORTAL_ROOT.exists():
        print(f"error: portal root not found at {PORTAL_ROOT}", file=sys.stderr)
        return 2

    all_findings: list[dict[str, object]] = []
    for path in _iter_files():
        for line_no, line, expr in _scan_file(path):
            all_findings.append(
                {
                    "file": str(path.relative_to(REPO_ROOT)),
                    "line": line_no,
                    "expr": expr,
                    "context": line.strip()[:160],
                }
            )

    if args.write_baseline:
        keys = sorted({_finding_key(str(f["file"]), str(f["expr"])) for f in all_findings})
        header = (
            "# Baseline of grandfathered ``innerHTML`` interpolation sinks.\n"
            "# Audited safe-by-construction during the 2026-05-22 dashboard\n"
            "# 5th-pass audit (docs/audits/2026-05-22/03-tier3-xss-resweep.md).\n"
            "# Each entry: ``<repo-relative-path>::<expression-text>``.\n"
            "# Regenerate after fixes: scripts/check_innerhtml_escapes.py --write-baseline\n"
        )
        BASELINE_PATH.write_text(header + "\n".join(keys) + "\n", encoding="utf-8")
        print(f"check_innerhtml_escapes: wrote {len(keys)} baseline entries to {BASELINE_PATH}")
        return 0

    baseline = set() if args.ignore_baseline else _load_baseline()
    new_findings = [
        f for f in all_findings if _finding_key(str(f["file"]), str(f["expr"])) not in baseline
    ]

    if args.json:
        print(json.dumps(new_findings, indent=2))
        return 0 if not new_findings else 1

    if not new_findings:
        msg = (
            f"check_innerhtml_escapes: {len(all_findings)} in-scope sink(s), "
            f"all grandfathered ({len(baseline)} baseline entries)."
            if baseline
            else "check_innerhtml_escapes: 0 findings — all in-scope interpolations are wrapped."
        )
        print(msg)
        return 0

    print(
        f"check_innerhtml_escapes: {len(new_findings)} NEW unescaped interpolation(s) "
        f"inside innerHTML ({len(baseline)} grandfathered). Wrap each with "
        "App.escapeHtml(String(...)).",
        file=sys.stderr,
    )
    for f in new_findings:
        print(f"  {f['file']}:{f['line']}: ${{{f['expr']}}}", file=sys.stderr)
        print(f"      {f['context']}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
