"""No promotion path may carry v7's invalidated metrics as a hardcoded fallback.

ADR-028 named this the third sighting of the ADR-024 anti-pattern. While fixing it I
found a FOURTH: `scripts/retrain_equities_taskflow.sh` carried `default=0.139` (plus
`1.05` for IR and `0.89` for hit rate), the same pre-rebaseline numbers, in a second
script reading the same metadata file. Fixing only the one I had been looking at
would have left the invalidated bar governing a live path while the ADR announced it
retired.

Four sightings is not a run of bad luck, it is a missing check. This is the check.

WHAT IT FORBIDS: the pre-rebaseline v7 constants appearing as a DEFAULT or FALLBACK in
executable code — `or 0.139`, `default=0.139`, `get(..., 0.139)`. A metric that cannot
be read is a missing measurement, and substituting a literal for it re-creates a bar
that no rebaseline can reach, because it lives in code rather than in metadata.

WHAT IT ALLOWS: naming the numbers in comments, docstrings, ADRs, and test fixtures.
Recording why a fix exists is the opposite of the defect. Three tests in this PR were
first written as bare substring checks and went red against the comments explaining
their own fixes — so this one matches the *fallback syntax*, not the digits.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]

#: v7's pre-rebaseline metrics. Every one was minted on per-ticker phase-sampled
#: pseudo-cross-sections and invalidated by ADR-028.
_INVALIDATED = ("0.139", "0.139116", "1.0559", "0.8986", "1.05", "0.89")

#: Unambiguously v7's. `1.05` and `0.89` are deliberately absent: the taskflow gate
#: uses `ic >= 1.05` as a legitimate RATIO THRESHOLD, which is a different quantity
#: that happens to share a value. Forbidding the digits outright would have flagged a
#: correct line — the reason this is two patterns instead of one.
_V7_SPECIFIC = ("0.139", "0.139116", "1.0559", "0.8986")

#: The shapes that make a literal into a BAR rather than a mention:
#:   `or 0.139`            — the weekly script's original
#:   `default=0.139`       — the taskflow script's original
#:   `get("rank_ic", 0.139)` / `, 0.139)` as a positional fallback
_FALLBACK = re.compile(
    r"(?:\bor\s+|default\s*=\s*|,\s*)(" + "|".join(re.escape(v) for v in _INVALIDATED) + r")\b"
)

#: A bare assignment of a v7-specific constant. Added because a mutation planting
#: `PROD_IC_FALLBACK=0.139` SURVIVED the fallback pattern above — the test's name
#: claimed more than its regex delivered, and a guard that under-covers its own title
#: is the kind of false comfort this whole PR is about.
_BARE_ASSIGN = re.compile(r"=\s*(" + "|".join(re.escape(v) for v in _V7_SPECIFIC) + r")\b")


def _executable_lines(path: Path) -> list[tuple[int, str]]:
    """Lines that can actually EXECUTE — comments and string literals excluded.

    Comment-stripping alone is not enough for Python. Written that way first, this
    test went red against `equities_gate.py`'s own module docstring, which quotes the
    `or 0.139` line it exists to explain. That is the fifth time in this PR a check
    forbade a MENTION instead of a USE, so for `.py` the exclusion is done with the
    AST: every string-constant span is blanked, which removes docstrings without a
    regex that has to guess where one ends.

    Shell has no equivalent, and `.sh` heredocs here contain real Python, so those
    stay line-based. That is the safe direction: a false positive costs one comment
    move, a false negative costs another four-month fictional bar.
    """
    text = path.read_text(errors="ignore")
    lines = text.splitlines()
    blanked: set[int] = set()
    if path.suffix == ".py":
        import ast

        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                blanked.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))

    out = []
    for i, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if not stripped or stripped.startswith(("#", "//", "--")) or i in blanked:
            continue
        out.append((i, line))
    return out


def _promotion_surface() -> list[Path]:
    """Every script and module that can decide an equities promotion.

    THE DOCSTRING WAS TRUE AND THE GLOB WAS NOT. This listed only
    ``scripts/retrain_equities*.sh`` and ``src/sibyl/autopilot/*.py`` while
    claiming completeness, so ``research/tournament.py`` — which decides
    equities promotion at ``is_auto_promotable`` and deactivates challengers at
    ``prune_underperformers`` — sat outside a sweep that says it covers
    everything. ``_BARE_ASSIGN`` matches ``baseline_ic: float = 0.139``
    perfectly; only the glob spared it, for four weeks after ADR-028.

    A name that asserts completeness has to be checked against the thing it
    claims to enumerate, which is what ``test_the_surface_covers_every_decider``
    below now does.
    """
    paths = sorted(_REPO.glob("scripts/retrain_equities*.sh"))
    paths += sorted((_REPO / "src/sibyl/autopilot").glob("*.py"))
    # A glob, not two filenames: the completeness test below found
    # `strategy_tournament.py` on its first run, and naming files one at a time
    # rebuilds the gap this is closing.
    paths += sorted((_REPO / "src/sibyl/research").glob("*tournament*.py"))
    # Found by the completeness test once it learned to see ATTRIBUTE reads.
    # Both consume `tournament.baseline_ic` directly to gate a decision —
    # `stacker_gate` admits cohort members, `research_cli` runs promotion Gate 2
    # — and both were stranded by the `float | None` widening, caught only by
    # CI's full-repo typecheck.
    paths += [
        _REPO / "src/sibyl/domains/crypto/stacker_gate.py",
        _REPO / "src/sibyl/cli/research_cli.py",
    ]
    return [p for p in paths if p.is_file()]


def test_the_surface_covers_every_decider():
    """The glob must not silently fall behind the docstring's claim.

    Anything that compares a challenger metric against a bar decides a
    promotion. Rather than trusting the hand-maintained glob, look for the
    deciding constructs and assert each file containing one is swept. This is
    the check whose absence let ``tournament.py`` carry the retired bar.
    """
    swept = {p.resolve() for p in _promotion_surface()}
    deciders = []
    for path in (_REPO / "src/sibyl").rglob("*.py"):
        if "test" in path.parts:
            continue
        text = path.read_text(errors="ignore")
        # ATTRIBUTE READS COUNT. The first version keyed on the METHOD name
        # `_baseline_reference_ic`, which is precisely the heuristic that missed
        # `crypto/stacker_gate.py` and `cli/research_cli.py` — both read the
        # plain attribute `tournament.baseline_ic`, and both then failed CI's
        # full-repo typecheck. A test written to catch a class of miss must not
        # reproduce the miss.
        if ".baseline_ic" in text or (
            "baseline_ic" in text and ("_baseline_reference_ic" in text or "prune" in text)
        ):
            deciders.append(path)
    missing = sorted(str(p.relative_to(_REPO)) for p in deciders if p.resolve() not in swept)
    assert not missing, (
        "these modules decide against an equities-style bar but are not in "
        f"_promotion_surface(): {missing}"
    )


def test_the_sweep_covers_the_known_offenders():
    """Guard the guard: if the globs stop matching, this file passes vacuously and
    says nothing. Both historical offenders must be in scope by name."""
    names = {p.name for p in _promotion_surface()}
    for required in (
        "retrain_equities_weekly.sh",
        "retrain_equities_taskflow.sh",
        "equities_gate.py",
    ):
        assert required in names, f"{required} dropped out of the sweep — scope has rotted"


@pytest.mark.parametrize("path", _promotion_surface(), ids=lambda p: p.name)
def test_no_promotion_path_hardcodes_an_invalidated_v7_metric(path: Path):
    offenders = [
        f"{path.relative_to(_REPO)}:{n}: {line.strip()}"
        for n, line in _executable_lines(path)
        if _FALLBACK.search(line) or _BARE_ASSIGN.search(line)
    ]
    assert not offenders, (
        "a promotion path falls back to one of v7's INVALIDATED pre-rebaseline "
        "metrics. Those were measured on ~115-name pseudo-cross-sections against a "
        "439-name universe (ADR-028); a literal here cannot be rebaselined and "
        "re-creates a bar nothing can clear. Read the value from metadata and fail "
        "closed when it is absent.\n  " + "\n  ".join(offenders)
    )
