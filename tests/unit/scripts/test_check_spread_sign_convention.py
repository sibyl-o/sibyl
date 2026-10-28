"""The spread-sign gate's own null test.

A gate that cannot be shown to FIRE reports clean for free, so every shape the checker
claims to catch is below as a line that must produce a finding, and every correct
shape it must leave alone is a line that must not. The correct lines known to be flagged
anyway are listed with the rule that flags each, as its docstring says; that list is not
exhaustive. The nfl-analytics lists are copied
from its hook self-test (``scripts/dev/check_spread_sign_hook.py``, last changed in nfl-analytics
``e0df438``, 37 wrong and 25 right lines, mostly from its 2026-10 sign survey). The Sibyl
lists start with lines Sibyl shipped and add constructed variants; each group's comment
says which.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_spread_sign_convention.py"
_spec = importlib.util.spec_from_file_location("check_spread_sign_convention", _SCRIPT)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate  # registered before exec: the module defines dataclasses
_spec.loader.exec_module(gate)

# The three lines that graded nflverse spreads with the sportsbook rule in
# src/sibyl/domains/nfl/backtest.py at c919b09c (:103, :113, :607), the comment that
# pinned the rule in tests/unit/domains/nfl/test_backtest.py (:144), and the two
# Phi(margin + ticker line) sites the gate makes declare their line convention
# (domains/nfl/model.py:580, trading/_legacy_parsing.py:131).
SIBYL_WRONG = [
    "            self.predicted_spread + self.spread_close,",
    "        return self.actual_spread + self.spread_close > 0",
    "                p.predicted_spread - (-p.spread_close)  # type: ignore[operator]",
    "        # predicted_spread + spread_close = 3 + (-3) = 0 → CDF(0) = 0.5",
    "            prob = _normal_cdf(home_spread + line, loc=0, scale=self._spread_std)",
    "        prob = _normal_cdf(spread + parsed.line, loc=0, scale=std)",
    # constructed: the same mistakes in other spellings
    "edge = pred_home_margin + spread_close",
    "p = 0.5 * math.erfc(-(home_spread + float(row['spread_close'])) / (std * math.sqrt(2)))",
    "clv = predicted_spread - -spread_close",
    'prob = _normal_cdf(home_spread + float(metadata.extra["line"]), scale=std)',
    'book = [_margin(r) + float(r["spread_close"]) for r in rows]',
    "covered = actual_spread(p) + p.spread_close > 0",
    # constructed: Sibyl-named rewrites the 2026-10-25 review found passing the nine
    # original rules (R3c: a comparison with the negated line; R1c: operands reversed).
    "        return self.actual_spread > -self.spread_close",
    "        covered = p.actual_spread >= -p.spread_close",
    "        return -self.spread_close < self.actual_spread",
    "        return self.predicted_spread > -self.spread_close",
    "    pick_home = pred > -spread_close",
    "        return _normal_cdf(self.spread_close + self.predicted_spread, loc=0, scale=self.spread_std)",
    "        edge = p.spread_close + p.predicted_spread",
    "            self.spread_close + self.predicted_spread,",
    # constructed: the reversed cover rule assigned to a name with "cover_margin" in it,
    # which R1c exempted until its guard was narrowed to a line PLUS a cover margin
    # (second review).
    "        cover_margin = self.spread_close + self.actual_spread",
    "    home_cover_margin = spread_close + actual_spread",
    # constructed: home margins whose names end in "away" (Sibyl's diff-feature naming,
    # home_minus_away); the away exemption must not skip them (third review).
    "    covered = actual_home_minus_away > -spread_close",
    "    pick_home = pred_home_minus_away > -spread_close",
    "    pick_home = pred_home_vs_away > -spread_close",
    "    return -spread_close < actual_home_minus_away",
    "    edge = spread_close + pred_home_minus_away",
    # constructed: home margins with an away-named word in a call argument or a subscript,
    # or a name that spells out both sides; the away test looks only at the margin word
    # (fourth review)
    "    edge = spread_close + pred_margin[away_idx]",
    "    edge = spread_close + model.predict_home_margin(away_df)",
    "    edge = spread_close + self.pred_margin(away=False)",
    "    edge = spread_close + predict_margin(away_team=away, home_team=home)",
    "    edge = spread_close + pred_home_margin[away_idx]",
    '    edge = spread_close + preds.loc[away_mask, "pred_home_margin"]',
    "    edge = spread_close + pred_home_minus_pred_away",
    "    cover = spread_close + actual_home_minus_actual_away",
    "    pick_home = pred_home_minus_pred_away > -spread_close",
    "    covered = actual_home_minus_actual_away > -spread_close",
    "    pick_home = pred_home_score_minus_pred_away_score > -spread_close",
    "    covered = actual_home_score_minus_actual_away_score >= -spread_close",
    # constructed: an operator ends the operand run that R3c's second alternative scans
    # for an away-named word, so this home margin is still checked
    "    pick = -spread_close < pred_home_margin*away_weight",
]

SIBYL_RIGHT = [
    # lines Sibyl ships, some shortened to one line (the backtest's helper calls, the
    # legacy ticker line); several give their file:line
    "        return home_cover_probability(self.predicted_spread, self.spread_close, std)",
    "        return home_covered(self.actual_spread, self.spread_close)",
    "                model_edge(p.predicted_spread, p.spread_close)  # type: ignore[arg-type]",
    "    cover_margin = home_cover_margin(home_margin, spread_close)",
    "    return home_margin - spread_close",
    "    return predicted_home_margin - spread_close",
    "df$spread_diff_z <- scale(df$spread_diff)[, 1]",  # train_nfl.R:130; nfl-analytics flags it
    "    spread_close     = as.numeric(spread_line),",  # ingest_current_season.R:135
    "    COALESCE(g.spread_close, 0) AS spread_diff,",  # train_nfl.R:84
    "            prob = 1.0 - _normal_cdf(line, loc=total_points, scale=self._total_std)",
    "            if position in line and i + 1 < len(lines):",  # scrape_coaching.py:156
    '        assert "flash_crash:vpin+spread_blow+spread_collapse" in topics',
    "            win_prob = implied_prob + edge",
    "        z = model_edge(predicted_home_margin, spread_close) / spread_std",
    "    return -spread_close",
    "        prob = _normal_cdf(spread + parsed.line, scale=std)  # sign-ok: book line",
    # constructed: the correct comparisons next to R3c's shapes; the away side covers
    # when away_margin > -spread_close
    "away_covers = -spread_close < away_margin",
    "    return home_margin > spread_close",
    "    covered = actual_spread > spread_close",
    "away_covers = away_actual_margin > -spread_close",
    "pick_away = away_pred_margin > -spread_close",
    "pick_away = predicted_away > -spread_close",
    # constructed: the away cover margin and edge with the line first,
    # away_margin + spread_close
    "away_cover_margin = spread_close + away_margin",
    "away_cover_margin = spread_close + actual_away_margin",
    "away_cover_margin = self.spread_close + self.away_margin",
    "away_edge = spread_close + pred_away_margin",
]

# Correct nflverse lines that are flagged anyway, with the rule that flags each: the
# known ones, not all (the script docstring's FALSE POSITIVES). A line plus a total, an
# edge or a cover margin, and away-side forms that the ported rules flag. Each needs the
# escape.
KNOWN_FALSE_POSITIVES = [
    ("home_mean = (predicted_total + spread_close) / 2", "R1b"),
    ("home_mean = (spread_close + predicted_total) / 2", "R1c"),
    ("predicted = spread_close + pred_edge", "R1c"),
    ("margin = cover_margin + spread_close", "R1a"),
    ("away_cover_margin = away_margin + spread_close", "R1a"),
    ("away_covers = actual_away_margin > -spread_close", "R3"),
    ("away_cover = spread_close + away_margin > 0", "R6"),
]

# nfl-analytics scripts/dev/check_spread_sign_hook.py WRONG, verbatim.
NFLA_WRONG = [
    "outcome = 1 if (margin + spread) > 0 else 0",
    "adjusted_margin = mean_margin + spread",
    "actuals_ats.append(1.0 if (margin_true + spread) > 0 else 0.0)",
    "    home_score - away_score + spread > 0",
    "spread_target = if_else(margin + spread_close > 0, 1, 0)",
    "CASE WHEN g.home_score + g.spread_close > g.away_score THEN 1 ELSE 0 END",
    "CASE WHEN (g.home_score - g.away_score) + g.spread_close > 0 THEN 1",
    'df["home_cover"] = (df["home_score"] - df["away_score"] + df["spread_close"]) > 0',
    "home_cover <- df$margin + df$spread_line > 0",
    "covered = score_diff + spread_line > 0",
    'ok = diff + d["spread_close"] > 0',
    "hit = margin + vegas_spread > 0",
    "c=margin+spread_close>0",
    'c = margin + float(row["spread_close"]) > 0',
    "covers = margins + spreads > 0",
    "NEW.spread_cover := (NEW.actual_spread + NEW.sportsbook_spread) > 0;",
    "covered = actual + spread_close > 0",
    "cover_prob = mean(margin > -spread_close),",
    "push_prob = mean(margin == -spread_close)",
    "covered = home_margin >= -spread_close",
    "CASE WHEN (g.home_score - g.away_score) > -g.spread_close THEN 1 END",
    'c = d["margin"] > -d["spread_close"]',
    "CASE WHEN spread_close < 0 THEN 1 ELSE 0 END as home_is_favorite,",
    'home_favorite = df["spread_close"] < 0',
    "is_home_fav <- spread_line < 0",
    "home_favored = vegas_spread <= 0",
    'games["implied_home_total"] = games["total_close"] / 2 - games["spread_close"] / 2',
    "lambda_home <- total_line/2 - spread_line/2",
    "mu_home = (total_close - spread_close) / 2",
    "home_mean = total_close / 2.0 - spread_close / 2.0",
    "home_cover = (spread_close + margin) > 0",
    'df["cover"] = df["spread_close"] + df["home_margin"] > 0',
    "covered = np.where(g.spread_close + g.home_score - g.away_score > 0, 1, 0)",
    "CASE WHEN g.spread_close + g.home_score > g.away_score THEN 1 ELSE 0 END",
    "home_cover <- df$spread_line + df$margin > 0",
    "hit = vegas_spread + score_diff >= 0",
    'c = float(row["spread_close"]) + row["actual_margin"] > 0',
]

# nfl-analytics scripts/dev/check_spread_sign_hook.py RIGHT, verbatim.
NFLA_RIGHT = [
    "    return home_margin - spread_close",
    "CASE WHEN (g.home_score - g.away_score) - g.spread_close > 0 THEN 1",
    "CASE WHEN rd.team = g.home_team THEN g.spread_close ELSE -g.spread_close END",
    "    NEW.spread_edge := NEW.predicted_spread - NEW.sportsbook_spread;",
    'games["implied_away_total"] = games["total_close"] / 2 - games["spread_close"] / 2',
    'games["implied_home_total"] = games["total_close"] / 2 + games["spread_close"] / 2',
    "mu_away = (total_close - spread_close) / 2",
    'favorite = np.where(df["spread_close"] < 0, df["away_team"], df["home_team"])',
    "away_favored = spread_close < 0",
    "home_underdog = spread_close < 0",
    'fav_ok = ((v["spread_close"] > 0) == won) & decided & fav',
    "away_covers = away_margin > -spread_close",
    "CASE WHEN (g.away_score - g.home_score) > -g.spread_close THEN 1 END",
    "        if score_diff <= -8:  # Down by 2 scores",
    'week5 = week5.assign(pred_home_margin=week5["spread_close"] + 0.5)',
    'results["predicted_home_margin"] = results["spread_close"] + predicted_cover_margin',
    "upper = pred_margin + spread_std * 1.96",
    "            home_win = 1 if actual_spread > 0 else 0",
    '    mkt.add_argument("--market-csv", help="CSV export of games (scores + spread_close)")',
    'old = (m["margin"] + m["spread_close"] > 0).astype(int)  # sign-ok: reproduces the old rule',
    "away_covers = spread_close - home_margin > 0",
    'away_cover = df["spread_close"] - df["home_margin"] > 0',
    "home_cover = -spread_close + home_margin > 0",
    'home_cover = (-df["spread_close"] + df["home_margin"]) > 0',
    "CASE WHEN g.spread_close - (g.home_score - g.away_score) > 0 THEN 1 END",
]


@pytest.mark.parametrize("line", SIBYL_WRONG + NFLA_WRONG)
def test_flags_the_sportsbook_form(line: str) -> None:
    assert gate.scan_text("x.py", line), f"not flagged: {line}"


@pytest.mark.parametrize("line", SIBYL_RIGHT + NFLA_RIGHT)
def test_passes_the_nflverse_form(line: str) -> None:
    hits = gate.scan_text("x.py", line)
    assert not hits, f"flagged by {[h.rule.code for h in hits]}: {line}"


@pytest.mark.parametrize(("line", "rule"), KNOWN_FALSE_POSITIVES)
def test_known_false_positives_need_the_escape(line: str, rule: str) -> None:
    """The docstring names these and their rules; if that stops being true, say so there."""
    codes = [h.rule.code for h in gate.scan_text("x.py", line)]
    assert codes == [rule], f"update the docstring's FALSE POSITIVES: {codes} for {line}"
    assert not gate.scan_text("x.py", f"{line}  # sign-ok: a correct nflverse sum")


def test_the_corpus_sizes_are_the_ones_copied() -> None:
    """An emptied list would pass every parametrized case above."""
    assert (len(NFLA_WRONG), len(NFLA_RIGHT)) == (37, 25)
    assert len(SIBYL_WRONG) >= 6 and len(SIBYL_RIGHT) >= 10


def test_the_live_tree_is_clean_and_the_scan_is_not_vacuous() -> None:
    files = {p.relative_to(gate.REPO).as_posix() for p in gate.scanned_files(gate.REPO)}
    # The files that held the bug and the helper that replaced it are in scope.
    for path in (
        "src/sibyl/domains/nfl/backtest.py",
        "src/sibyl/domains/nfl/spread_convention.py",
        "src/sibyl/domains/nfl/model.py",
        "src/sibyl/domains/nfl/ingestion/ingest_current_season.R",
        "src/sibyl/trading/_legacy_parsing.py",
        "tests/unit/domains/nfl/test_backtest.py",
        "scripts/ci_seed_nfl_minimal.R",
        # NFL-named files outside the two NFL trees
        "src/sibyl/monitoring/opportunities/nfl.py",
        "src/sibyl/research/hunt_nfl_props.py",
        "migrations/versions/064_nfl_prop_observer.py",
    ):
        assert path in files, path
    # Other domains' bid-ask "spreads" are out of scope by path.
    assert "tests/unit/monitoring/test_flash_crash.py" not in files
    assert gate.main([]) == 0


def _tree(root: Path, body: str) -> Path:
    target = root / "src" / "sibyl" / "domains" / "nfl" / "backtest.py"
    target.parent.mkdir(parents=True)
    target.write_text(body)
    return root


def test_cli_exit_codes(tmp_path: Path) -> None:
    def run(root: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(_SCRIPT), "--root", str(root)],
            capture_output=True,
            text=True,
            check=False,
        )

    dirty = _tree(tmp_path / "dirty", "x = self.actual_spread + self.spread_close > 0\n")
    r = run(dirty)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "src/sibyl/domains/nfl/backtest.py:1" in r.stdout

    clean = _tree(tmp_path / "clean", "x = home_covered(self.actual_spread, self.spread_close)\n")
    assert run(clean).returncode == 0

    # No NFL tree at all is BROKEN (exit 1), never a clean pass over nothing.
    (tmp_path / "empty").mkdir()
    assert run(tmp_path / "empty").returncode == 1


def test_nfl_must_start_a_path_word(tmp_path: Path) -> None:
    """NFL must start a path word: "inflation" and "conflict" are not NFL code."""
    root = _tree(tmp_path / "scope", "x = home_covered(self.actual_spread, self.spread_close)\n")
    wrong = "x = self.actual_spread + self.spread_close > 0\n"
    for name in ("scripts/inflation_report.py", "tests/unit/test_conflict_rules.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(wrong)
    scanned = {p.relative_to(root).as_posix() for p in gate.scanned_files(root)}
    assert scanned == {"src/sibyl/domains/nfl/backtest.py"}
    (root / "scripts" / "report_nfl_week.py").write_text(wrong)
    (root / "migrations" / "versions").mkdir(parents=True)
    (root / "migrations" / "versions" / "099_nfl_thing.py").write_text(wrong)
    scanned = {p.relative_to(root).as_posix() for p in gate.scanned_files(root)}
    assert {"scripts/report_nfl_week.py", "migrations/versions/099_nfl_thing.py"} <= scanned
    assert gate.main(["--root", str(root)]) == 2
