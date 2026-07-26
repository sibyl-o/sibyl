#!/usr/bin/env python3
"""Regenerate r_strategies/README.md's sleeve-roster tables from roster.toml.

`r_strategies/roster.toml` is already the runtime sidecar loaded by
`sibyl.research.rstrat_roster` at scoring time; this script is the
doc-generation half of the same file (the `edge`/`pkg` fields exist purely
for this purpose). It rewrites the block between the
``<!-- BEGIN GENERATED ROSTER -->``/``<!-- END GENERATED ROSTER -->`` marker
comments in README.md with theme-grouped ``| File | Edge | Specialist
package |`` tables, keeping retired sleeves in their own trailing section.

Single source of truth: edit `roster.toml`, then run
``scripts/sync_rstrat_roster.py --apply`` (or ``just rstrat-roster-fix``) —
never hand-edit the generated block. `CONTRACT.md`'s per-wave tables stay
separately hand-maintained (a different axis: shipping history, not theme;
those change only when a new wave ships).

Usage:
    scripts/sync_rstrat_roster.py --check   # exit 1 if README has drifted
    scripts/sync_rstrat_roster.py --apply   # rewrite README.md in place
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.research.rstrat_roster import RosterRow

REPO_ROOT = Path(__file__).resolve().parent.parent
ROSTER_PATH = REPO_ROOT / "r_strategies" / "roster.toml"
RETIRED_DIR = REPO_ROOT / "r_strategies" / "retired"
README_PATH = REPO_ROOT / "r_strategies" / "README.md"

BEGIN_MARKER = "<!-- BEGIN GENERATED ROSTER (scripts/sync_rstrat_roster.py) -->"
END_MARKER = "<!-- END GENERATED ROSTER -->"

# Fixed, deliberate section order — "timing" themes (long_only book) first,
# "relative-value" themes (neutral book) next, nulls last. NOT alphabetical
# and NOT wave/ship-date order (that axis stays in CONTRACT.md).
THEME_ORDER = [
    ("trend", "Trend"),
    ("regime", "Regime / Change-Point"),
    ("vol", "Volatility"),
    ("forecast", "Forecast / Nonlinear"),
    ("pairs", "Pairs / Cointegration"),
    ("xsec", "Cross-Sectional Stat-Arb"),
    ("meanrev", "Mean-Reversion"),
    ("null", "Frozen Nulls (non-promotable benchmarks)"),
]


def _load_roster_rows() -> dict[str, RosterRow]:
    # Imported lazily so this script has no hard dependency on the package
    # being installed in every environment that just wants --check.
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from sibyl.research.rstrat_roster import load_roster

    return load_roster(ROSTER_PATH)


def _retired_names() -> set[str]:
    if not RETIRED_DIR.is_dir():
        return set()
    return {p.stem for p in RETIRED_DIR.glob("*.R")}


_KIND_LABELS = [("strategy", "scoring"), ("null", "frozen-null"), ("meta", "meta")]


def _cell(text: str) -> str:
    """Escape a markdown table cell — a literal `|` shifts columns, a
    literal newline splits the row. Backslash first so escaping doesn't
    double up on itself."""
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _table(rows: list[tuple[str, str, str]]) -> str:
    lines = ["| File | Edge | Specialist package |", "|------|------|--------------------|"]
    for name, edge, pkg in rows:
        lines.append(f"| `{_cell(name)}.R` | {_cell(edge)} | {_cell(pkg)} |")
    return "\n".join(lines)


def render_roster_block(roster: dict[str, RosterRow]) -> str:
    retired = _retired_names()
    active_by_theme: dict[str, list[tuple[str, str, str]]] = {}
    retired_rows: list[tuple[str, str, str]] = []
    active_kinds: dict[str, int] = {}

    for name, row in sorted(roster.items()):
        entry = (name, row.edge or "*(undocumented)*", row.pkg or "*(undocumented)*")
        if name in retired:
            retired_rows.append(entry)
        else:
            active_by_theme.setdefault(row.theme, []).append(entry)
            active_kinds[row.kind] = active_kinds.get(row.kind, 0) + 1

    known_themes = {theme_key for theme_key, _ in THEME_ORDER}
    orphan_themes = sorted(set(active_by_theme) - known_themes)
    if orphan_themes:
        orphan_sleeves = sorted(n for th in orphan_themes for n, _, _ in active_by_theme[th])
        raise SystemExit(
            f"sync_rstrat_roster: theme(s) {orphan_themes} not in THEME_ORDER "
            f"(sleeves: {orphan_sleeves}) — add a section to THEME_ORDER or fix "
            f"roster.toml's theme field"
        )

    n_active = sum(active_kinds.values())
    n_retired = len(retired_rows)
    census_parts = [f"{active_kinds[k]} {label}" for k, label in _KIND_LABELS if k in active_kinds]

    parts = [
        f"**Roster census:** {' + '.join(census_parts)} "
        f"= {n_active} discoverable · {n_retired} retired.\n",
    ]
    for theme_key, heading in THEME_ORDER:
        rows = active_by_theme.get(theme_key)
        if not rows:
            continue
        parts.append(f"### {heading}\n\n{_table(rows)}\n")
    if retired_rows:
        parts.append(
            "### Retired\n\n"
            "Culled via `scripts/retire_r_strategy.py` (evidence bar: 8 consecutive "
            "scored rounds with PSR < 0.30); moved to `r_strategies/retired/`, no "
            "longer discovered or scored.\n\n" + _table(retired_rows) + "\n"
        )
    return "\n".join(parts).rstrip() + "\n"


def rewrite_readme(readme_text: str, roster: dict[str, RosterRow]) -> str:
    begin_at = readme_text.find(BEGIN_MARKER)
    end_at = readme_text.find(END_MARKER)
    malformed = (
        begin_at < 0
        or end_at < 0
        or end_at < begin_at
        or readme_text.count(BEGIN_MARKER) != 1
        or readme_text.count(END_MARKER) != 1
    )
    if malformed:
        raise SystemExit(
            f"sync_rstrat_roster: markers missing, duplicated, or out of order in "
            f"{README_PATH} (expected exactly one {BEGIN_MARKER!r} ... {END_MARKER!r})"
        )
    before = readme_text[:begin_at]
    after = readme_text[end_at + len(END_MARKER) :]
    block = render_roster_block(roster)
    return f"{before}{BEGIN_MARKER}\n\n{block}\n{END_MARKER}{after}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="exit 1 if README has drifted")
    group.add_argument("--apply", action="store_true", help="rewrite README.md in place")
    args = parser.parse_args()

    roster = _load_roster_rows()
    if not roster:
        raise SystemExit(f"sync_rstrat_roster: {ROSTER_PATH} missing or empty — refusing to render")
    current = README_PATH.read_text(encoding="utf-8")
    updated = rewrite_readme(current, roster)

    if args.apply:
        README_PATH.write_text(updated, encoding="utf-8")
        print(f"sync_rstrat_roster: wrote {README_PATH}")
        return 0

    if updated == current:
        return 0
    print("sync_rstrat_roster: roster table drift detected in r_strategies/README.md")
    print("run `scripts/sync_rstrat_roster.py --apply` (or `just rstrat-roster-fix`)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
