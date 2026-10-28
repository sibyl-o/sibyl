# NFL spread-convention fixture: where each byte came from

## `v2_2025_predictions.csv`: Game Outcome v2's 2025 predictions, with nflverse lines

285 rows, one per 2025 game (272 REG, 6 WC, 4 DIV, 2 CON, 1 SB), in the source's row
order. It is a column subset of an nfl-analytics file. Values are copied as the source's
strings: nothing is parsed or reformatted.

- Source: nfl-analytics `data/game_outcome_v2_predictions_2025.csv`, committed in
  `c01e10bf39a7e05699c1bb2f4fac158379d46f00` (2026-10-24 22:14 -0400). The file is 89,774
  bytes with sha256 `52ede6ef631443200561cc44985ef0378cca437063361af8eee0209356f28011`.
  When it was copied on 2026-10-25, the working tree and the `HEAD` blob had the same hash.
  It is devdb01 `ml.game_outcome_predictions` joined to the nflverse lines and scores in
  `games`. The predictions come from a single run (`prediction_run_id`
  `509a9a28-2301-461d-a447-db6a977ed851`, model_version 2.0.0), created 2026-02-12
  14:46:17 UTC, after the season had ended. The model is the one Sibyl bundles at
  `src/sibyl/domains/nfl/models/game_outcome_v2/` (byte-identical; that directory's
  `DO_NOT_DEPLOY.md` lists the hashes).
- Columns kept from nflverse: game_id, season, week, game_type, home_team, away_team,
  home_score, away_score, spread_close, total_close, home_moneyline, away_moneyline.
  Columns kept from the model: pred_home_spread (the predicted home margin), pred_total,
  pred_home_win_prob, spread_std, total_std. Dropped: row ids, timestamps, odds prices,
  `vegas_spread` and the `actual_*` columns. The extraction asserts that `vegas_spread`
  equals `spread_close` on all 285 rows and that `actual_*` equal the scores.
- Cross-check against an independent copy of nflverse: for all 285 games, `spread_close`,
  `total_close`, both scores, both moneylines, the teams, `game_type` and `week` equal
  nflverse `games.csv` (`spread_line`, `total_line`, ...) as downloaded by the
  nfl-analytics salvage survey on 2026-10-24. That download has sha256
  `5d882d05c73ab11758cfe70e71e994e50b53e39b974943368dfee500f9a50693`, and the comparison
  found 0 mismatches.
- This file: 25,539 bytes, sha256
  `d797f6b9ae6af54cb3ecff93a358c878814093f45126525086dbe7806db6fff0`.
  `tests/unit/domains/nfl/test_spread_convention.py::test_the_fixture_is_the_extracted_bytes`
  re-derives the hash.

What the tests pin on it, each also derived by a separate script that shares no code with
Sibyl:

| Grading | Games | Result |
|---|---|---|
| nflverse rule, regular season (the backtest's test set) | 272 | 131-140-1, 48.34% |
| the rule `backtest.py` used before 2026-10-25, regular season | 272 | 201/272, 73.90% |
| nflverse rule, all games | 285 | 139-145-1, 48.94% |
| the old rule, all games | 285 | 213/285, 74.74% |
| home cover rate, all games | 284 decided | 144/284, 50.70% |
| spread_close sign vs the moneyline favorite, all games | 284 decided | 284/284 |

The single push is 2025_12_PIT_CHI: Chicago, home and favored by 3 (`spread_close` 3.0),
won 31-28. The old rule graded it as a home cover.

Extraction (`python -I extract.py <source csv> <this csv>`):

```python
import csv, sys
COLUMNS = ["game_id", "season", "week", "game_type", "home_team", "away_team",
           "home_score", "away_score", "spread_close", "total_close",
           "home_moneyline", "away_moneyline",
           "pred_home_spread", "pred_total", "pred_home_win_prob", "spread_std", "total_std"]
src, out = sys.argv[1], sys.argv[2]
with open(src, newline="") as f:
    rows = list(csv.DictReader(f))
assert len(rows) == 285
assert {r["prediction_run_id"] for r in rows} == {"509a9a28-2301-461d-a447-db6a977ed851"}
assert all(r["vegas_spread"] == r["spread_close"] for r in rows)
assert all(r["home_score"] == r["actual_home_score"]
           and r["away_score"] == r["actual_away_score"] for r in rows)
with open(out, "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow([r[c] for c in COLUMNS])
```
