"""Pin the nflverse spread sign convention to real games.

``games.spread_close`` is nflverse ``spread_line``: the expected HOME margin, positive when
home is favored. The sportsbook cover rule applied to those numbers is what
``backtest.py`` used until 2026-10-25, so every game below whose two gradings differ is a
case that rule got wrong. Values are nflverse's (``games.csv`` as downloaded 2026-10-24,
sha256 5d882d05…, ``tests/fixtures/nfl_spread_convention/PROVENANCE.md``).
"""

from __future__ import annotations

import csv
import hashlib
import math
from pathlib import Path

import pytest

from sibyl.domains.nfl.spread_convention import (
    MIN_DECIDED_GAMES,
    book_home_line,
    check_nflverse_convention,
    home_cover_margin,
    home_cover_probability,
    home_covered,
    implied_probability,
    model_edge,
)

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "nfl_spread_convention"
    / "v2_2025_predictions.csv"
)
FIXTURE_SHA256 = "d797f6b9ae6af54cb3ecff93a358c878814093f45126525086dbe7806db6fff0"

# (game_id, home_score, away_score, spread_close, home_moneyline, away_moneyline,
#  home covered: True / False / None for a push)
REAL_GAMES = [
    # BAL -7.5 (moneyline -355), won 47-3. Both rules agree.
    ("2018_01_BUF_BAL", 47, 3, 7.5, -355.0, 309.0, True),
    # CHI -3.5, lost 3-10. Both rules agree.
    ("2019_01_GB_CHI", 3, 10, 3.5, -178.0, 160.0, False),
    # NO -10, won 21-18 by 3: no cover. The sportsbook rule says cover (3 + 10 > 0).
    ("2018_02_CLE_NO", 21, 18, 10.0, -407.0, 351.0, False),
    # KC -4, lost 20-21. The sportsbook rule says cover (-1 + 4 > 0).
    ("2023_01_DET_KC", 20, 21, 4.0, -198.0, 164.0, False),
    # CIN -8, lost 10-16. The sportsbook rule says cover (-6 + 8 > 0).
    ("2024_01_NE_CIN", 10, 16, 8.0, -375.0, 295.0, False),
    # IND +3 (HOU favored), lost 27-29 by 2: covered. The sportsbook rule says no.
    ("2024_01_HOU_IND", 27, 29, -3.0, 130.0, -155.0, True),
    # CHI -3, won 31-28 by exactly 3: a push. The sportsbook rule says cover.
    ("2025_12_PIT_CHI", 31, 28, 3.0, -155.0, 130.0, None),
]


def load_v2_2025() -> list[dict[str, str]]:
    """The 285 rows of the v2-2025 fixture, as strings (see its PROVENANCE.md)."""
    with FIXTURE.open(newline="") as f:
        return list(csv.DictReader(f))


def _margin(row: dict[str, str]) -> int:
    return int(row["home_score"]) - int(row["away_score"])


class TestRealGames:
    @pytest.mark.parametrize(
        ("game_id", "home", "away", "line", "home_ml", "away_ml", "covered"), REAL_GAMES
    )
    def test_home_covered(self, game_id, home, away, line, home_ml, away_ml, covered):
        assert home_covered(home - away, line) is covered, game_id

    @pytest.mark.parametrize(
        ("game_id", "home", "away", "line", "home_ml", "away_ml", "covered"), REAL_GAMES
    )
    def test_the_line_names_the_moneyline_favorite(
        self, game_id, home, away, line, home_ml, away_ml, covered
    ):
        # nflverse: spread_close > 0 exactly when home is the moneyline favorite.
        assert (line > 0) == (home_ml < away_ml), game_id
        assert book_home_line(line) == -line

    def test_four_of_the_pins_are_cases_the_sportsbook_rule_gets_wrong(self):
        wrong = [
            game_id
            for game_id, home, away, line, _, _, covered in REAL_GAMES
            if covered is not None
            and ((home - away + line) > 0) != covered  # sign-ok: counterfactual
        ]
        assert wrong == ["2018_02_CLE_NO", "2023_01_DET_KC", "2024_01_NE_CIN", "2024_01_HOU_IND"]


