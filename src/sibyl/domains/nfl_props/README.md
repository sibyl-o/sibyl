# NFL Player-Prop Observer (nfl_props)

Record-only observer for Kalshi NFL player-prop markets (spec
`docs/superpowers/specs/2026-08-29-nfl-player-props-design.md`, Phase 0). It
parses the ladder-of-binaries ticker grammar, resolves players to `gsis_id`,
captures every open rung's real two-sided quote hourly, backfills settled
history inside Kalshi's retention window, and scores parameter-free baselines
against the market. **It is deliberately NOT registered as a trading
domain** — no `plugin.py`, no `cli/factory.py` entry, no paper book, no
ledger wiring. Pre-registration: `docs/preregistration/2026-09-nfl-props-observer.md`.

## Why it exists

Kalshi lists NFL player props (passing/rushing/receiving yards, receptions,
TDs) as ladders of independent binary `greater` contracts, not the
moneyline/spread/total markets `domains/nfl/` already trades. Before betting
real signal on them, the plan is: observe → archive → score cheap baselines
→ pre-register a gate → decide GO/STOP on paired reads, never at signal
time. This package is the observe/archive/score half; nothing here places an
order.

## Components

| File | Purpose |
|------|---------|
| `parser.py` | `NFLPropsContractParser` (`ContractParser`) + `parse_prop_ticker` + `PropTicker`: regex grammar for `KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350` → series/stat/season/game_date/teams/game_key/event_ticker/player_key/team/jersey/surname/rung/floor_strike. Season rollover for Jan/Feb tickers (playoffs belong to the prior autumn's season); ambiguous team-code splits (e.g. `LA`/`LAC`) are flagged `team_ambiguous` and left to `players.py`. |
| `series.py` | `PropSeries` + `load_series()` + `series_for_season()`: loads the season-scoped series allow-list from `configs/nfl_props_series.toml` (fail-closed — malformed or duplicate rows raise). A KXNFL* series with player-shaped tickers that is NOT in this allow-list is invisible to the observer by design (tickers churn season to season, e.g. `KXNFLANYTD`→`KXNFLTD`). |
| `players.py` | `PlayerResolver` + `match_roster_rows` + `_surname_key`: `(team, jersey, surname)` → `gsis_id` via `rosters_weekly` (`SELECT DISTINCT ON (gsis_id) … ORDER BY gsis_id, week DESC` — the latest `week` present for that `(season, team)`; the ticker's `game_date` is NOT used). Exact surname match after generational-suffix stripping at a word boundary (`Walker III` → `WALKER`, never `WALKERI`; `Petrov` stays `PETROV`, never truncated), jersey compared as strings, first-initial required when a first name exists. Collisions and misses **fail closed** — never fuzzy-matched — and are logged via `store.write_unresolved`. |
| `ladder.py` | `Ladder` (frozen dataclass, PAVA-monotone exceedance) + `market_ladder_from_quotes` (Kalshi bid/ask → PAVA mids) + `ladder_from_probs` (probability pairs → PAVA, for the sportsbook path with no bid/ask) + `eligible` (≥4 two-sided rungs, spread ≤20¢) + `to_masses` + `mean_threshold_brier` (the gate metric) + `ladder_crps` (diagnostic, via `monitoring/weather_crps.weather_crps`). |
| `baselines.py` | Parameter-free `ExceedanceModel`s scored against the market ladder: `empirical_player` (shrunk trailing-history lognormal, position-prior shrunk), `empirical_count` (Poisson, for receptions/TDs), `sportsbook_anchor` (lognormal anchored to a de-vigged sportsbook line). No learned parameters — these exist to give the pre-registered gate something cheap to beat before any model is trained (Phase 1). |
| `store.py` | Typed rows (`LadderSnapshot`, `MarketResult`) + idempotent PG writers (`write_snapshots`, `write_results`, `write_unresolved`) against migration 064's tables. Writers take any `db` with `get_connection()` so tests inject a fake; nothing here opens its own connection. `write_snapshots` uses one `execute_values` statement so `cur.rowcount` is the TRUE number of rows inserted (a re-run that conflicts on every row returns 0 — load-bearing for the capture script's exit-2 detection). |
| `box_score_ddl.py` | The frozen DDL for `player_game_stats_v`/`player_game_stats` (`PLAYER_GAME_STATS_VIEW_SQL`, `PLAYER_GAME_STATS_MATVIEW_SQL`, pinned byte-equal to migration 065 by test) + `ensure_player_game_stats` (idempotent create) + `refresh_player_game_stats` (ensure → `REFRESH MATERIALIZED VIEW CONCURRENTLY`). Migration 065 is a no-op on a database without the R-owned `plays`/`games`, so this is what creates the box score on the first `sibyl ingest nfl`. |
| `__init__.py` | Package docstring only — no re-exports, no side effects at import time. |

**Not in this package:** `configs/nfl_props_series.toml` (top-level configs
dir, not `domains/nfl_props/`, so it follows the repo's config convention);
`scripts/capture_nfl_prop_ladders.py` / `scripts/backfill_nfl_prop_history.py`
/ `scripts/score_nfl_prop_history.py` (drivers, not domain logic); migrations
064/065 (`migrations/versions/`).

## Data flow

```
Kalshi public API (KXNFLPASSYDS/RECYDS/RSHYDS/REC/PASSTDS/TD/ANYTD)
        │
        ▼ hourly, sibyl-nfl-props-capture.timer
scripts/capture_nfl_prop_ladders.py
        │  parser.parse_prop_ticker → players.PlayerResolver.resolve
        ▼
store.write_snapshots ──────────────► nfl_prop_ladder_snapshots (source='live')
        │  TWO stamps per row: `captured_at` is the hour-truncated BUCKET that makes a
        │  re-run inside the hour conflict instead of duplicate (it is the PK), and
        │  `observed_at` is the real instant the quote was read. The timer fires at :07,
        │  so a 15:07:30 quote buckets to 15:00:00 — only `observed_at` may be compared
        │  to an anchor cutoff. Candlestick rows carry the candle close in both.
        │
        │  results sweep (same run): a ticker with no terminal result whose latest
        │  live snapshot is >3h old (SWEEP_QUIET_HOURS — it dropped off the open
        │  list, so it closed) is polled until result≠'' or 45 days elapse; a 404
        │  writes the terminal result='rotated_out'
        ▼
store.write_results ────────────────► nfl_prop_market_results

        (separately, weekly) sibyl-nfl-props-backfill.timer --resume
scripts/backfill_nfl_prop_history.py
        │  settled events still inside Kalshi's ~2-3 month retention window
        │  → hourly candlesticks per market (source='candlestick')
        ▼
store.write_snapshots / write_results (same tables, same schema)

migrations/versions/065_player_game_stats.py
        plays ⋈ games → player_game_stats_v (VIEW) → player_game_stats (MATVIEW,
        refreshed by `sibyl ingest nfl all` right after ingest_pbp.R)
        — migration 065 is a NO-OP on a database without plays/games (fresh dev/CI);
        that same refresh hook (box_score_ddl.refresh_player_game_stats) creates the
        view+matview on the first ingest, so the DDL lives in both places, pinned equal by test
        │
        ▼
scripts/score_nfl_prop_history.py
        reads BOTH snapshot sources and picks one per ticker: candlestick when the
        ticker has any candlestick row, else live (preferred_source_rows) — the
        in-season ladders only ever exist as source='live'
        anchor_snapshot (per TICKER, its last snapshot with observed_at ≤ T-2h/T-24h
        before kickoff — a mixed-grid ladder is assembled, not truncated to the
        ladder-wide max; the per-row anchor_spread_seconds says how wide it was)
        → ladder.market_ladder_from_quotes / ladder_from_probs
        → baselines.{empirical_player,empirical_count,sportsbook_anchor}
        → ladder.mean_threshold_brier / ladder_crps vs player_game_stats realized value
        → game-cluster bootstrap CI, executable_ev
        → reports/nfl_props/paired_read_*.json (paired-read scorer output)
```

Unresolved players fail closed into `nfl_props_unresolved_players`
(migration 064) rather than being fuzzy-matched or silently dropped, so a
roster gap shows up as a row an operator can look at, not a NULL that
disappears into an average.

## Operative thresholds & gotchas

- **Not a routed domain.** `NFLPropsContractParser` is not wired into
  `cli/factory.py`'s parser chain and no paper config references
  `nfl_props`. If a future phase registers it, it must sit AHEAD of `nfl` in
  parser precedence — `nfl`'s `NFL_PREFIXES`/`can_handle` currently `.startswith("KXNFL")`
  and would otherwise claim every prop ticker and fail to parse it.
- **Kalshi prop team codes ≠ nflreadr codes for 2 clubs.** Kalshi prop tickers spell
  Jacksonville `JAC` and the Rams `LAR`, but Washington `WAS`, the nflreadr form (gmk
  2026-10-19: 0 of 120 prop game_keys use `WSH`, 7 use `WAS`). `KALSHI_TEAM_CODES =
  VALID_TEAMS | {"JAC", "WSH"}` in `parser.py` keeps `WSH` accepted defensively;
  `players.py` converts via `sibyl.domains.nfl.teams.team_for_db` before querying
  `rosters_weekly`. The odds writer (`teams.FULL_NAME_TO_CODE`) stamps `WSH`, so a
  sportsbook game_key joins a Kalshi one for Washington only through
  `scripts/score_nfl_prop_history.py::kickoff_index`, which indexes both spellings.
- **`rosters_weekly` is not weekly** (spec risk #5) — it holds ~4-6 season
  snapshots, not one per week. `PlayerResolver` resolves against the LATEST
  `week` in the ticker's season for that team (`_ROSTER_SQL` is
  `SELECT DISTINCT ON (gsis_id) … ORDER BY gsis_id, week DESC`); it does not
  compare against the ticker's `game_date` at all. So a mid-season trade or
  practice-squad call-up is applied to EVERY ticker of that season, earlier
  games included, and a player who left the team can stop resolving for games
  he actually played. `ingest_bulk.R:127` calling `nflreadr::load_rosters`
  instead of `load_rosters_weekly` is a tracked follow-up (TODOS `NFLP-2`),
  not fixed here.
- **Kalshi's LIVE API drops settled markets ~2-3 months after settlement**
  (verified 2026-08-29), but their RESULTS are kept in the venue's archive,
  `/trade-api/v2/historical/markets` (corrected 2026-09-30: a 2025 prop,
  `KXNFLPASSYDS-25DEC14LACKC-LACJHERBERT10-175`, is 404 live and `finalized`
  with its `result` there; `docs/adr/evidence/2026-09-30-kalshi-archive.md`).
  The archive holds each market's final state, not its quotes. So this
  observer and its weekly backfill are our record of prop QUOTE history.
  Whether the venue keeps price history for archived markets was not
  checked. `nfl_prop_market_results` is our capture of each `result`; the
  archive can confirm it later. `RESULT_STALE_DAYS = 45` in the capture
  script's results sweep still pages 15+ days before the live window closes.
- **`--resume` is required on the weekly backfill unit.** Without it, a
  fully-caught-up re-run reprocesses every already-settled market, and
  `write_snapshots`'s conflict clause makes every identical insert a no-op —
  `exit_code()` reads zero new candle rows against nonzero listed events as
  the market-rotation detection signature and exits 2. `--resume` skips
  tickers that already have the backfill's OWN output — at least one
  `source='candlestick'` row in `nfl_prop_ladder_snapshots` **with a non-NULL
  `gsis_id`** — and counts them as `skipped` work (Ruling 16: keying on
  `nfl_prop_market_results` would mark every in-season market done the hour the
  live sweep settled it, so no candlesticks were ever written and the paired
  read scored nothing; Ruling 30: an archived ticker whose player never
  resolved must stay a candidate, and the upsert repairs its `gsis_id` in
  place on the retry).
- **The snapshot upsert is `DO UPDATE`, but only to REPAIR a NULL `gsis_id`**
  (`WHERE nfl_prop_ladder_snapshots.gsis_id IS NULL AND EXCLUDED.gsis_id IS NOT
  NULL`). PostgreSQL counts a `DO UPDATE` row in `rowcount`, so an
  unconditional `SET` would make a same-hour re-run report rows written and the
  capture's exit-2 dead-producer detection could never fire. With the clause,
  `rowcount` = inserts + repairs and an identical re-run still returns 0.
- **Exit codes are DETECTIONS, not just errors.** Both
  `capture_nfl_prop_ladders.py` and `backfill_nfl_prop_history.py` use exit 2
  for "ran clean but wrote nothing" (parser/config drift, or the Kalshi
  rotation signature) — distinct from exit 1, BREAKAGE: the API/DB was
  unreachable, or (Ruling 29) the capture's results sweep could not read one or
  more tickers (`CaptureStats.sweep_errors`). Breakage outranks detection in
  both scripts. A healthy timer with an empty write must not look green — and a
  sweep that failed on every ticker must not look green either, which is
  exactly what it did while its errors were logged and then dropped.
- **`touchdowns` in `player_game_stats`** = `rushing_tds + receiving_tds`
  only. `plays` has no `td_player_id`, so return/fumble-recovery TDs are
  unattributable — a known, documented gap (migration 065), not a bug to
  chase here.
- **Scalar settlement.** Kalshi settles a prop to the fair market price
  before kickoff when the player is active but never takes a snap
  (`result="scalar"`); the inactive-player rule is not in `rules_secondary`
  at all. Scalar-settled ladders are excluded from the gate metric and
  counted separately (the "scalar-void investigation," spec P0-8) — do not
  fold them into a Brier/CRPS average.
- **`Ladder` needs ≥2 rungs with strictly ascending thresholds** — a ladder
  with fewer than 2 threshold-distinct rungs (post-dedupe) is `None`, not an
  exception; every caller that reduces quotes/probabilities to a `Ladder`
  must handle that `None`.

## Deploy notes (gmk)

Run BEFORE `alembic upgrade head`:

- **Kneel/spike census** — migration 065's base CTE keeps `qb_kneel`/`qb_spike`
  rows (official box scores count kneels as negative rushing yards and spikes as
  pass attempts; Ruling 20). Confirm the corpus actually carries those play types
  before trusting the rushing-yards column:

  ```sql
  SELECT play_type, count(*), sum(rushing_yards) FROM plays WHERE qb_kneel GROUP BY 1;
  ```

  (`plays.qb_kneel` is BOOLEAN in `src/sibyl/domains/nfl/ingestion/schema.sql`, so
  the predicate is bare — `qb_kneel = 1` is a type error in PostgreSQL.) Expect
  ~450 rows / ≈ −480 yards per season, all with `play_type = 'qb_kneel'`. Zero
  rows means the ingest is older than the column and the kneel semantics are
  untested against this database.

- **`player_game_stats_pk` is UNIQUE on `(gsis_id, game_id)`, but the `keys` CTE
  it sits over groups on `(gsis_id, game_id, season, week, team, opponent)`** — a
  player who appears under two `posteam` values in one game yields two rows, and
  `CREATE UNIQUE INDEX` then fails mid-migration. This must return 0 rows:

  ```sql
  SELECT gsis_id, game_id, count(*) FROM player_game_stats_v GROUP BY 1,2 HAVING count(*) > 1;
  ```

- **The empty-slate detection is season-gated in CODE (Ruling 32).** Out of
  season no NFL prop series lists any market, so `markets == 0` every hour;
  before this, that was exit 2 by design and — with the unit's
  `OnFailure=sibyl-alert@%N.service` — an hourly page for ~7 months. `exit_code`
  now takes `in_season`, answered by `_in_season(db, now)` from a kickoff in
  `games` within `IN_SEASON_LOOKAHEAD_DAYS = 7`: off season the empty slate
  WARNs and exits 0, in season it stays a 2. The signal the unit exists for is
  preserved (a series-ticker rename in September still fires) without muting the
  alarm for seven months. `markets > 0 and written == 0` remains a 2 in either
  season — that is drift no calendar explains. Leaving the timer ENABLED
  year-round is now the intended posture: it is also what runs the results
  sweep, which has settlements to harvest after the season ends.

- **TimescaleDB ≥ 2.13** — migration 064 builds its hypertables with the
  `by_range()` dimension builder, which older releases do not have:

  ```sql
  SELECT extversion FROM pg_extension WHERE extname = 'timescaledb';
  ```

## See also

- Design spec: `docs/superpowers/specs/2026-08-29-nfl-player-props-design.md`
  (§3.1 components, §6 measurement/gate, §8 phasing, §9 risks, Appendix A
  verified facts).
- Pre-registration: `docs/preregistration/2026-09-nfl-props-observer.md`.
- `docs/KEY_CLASSES.md` "nfl_props" heading for the class-level catalog.
- `src/sibyl/domains/nfl/README.md` — the moneyline/spread/total NFL plugin
  this package deliberately does not touch, but whose data layer (`plays`,
  `rosters_weekly`, `games`) `player_game_stats` and `PlayerResolver` both
  read.
- `src/sibyl/monitoring/weather_crps.py` — the CRPS scorer this package
  reuses (`ladder.ladder_crps`); wiring it into the scoreboard as
  `crps_domains=("weather", "nfl_props")` is a tracked follow-up (TODOS
  `NFLP-3`).
