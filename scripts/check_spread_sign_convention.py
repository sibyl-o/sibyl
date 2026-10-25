#!/usr/bin/env python3
"""Fail when NFL code grades nflverse spreads with the sportsbook cover rule.

``games.spread_close`` is nflverse ``spread_line``: the expected HOME margin, positive
when home is favored (2018_01_BUF_BAL = 7.5, Baltimore -7.5). Home covers when
``margin - spread_close > 0``; the model edge is ``predicted_margin - spread_close``
(``src/sibyl/domains/nfl/spread_convention.py`` holds both). The sportsbook rule adds
the line instead, because a book quotes the favorite negative. Applied to nflverse
numbers it grades every favorite as if it had received the points, and
``domains/nfl/backtest.py`` did exactly that until 2026-10-25, in three places:

    self.predicted_spread + self.spread_close   (cover probability)
    self.actual_spread + self.spread_close > 0  (cover)
    p.predicted_spread - (-p.spread_close)      ("CLV")

On Game Outcome v2's 2025 regular season that rule graded 201 of 272 games correct
against the spread (73.9%); the nflverse rule grades the same predictions 131-140-1
(48.3%). nfl-analytics re-derived the same rule three times before it put one helper,
one pinned test and one commit hook in place, and the hook here is the port of that
hook: its alternatives are rules R1a, R3, R3b, R4, R5 and R6 below. Its operands are named
margin/score/diff/actual, and Sibyl calls a margin ``predicted_spread`` or
``actual_spread``, so the other five rules cover Sibyl's spellings: R1b, R2 and R7 are the
shapes Sibyl's code shipped, and R1c and R3c the same rule with its operands reversed or
written as a comparison (``self.spread_close + self.predicted_spread``,
``self.actual_spread > -self.spread_close``), which the 2026-10-25 review found passing.

WHAT IS SCANNED. NFL code only, by path: ``src/sibyl/domains/nfl/``,
``src/sibyl/domains/nfl_props/``, ``src/sibyl/trading/_legacy_parsing.py``, and every
``.py``/``.R``/``.sql`` file under ``scripts/``, ``tests/``, ``src/`` and ``migrations/``
whose repo-relative path has ``nfl`` at the start of a word (``(^|[/_.-])nfl``:
``ci_seed_nfl_minimal.R`` and ``hunt_nfl_props.py`` are in, ``inflation.py`` and
``conflict`` are out). Other domains say "spread" for a bid-ask spread
(``vpin + spread_blow`` in the flash-crash tests), so a repo-wide scan would cry wolf, and
a lint that cries wolf gets deleted.

THE ESCAPE. A line that must say the wrong thing on purpose (a test that computes the
old rule as a counterfactual, a docstring quoting it, or code whose line is genuinely
in book notation) carries ``sign-ok: <reason>`` on that line. The reason is the point:
it makes the assumption visible where the arithmetic is.

WHAT IS HONESTLY OUT OF REACH. Data flow. A line passed through a variable named
``x`` and added three calls later is invisible, and so are a negated line handed to a
helper (``home_covered(m, -spread_close)``), a negation inside an ingest
(``spread_close = -as.numeric(spread_line)``) and a sign flipped inside SQL built by
concatenation. Matching is one physical line at a time, so an expression the formatter
splits (``p.actual_spread`` on one line, ``+ p.spread_close`` on the next) is out of
reach too. This lint stops the spellings that have shipped and their reversed and
comparison forms. What it misses is caught, if at all, by checks on the numbers. A
negation inside an ingest changes the data, so the backtest refuses to grade the season
(its lines disagree with the moneyline favorite), and the integration test runs the same
check on the season the CI seed writes. A negated line handed to a helper leaves the data
alone: only a pinned real-game test of the code that does it catches it
(``tests/unit/domains/nfl/test_backtest.py`` for the backtest's grading,
``test_spread_convention.py`` for the helpers). In NFL code without such a test, nothing
does.

AWAY-SIDE NAMES. The away side covers when ``away_margin > -spread_close``, so the same
shapes are correct for an away margin. A word is away-named when it STARTS with ``away``,
``actual_away``, ``pred_away`` or ``predicted_away`` (``away_margin``,
``actual_away_margin``, ``predicted_away``). R1c and R3c's first alternative test only
the margin word itself and skip it when it is away-named: ``spread_close +
self.away_margin`` and ``away_actual_margin > -spread_close`` pass, while
``spread_close + pred_home_margin[away_idx]``, ``pred_home_minus_away`` and
``pred_home_minus_pred_away`` are still checked. So is a correct away line whose margin
word only contains an away word or belongs to an away object (``model_pred_away >
-spread_close``, ``spread_close + game.away.margin``); such a line needs ``sign-ok``.
R3c's second alternative (``-spread_close < x``) is broader: it skips the right operand
when any word in its run of name, ``.``, ``$``, bracket, quote and ``(`` characters is
away-named, so a call's first argument or a subscript's first item counts and
``-spread_close < model.predict_home_margin(away_df)`` passes. A comma, a space or an
operator ends that run: ``-spread_close < pred_home_margin*away_weight`` is checked.

FALSE POSITIVES. Some correct nflverse lines are flagged anyway; the ones known are listed,
with the rule that flags each, in the self-test's ``KNOWN_FALSE_POSITIVES``. R1b and R1c
flag a line plus a total or an edge: R1b the home mean
``(predicted_total + spread_close) / 2``, R1c the same mean reversed,
``(spread_close + predicted_total) / 2``, and ``spread_close + pred_edge``. The rules
ported from nfl-analytics flag a cover margin plus the line (R1a,
``margin = cover_margin + spread_close``) and three away-side forms: R1a
``away_margin + spread_close``, R3 ``actual_away_margin > -spread_close`` and R6
``spread_close + away_margin > 0``. None is in the tree today; such a line needs
``sign-ok: <reason>``.

Exit codes follow the project vocabulary: 0 clean, 2 findings, 1 broken.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

#: Directory trees scanned in full, and single files, relative to the repo root.
SCAN_TREES = ("src/sibyl/domains/nfl", "src/sibyl/domains/nfl_props")
SCAN_FILES = ("src/sibyl/trading/_legacy_parsing.py",)
#: Trees in which only files whose repo-relative path names NFL are scanned.
NFL_NAMED_TREES = ("scripts", "tests", "src", "migrations")
#: "nfl" at the start of a path word, so a substring such as "inflation" does not count.
_NFL_IN_PATH = re.compile(r"(^|[/_.-])nfl")
SUFFIXES = frozenset({".py", ".R", ".r", ".sql"})

ESCAPE = "sign-ok"
#: The escape counts only with a reason after it: ``sign-ok: <reason>``.
_ESCAPE_RE = re.compile(r"sign-ok:\s*\S")

# An nflverse line column (games.spread_close, nflverse spread_line, nfl-analytics'
# vegas_spread). A spread-named operand that is NOT a dispersion statistic.
_LINE = r"\b(?:spread_close|spread_line|vegas_spread)\b"
_NOT_DISPERSION = r"(?!_?(?:std|sd|se|var|mae|rmse|err))"
_OPERAND = r"[\w.$\[\]'\"(]*"  # obj.attr, df["col"], df$col, float(row["col"]
_CALL = r"(?:\([^()]*\))?"  # an optional call after a left operand: margin(row) + ...
# An away-named word, tested where a word starts: one that starts with away, actual_away,
# pred_away or predicted_away (away_margin, actual_away_margin, predicted_away). R1c and
# R3c's first alternative apply it to the margin word only, so pred_home_minus_away and
# pred_home_minus_pred_away are home margins and are checked.
_AWAY_NAMED = r"(?:away|(?:actual|pred(?:icted)?)_away)"
# An operand with an away-named word anywhere in its run of name, ".", "$", bracket,
# quote and "(" characters, so a call's first argument or a subscript's first item counts
# (model.predict_home_margin(away_df)); a comma, space or operator ends the run. Only
# R3c's second alternative uses it, so that alternative skips more than the name test.
_AWAY_OPERAND = rf"[\w.$\[\]'\"(]*?\b{_AWAY_NAMED}"


@dataclass(frozen=True)
class Rule:
    code: str
    pattern: re.Pattern[str]
    why: str


def _rule(code: str, pattern: str, why: str) -> Rule:
    return Rule(code, re.compile(pattern, re.VERBOSE), why)


RULES: tuple[Rule, ...] = (
    _rule(
        "R1a",
        rf"""(?:margin|score(?!s\b)|diff|actual)\w*{_CALL}\W*\s*\+\s*\S*spread{_NOT_DISPERSION}""",
        "a margin plus a spread: the sportsbook cover rule (margin + line > 0)",
    ),
    _rule(
        "R1b",
        rf"""(?:pred\w*|\w*_spread|\bspread){_NOT_DISPERSION}\w*{_CALL}\W*\s*\+\s*
             (?!-|\(\s*-){_OPERAND}{_LINE}""",
        "an nflverse line added to a predicted margin: Phi(pred + spread_close) is the"
        " sportsbook cover probability; use home_cover_probability()",
    ),
    _rule(
        "R1c",
        rf"""^(?!.*-\s*{_OPERAND}{_LINE})(?!.*{_LINE}\W*\s*\+\s*\S*cover_margin)
             .*{_LINE}\W*\s*\+\s*{_OPERAND}\b(?!{_AWAY_NAMED})\w*?
             (?:pred\w*|actual\w*|\w*_spread{_NOT_DISPERSION}\b|\w*margin\b)""",
        "an nflverse line plus a predicted or actual margin, operands reversed"
        " (spread_close + predicted_spread): the sportsbook cover probability or edge",
    ),
    _rule(
        "R2",
        rf"""-\s*\(\s*-\s*{_OPERAND}{_LINE}|-\s+-\s*{_OPERAND}{_LINE}""",
        "a doubly negated nflverse line, x - (-spread_close) = x + spread_close;"
        " the model edge is model_edge(pred, spread_close) = pred - spread_close",
    ),
    _rule(
        "R3",
        r"""\b(?!away)\w*(?:margin|diff)\w*\W*\s*(?:>=?|<=|<(?!-)|==)\s*-\s*\S*spread""",
        "a margin compared with a negated line: margin > -spread_close is the"
        " sportsbook rule; home covers when margin > spread_close",
    ),
    _rule(
        "R3b",
        r"""home_score\s*-\s*\S*away_score\W*\s*(?:>=?|<=|<(?!-)|==)\s*-\s*\S*spread""",
        "(home_score - away_score) compared with a negated line (sportsbook rule)",
    ),
    _rule(
        "R3c",
        rf"""\b(?!{_AWAY_NAMED})\w*?(?:actual|pred)\w*\W*\s*(?:>=?|<=|<(?!-)|==)\s*-\s*
             {_OPERAND}{_LINE}
             |-\s*{_OPERAND}{_LINE}\W*\s*(?:<=?|>=?|==)\s*(?!{_AWAY_OPERAND})
             \S*(?:actual|pred|margin|diff)""",
        "a predicted or actual margin compared with a negated nflverse line"
        " (actual_spread > -spread_close): the sportsbook rule as a comparison",
    ),
    _rule(
        "R4",
        rf"""^(?!.*(?i:away|road|visit))(?=.*(?i:fav)).*{_LINE}\W*\s*<=?\s*0(?![\d.])""",
        "a favorite read from spread_close < 0; under nflverse that is the home underdog",
    ),
    _rule(
        "R5",
        r"""^(?!.*(?i:away|road|visit))(?=.*(?i:home)).*total\w*\W*\s*
            (?:/\s*2(?:\.0*)?\s*-\s*\S*spread|-\s*\S*spread\w*\W*\s*\)\s*/\s*2)""",
        "total/2 - spread/2 as the HOME mean; under nflverse that is the away mean",
    ),
    _rule(
        "R6",
        rf"""(?:^|[\s(=,\[])[\w.$]*(?:\[["']?)?\w*spread{_NOT_DISPERSION}\w*\W*\s*\+\s*
             \S*(?:margin|score|diff|actual)\w*\W*\s*(?:-\s*\S*score\w*\W*\s*)?
             (?:[<>]=?|==)\s*(?:0(?![\d.])|\S*score)""",
        "a spread plus a margin compared with 0: the sportsbook rule, operands reversed",
    ),
    _rule(
        "R7",
        rf"""(?:margin|score|diff|actual|pred\w*|\w*_spread|\bspread)\w*{_CALL}\W*\s*\+\s*
             {_OPERAND}\bline\b""",
        "a margin plus a ticker line: P(home covers) only if the line is the home"
        " team's BOOK line (favorite negative); say which with sign-ok",
    ),
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: Rule
    text: str


def scan_text(path: str, text: str) -> list[Finding]:
    """Every rule hit in ``text``, one finding per (line, rule)."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if _ESCAPE_RE.search(line):
            continue
        for rule in RULES:
            if rule.pattern.search(line):
                findings.append(Finding(path, lineno, rule, line.strip()))
    return findings


def scanned_files(root: Path) -> list[Path]:
    """The NFL files under ``root``, sorted, deduplicated."""
    found: set[Path] = set()
    for tree in SCAN_TREES:
        base = root / tree
        if base.is_dir():
            found.update(p for p in base.rglob("*") if p.is_file() and p.suffix in SUFFIXES)
    for single in SCAN_FILES:
        p = root / single
        if p.is_file():
            found.add(p)
    for tree in NFL_NAMED_TREES:
        base = root / tree
        if base.is_dir():
            found.update(
                p
                for p in base.rglob("*")
                if p.is_file()
                and p.suffix in SUFFIXES
                and _NFL_IN_PATH.search(p.relative_to(root).as_posix().lower())
            )
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=REPO, help="repository root to scan")
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()

    # A scan that finds no files reports clean for free; refuse instead.
    if not (root / SCAN_TREES[0]).is_dir():
        print(f"check_spread_sign_convention: BROKEN, {root / SCAN_TREES[0]} is missing")
        return 1
    files = scanned_files(root)

    findings: list[Finding] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"check_spread_sign_convention: BROKEN, cannot read {path}: {exc}")
            return 1
        findings.extend(scan_text(path.relative_to(root).as_posix(), text))

    for f in findings:
        print(f"{f.path}:{f.line}: [{f.rule.code}] {f.rule.why}\n    {f.text}")
    if findings:
        print(
            f"\ncheck_spread_sign_convention: {len(findings)} finding(s) in {len(files)} NFL"
            " files. games.spread_close is nflverse (positive = home favored): grade with"
            " sibyl.domains.nfl.spread_convention, or mark a deliberate line"
            f" '{ESCAPE}: <reason>'."
        )
        return 2
    print(f"check_spread_sign_convention: clean ({len(files)} NFL files, {len(RULES)} rules)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
