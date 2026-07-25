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


def _table(rows: list[tuple[str, str, str]]) -> str:
    lines = ["| File | Edge | Specialist package |", "|------|------|--------------------|"]
    for name, edge, pkg in rows:
        lines.append(f"| `{name}.R` | {edge} | {pkg} |")
    return "\n".join(lines)


def render_roster_block(roster: dict[str, RosterRow]) -> str:
    retired = _retired_names()
    active_by_theme: dict[str, list[tuple[str, str, str]]] = {}
    retired_rows: list[tuple[str, str, str]] = []

    for name, row in sorted(roster.items()):
        entry = (name, row.edge or "*(undocumented)*", row.pkg or "*(undocumented)*")
        if name in retired:
            retired_rows.append(entry)
        else:
            active_by_theme.setdefault(row.theme, []).append(entry)

    n_scoring = sum(
        1 for name, row in roster.items() if name not in retired and row.kind == "strategy"
    )
    n_null = sum(1 for name, row in roster.items() if name not in retired and row.kind == "null")
    n_retired = len(retired_rows)

    parts = [
        f"**Roster census:** {n_scoring} scoring + {n_null} frozen-null "
        f"= {n_scoring + n_null} discoverable · {n_retired} retired.\n",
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
    if BEGIN_MARKER not in readme_text or END_MARKER not in readme_text:
        raise SystemExit(
            f"sync_rstrat_roster: markers not found in {README_PATH} "
            f"(expected {BEGIN_MARKER!r} ... {END_MARKER!r})"
        )
    before, rest = readme_text.split(BEGIN_MARKER, 1)
    _, after = rest.split(END_MARKER, 1)
    block = render_roster_block(roster)
    return f"{before}{BEGIN_MARKER}\n\n{block}\n{END_MARKER}{after}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="exit 1 if README has drifted")
    group.add_argument("--apply", action="store_true", help="rewrite README.md in place")
    args = parser.parse_args()

    roster = _load_roster_rows()
    current = README_PATH.read_text()
    updated = rewrite_readme(current, roster)

    if args.apply:
        README_PATH.write_text(updated)
        print(f"sync_rstrat_roster: wrote {README_PATH}")
        return 0

    if updated == current:
        return 0
    print("sync_rstrat_roster: roster table drift detected in r_strategies/README.md")
    print("run `scripts/sync_rstrat_roster.py --apply` (or `just rstrat-roster-fix`)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
