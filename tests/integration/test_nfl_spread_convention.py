"""The nflverse spread convention, checked against the lines in ``games``.

CI's integration job seeds season 2024 from nflreadr (``scripts/ci_seed_nfl_minimal.R``,
``spread_close = as.numeric(spread_line)``), so this is a reality-contact check: it fails
if nflverse ever changes the sign of ``spread_line`` or the CI seed starts negating it,
which no unit test can see. It does not run the production writer,
``ingest_current_season.R``; what guards that path is the backtest itself, which refuses
to grade a test season whose lines are not nflverse
(``NFLBacktester._check_line_convention``). For 2024, nflverse's own numbers
(games.csv as downloaded 2026-10-24) are: 283 of 284 moneyline-decided games have
``spread_close > 0`` exactly when home is the moneyline favorite, and home covered 146 of
281 decided games. The moneyline check and the cover band hold for any complete nflverse
season from 2006 on (1999-2005 have no moneylines); the pinned games are per season
(``KNOWN_GAMES``), so seeding a season without pins fails ``test_known_games`` until real
games of that season are added.
"""

from __future__ import annotations

import os

import pytest

from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.spread_convention import check_nflverse_convention, home_covered

#: integration.yml names the season its NFL seed step loads in this variable. When it is
#: set, the seed ran, so a season missing from ``games`` is a broken check and FAILS.
#: Without it (a developer's database) a missing season skips.
SEED_SEASON_ENV = "SIBYL_NFL_SEED_SEASON"
SEASON = int(os.environ.get(SEED_SEASON_ENV, "2024"))

# season -> {game_id: home covered}, nflverse values. 2024: CIN -8 lost 10-16; IND +3 lost
# 27-29 by 2; BUF -6.5 won 34-28 by 6. The sportsbook rule grades all three the other way.
KNOWN_GAMES: dict[int, dict[str, bool]] = {
    2024: {
        "2024_01_NE_CIN": False,
        "2024_01_HOU_IND": True,
        "2024_01_ARI_BUF": False,
    },
}


def _float(value: object) -> float | None:
    return None if value is None else float(value)  # type: ignore[arg-type]


def _season_missing(reason: str) -> None:
    if SEED_SEASON_ENV in os.environ:
        pytest.fail(f"{SEED_SEASON_ENV}={SEASON} was seeded, but {reason}")
    pytest.skip(reason)


@pytest.mark.integration
class TestSpreadConventionOnGames:
    def test_the_line_names_the_moneyline_favorite(self, db: NFLDatabase) -> None:
        rows = db.fetch_all(
            "SELECT spread_close, home_moneyline, away_moneyline FROM games WHERE season = %s",
            (SEASON,),
        )
        if not rows:
            _season_missing(f"no {SEASON} games in this database")
        result = check_nflverse_convention(
            (_float(spread), _float(home_ml), _float(away_ml)) for spread, home_ml, away_ml in rows
        )
        assert result.verdict == "nflverse", result

    def test_known_games(self, db: NFLDatabase) -> None:
        known = KNOWN_GAMES.get(SEASON)
        if known is None:
            pytest.fail(
                f"season {SEASON} has no pinned games (KNOWN_GAMES pins {sorted(KNOWN_GAMES)}); "
                f"add real {SEASON} games from nflverse before seeding that season"
            )
        rows = db.fetch_all(
            "SELECT game_id, home_score, away_score, spread_close FROM games "
            "WHERE game_id = ANY(%s) AND home_score IS NOT NULL",
            (list(known),),
        )
        if not rows:
            _season_missing(f"none of the pinned {SEASON} games is in this database")
        graded = {
            game_id: home_covered(int(home) - int(away), _float(spread))
            for game_id, home, away, spread in rows
        }
        assert graded == {game_id: known[game_id] for game_id in graded}
        assert set(graded) == set(known)

    def test_home_cover_rate_is_near_half(self, db: NFLDatabase) -> None:
        rows = db.fetch_all(
            "SELECT home_score, away_score, spread_close FROM games "
            "WHERE season = %s AND home_score IS NOT NULL AND spread_close IS NOT NULL",
            (SEASON,),
        )
        if len(rows) < 200:
            _season_missing(f"only {len(rows)} completed {SEASON} games with a line")
        outcomes = [home_covered(int(h) - int(a), float(s)) for h, a, s in rows]
        decided = [o for o in outcomes if o is not None]
        # One season: 2018-2025 range 0.440-0.520 on nflverse. The sportsbook rule
        # reads 0.538-0.636, but the band below is not what separates them; the
        # moneyline check above is.
        assert 0.40 <= sum(decided) / len(decided) <= 0.60
