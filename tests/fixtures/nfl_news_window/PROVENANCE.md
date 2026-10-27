# NFL news-window fixtures: where each byte came from

Two files for `tests/unit/domains/nfl/ingestion/test_ingest_news_window.py`. Values in
both are copied as the sources' strings, with nothing reformatted.

## `semantic_news_exhibit.csv`: 66 rows of devdb01 `public.semantic_news`, without bodies

- Source: nfl-analytics `backups/local/semantic_news_20261024.csv`, a local and gitignored
  export of devdb01 `public.semantic_news` made by the nfl-analytics salvage on
  2026-10-24 (66 rows, sha256
  `3dc8236c6ee428be996c715b2e4789c6cbed744ffa264f0f41c6a549df9a6047`). devdb01 is
  nfl-analytics' dev database; Sibyl's news ingester wrote these rows there.
- Kept: id, team, season, week, headline, published_at, created_at. Dropped: body (ESPN
  summary text, which no test needs), game_id (NULL in all 66 rows), source (`espn` in all
  66), sentiment_score and injury_mentions.
- What the rows are. All 66 are stored as season 2024, week 1. ESPN published them between
  2026-02-10 15:56:19Z and 2026-02-14 21:40:56Z, after Super Bowl LX (2026-02-08), and
  they were inserted between 2026-02-14 22:42:42Z and 22:45:45Z. That is 17 months after
  2024 week 1's last kickoff (2024-09-10 00:15Z). The rows carry 17 distinct headlines, and
  11 of them are stored under more than one team. `backfill()` cannot produce that, since
  it assigns one team per article, so the rows came from `ingest_team(team, 2024, 1)`.
- Team matching, replayed on the full export (headline and body; the replay was not
  committed): Sibyl's substring matcher accepts the stored team for 66 of 66 rows. Only 10
  of 66 name the stored team by its nickname or city as a whole word. The headline alone
  matches the stored team for 30 of 66.
- The headlines are ESPN text. This repository is private and must stay that way while the
  file is here.
- This file: sha256 `661c6a57e2577d46f456113bb303e170b033fc7a4c468403d3e87204fd285a08`.

## `week_closes.csv`: the last kickoff of each week, from nflverse

- Source: nflverse `games.csv` as downloaded by the nfl-analytics salvage survey on
  2026-10-24 (`backups/local/salvage_session_2026-10-24/survey/db-state/nflverse/games.csv`,
  7,548 games from 1999 to 2026, sha256
  `5d882d05c73ab11758cfe70e71e994e50b53e39b974943368dfee500f9a50693`).
- One row per week, for every 2024 regular-season week, 2025 week 22 (Super Bowl LX) and
  every 2026 regular-season week. Each row gives the game count and the week's last game
  by `(gameday, gametime)`; both fields are zero-padded, so string order is time order.
  `gameday` and `gametime` are nflverse's Eastern-time fields. The test turns them into an
  instant exactly as `ingest_current_season.R` builds `games.kickoff`:
  `as.POSIXct(paste(gameday, gametime), tz = "America/New_York")`.
- This file: sha256 `7a054d4dacf4547cea575c7fc91b87894fa47d7ea60dad99cd12ebfdf460af43`.

Extraction (`python -I extract.py <semantic_news csv> <nflverse games.csv> <this dir>`):

```python
import csv, sys
from pathlib import Path
news_src, games_src, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
NEWS_COLS = ["id", "team", "season", "week", "headline", "published_at", "created_at"]
with open(news_src, newline="") as f:
    news = list(csv.DictReader(f))
assert len(news) == 66
with open(out / "semantic_news_exhibit.csv", "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(NEWS_COLS)
    for r in news:
        w.writerow([r[c] for c in NEWS_COLS])
with open(games_src, newline="") as f:
    games = list(csv.DictReader(f))
wanted = [("2024", "REG", None), ("2025", None, "22"), ("2026", "REG", None)]
rows = []
for season, game_type, only_week in wanted:
    sub = [g for g in games if g["season"] == season
           and (game_type is None or g["game_type"] == game_type)
           and (only_week is None or g["week"] == only_week)]
    for week in sorted({int(g["week"]) for g in sub}):
        wk = [g for g in sub if int(g["week"]) == week]
        assert all(g["gameday"] and g["gametime"] for g in wk)
        last = max(wk, key=lambda g: (g["gameday"], g["gametime"]))
        rows.append([season, str(week), last["game_type"], str(len(wk)),
                     last["game_id"], last["gameday"], last["gametime"]])
with open(out / "week_closes.csv", "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(["season", "week", "game_type", "n_games",
                "last_game_id", "last_gameday", "last_gametime"])
    w.writerows(rows)
```