class TestHelpers:
    def test_cover_margin_and_edge(self):
        assert home_cover_margin(44, 7.5) == 36.5  # 2018_01_BUF_BAL
        assert model_edge(6.9, 3.0) == pytest.approx(3.9)  # v2 on 2025_12_PIT_CHI

    def test_push_and_missing_line_are_none(self):
        assert home_covered(3, 3.0) is None
        assert home_covered(7, None) is None
        assert home_covered(7, float("nan")) is None

    def test_missing_margin_is_none(self):
        # A game without a final score has no ATS result; NaN used to grade as a non-cover.
        assert home_covered(float("nan"), 3.0) is None
        assert home_covered(None, 3.0) is None

    def test_implied_probability(self):
        # 2018_01_BUF_BAL's prices, and the even price on either side.
        assert implied_probability(-355.0) == pytest.approx(355 / 455)
        assert implied_probability(309.0) == pytest.approx(100 / 409)
        assert implied_probability(-100.0) == implied_probability(100.0) == 0.5

    @pytest.mark.parametrize("price", [-99.5, -50.0, 0.0, 1.0, 99.5])
    def test_a_price_between_minus_and_plus_100_is_not_american(self, price):
        # Constructed: nflverse 1999-2026 has no such price. Before, 0 implied 1.0.
        with pytest.raises(ValueError, match="not an American moneyline price"):
            implied_probability(price)

    def test_a_game_with_such_a_price_decides_nothing(self):
        for game in ((7.5, 0.0, 309.0), (7.5, -355.0, 50.0), (-3.0, -99.5, -155.0)):
            result = check_nflverse_convention([game] * 25)
            assert (result.verdict, result.decided) == ("insufficient", 0), game

    def test_even_prices_name_no_favorite(self):
        # Constructed: nflverse 1999-2026 has no -100/+100 game. Before, -100 counted as the
        # favorite, so a +1 line "agreed" and a -1 line "disagreed".
        for line in (1.0, -1.0):
            for prices in ((-100.0, 100.0), (100.0, -100.0)):
                result = check_nflverse_convention([(line, *prices)] * 25)
                assert (result.verdict, result.decided) == ("insufficient", 0)

    def test_cover_probability(self):
        # No edge: a coin flip. Edge of one standard deviation: Phi(1).
        assert home_cover_probability(3.0, 3.0, 13.5) == pytest.approx(0.5)
        assert home_cover_probability(16.5, 3.0, 13.5) == pytest.approx(0.8413, abs=1e-4)
        # The home side and the away side of one game sum to one.
        p_home = home_cover_probability(-0.3, 8.5, 13.54)  # v2 on 2025_01_DAL_PHI
        assert p_home < 0.5
        assert p_home + home_cover_probability(0.3, -8.5, 13.54) == pytest.approx(1.0)

    def test_convention_check_needs_enough_decided_games(self):
        few = [(7.5, -355.0, 309.0)] * (MIN_DECIDED_GAMES - 1)
        assert check_nflverse_convention(few).verdict == "insufficient"
        # The documented minimum is 20 decided games (2018_01_BUF_BAL's line and prices).
        assert check_nflverse_convention([(7.5, -355.0, 309.0)] * 19).verdict == "insufficient"
        assert check_nflverse_convention([(7.5, -355.0, 309.0)] * 20).verdict == "nflverse"

    @pytest.mark.parametrize(
        "game",
        [
            (0.0, -355.0, 309.0),  # a pick'em line, though the prices name a favorite
            (0.0, -110.0, -110.0),  # a pick'em line and equal prices
            (2.5, -120.0, -120.0),  # equal prices
            (3.0, None, 130.0),  # a missing home price
            (7.5, -355.0, None),  # a missing away price
            (None, -355.0, 309.0),  # a missing line
            (7.5, float("nan"), 309.0),  # a NaN price
            (float("nan"), -355.0, 309.0),  # a NaN line
            (float("inf"), -355.0, 309.0),  # an infinite line
            (7.5, float("inf"), -150.0),  # an infinite price is not American odds
            (-7.5, -355.0, float("-inf")),
        ],
    )
    def test_a_game_that_decides_nothing(self, game):
        # Constructed from real prices; each case on its own, so each skip is pinned.
        result = check_nflverse_convention([game] * 50)
        assert (result.verdict, result.decided) == ("insufficient", 0), game

    def test_exactly_the_threshold_is_accepted(self):
        # 18 of 20 agree, 90%: "fewer than 90%" is refused, 90% is not. 2018_01_BUF_BAL's
        # line and prices, with the line negated in two of the copies (constructed).
        games = [(7.5, -355.0, 309.0)] * 18 + [(-7.5, -355.0, 309.0)] * 2
        result = check_nflverse_convention(games)
        assert (result.verdict, result.agreeing, result.decided) == ("nflverse", 18, 20)


class TestV2Season2025:
    """Population checks on the 285 games of the v2-2025 fixture."""

    @pytest.fixture(scope="class")
    def rows(self) -> list[dict[str, str]]:
        return load_v2_2025()

    def test_the_fixture_is_the_extracted_bytes(self):
        assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256

    def test_shape(self, rows):
        assert len(rows) == 285
        assert sum(r["game_type"] == "REG" for r in rows) == 272
        assert {r["season"] for r in rows} == {"2025"}

    def test_lines_follow_nflverse(self, rows):
        lines = [
            (float(r["spread_close"]), float(r["home_moneyline"]), float(r["away_moneyline"]))
            for r in rows
        ]
        result = check_nflverse_convention(lines)
        assert (result.verdict, result.agreeing, result.decided) == ("nflverse", 284, 284)

    def test_flipped_lines_are_refused(self, rows):
        flipped = [
            (-float(r["spread_close"]), float(r["home_moneyline"]), float(r["away_moneyline"]))
            for r in rows
        ]
        result = check_nflverse_convention(flipped)
        assert (result.verdict, result.agreeing, result.decided) == ("not_nflverse", 0, 284)

    @pytest.mark.parametrize(
        ("negated", "verdict", "agreeing"),
        [
            (14, "nflverse", 270),  # 95.1%
            (28, "nflverse", 256),  # 90.1%: the fewest of 284 the 0.90 threshold accepts
            (29, "not_nflverse", 255),  # 89.8%
            (57, "not_nflverse", 227),  # 79.9%
        ],
    )
    def test_the_agreement_threshold_on_partly_negated_lines(
        self, rows, negated, verdict, agreeing
    ):
        # The real lines with the signs of the first `negated` decided games flipped (in
        # fixture order), as a negation that reached only part of a season would leave them.
        lines, flipped = [], 0
        for r in rows:
            line, home_ml, away_ml = (
                float(r[k]) for k in ("spread_close", "home_moneyline", "away_moneyline")
            )
            decides = line != 0 and implied_probability(home_ml) != implied_probability(away_ml)
            if decides and flipped < negated:
                line, flipped = -line, flipped + 1
            lines.append((line, home_ml, away_ml))
        result = check_nflverse_convention(lines)
        assert (result.verdict, result.agreeing, result.decided) == (verdict, agreeing, 284)

    def test_home_moneyline_sign_alone_would_misread_five_games(self, rows):
        # Both prices negative: the favorite is the lower one, not "the negative one".
        misread = sorted(
            r["game_id"]
            for r in rows
            if float(r["home_moneyline"]) < 0 and float(r["spread_close"]) < 0
        )
        assert misread == [
            "2025_01_MIN_CHI",
            "2025_01_TB_ATL",
            "2025_06_SEA_JAX",
            "2025_10_JAX_HOU",
            "2025_14_WAS_MIN",
        ]

    def test_home_cover_rate_is_near_half(self, rows):
        outcomes = [home_covered(_margin(r), float(r["spread_close"])) for r in rows]
        decided = [o for o in outcomes if o is not None]
        assert (sum(decided), len(decided)) == (144, 284)

    def test_the_sportsbook_rule_inflates_home_covers(self, rows):
        book = [_margin(r) + float(r["spread_close"]) for r in rows]  # sign-ok: counterfactual
        decided = [b for b in book if b != 0]
        assert (sum(b > 0 for b in decided), len(decided)) == (156, 281)

    def test_v2_is_no_better_than_a_coin_against_the_close(self, rows):
        wins = losses = pushes = 0
        for r in rows:
            covered = home_covered(_margin(r), float(r["spread_close"]))
            edge = model_edge(float(r["pred_home_spread"]), float(r["spread_close"]))
            if covered is None:
                pushes += 1
            elif edge != 0:
                wins += (edge > 0) == covered
                losses += (edge > 0) != covered
        assert (wins, losses, pushes) == (139, 145, 1)

    def test_v2_predicts_the_home_margin(self, rows):
        # MAE against the home margin, the market's for scale (nfl-analytics: 11.05 vs 9.67).
        mae = sum(abs(float(r["pred_home_spread"]) - _margin(r)) for r in rows) / len(rows)
        mae_line = sum(abs(float(r["spread_close"]) - _margin(r)) for r in rows) / len(rows)
        assert math.isclose(mae, 11.052, abs_tol=5e-4)
        assert math.isclose(mae_line, 9.670, abs_tol=5e-4)

    # The next two pin the remaining rows of the model's DO_NOT_DEPLOY.md table, with the
    # definitions of nfl-analytics' committed grade of the same predictions
    # (raold/nfl-analytics, docs/investigations/2026-10-final-evaluation/results/
    # game_outcome_v2_2025.md, lines 31, 33-34 and 54). The one tie, 2025_04_GB_DAL, is left
    # out of both.

    def test_v2_picks_fewer_winners_than_the_favorite(self, rows):
        decided = [r for r in rows if _margin(r) != 0]
        assert len(decided) == 284
        model = sum((float(r["pred_home_win_prob"]) > 0.5) == (_margin(r) > 0) for r in decided)
        # The closing-spread favorite: no decided game has a zero line.
        line = sum((float(r["spread_close"]) > 0) == (_margin(r) > 0) for r in decided)
        # The de-vigged moneyline favorite; 2025_10_PHI_GB is -110/-110, so it makes no pick.
        picks = correct = 0
        for r in decided:
            p_home = implied_probability(float(r["home_moneyline"]))
            p_away = implied_probability(float(r["away_moneyline"]))
            if p_home == p_away:
                continue
            picks += 1
            correct += (p_home > p_away) == (_margin(r) > 0)
        assert (model, line, correct, picks) == (162, 187, 187, 283)

    def test_v2_log_loss_is_worse_than_the_market(self, rows):
        decided = [r for r in rows if _margin(r) != 0]
        model = market = 0.0
        for r in decided:
            won = _margin(r) > 0
            p = float(r["pred_home_win_prob"])
            p_home = implied_probability(float(r["home_moneyline"]))
            p_away = implied_probability(float(r["away_moneyline"]))
            q = p_home / (p_home + p_away)  # proportional de-vig
            model -= math.log(p if won else 1.0 - p)
            market -= math.log(q if won else 1.0 - q)
        assert math.isclose(model / len(decided), 0.6871, abs_tol=5e-5)
        assert math.isclose(market / len(decided), 0.6070, abs_tol=5e-5)
