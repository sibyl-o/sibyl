-- nfl_terms: NFL props TERMS CARD rows (outcome-blind: rules text only, no result column read).
-- Source: nfl_prop_market_terms (migration 075), the venue's rules_primary / rules_secondary
--   verbatim, one row per (ticker, text version). EVERY version first observed before
--   :'as_of' is returned (observed_at < as_of); the builder keeps the LATEST per ticker by
--   (observed_at, rules_sha256) and re-applies the as_of bound in Python.
-- Scope: tickers of TRAIN games only, the nfl_coverage.sql rule: a ticker with a live ladder
--   snapshot captured before :'as_of' whose game_key joins games (season 2026 REG, ET kickoff
--   date <= :'train_end'). td is that game's ET kickoff date (the cluster date).
-- floor_strike: the ticker's live snapshots' floor_strike (min, with the distinct count), so
--   the builder can check the text's "N+" against floor_strike = N - 0.5.
-- The builder normalizes the text (player, teams, date, N) only to GROUP tickers into
--   templates, and quotes the raw text of the first ticker (COLLATE "C") of each template.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
g AS (
  SELECT (kickoff AT TIME ZONE 'America/New_York')::date kd,
         upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key
  FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end),
t AS (SELECT s.ticker, s.series, max(g.kd) kd, min(s.floor_strike) fs, count(DISTINCT s.floor_strike) n_fs
      FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key), p
      WHERE s.source='live' AND s.captured_at < p.as_of GROUP BY s.ticker, s.series)
SELECT t.series, m.ticker, m.event_ticker, to_char(t.kd,'YYYY-MM-DD') AS td,
       to_char(m.observed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS observed_at,
       m.rules_sha256, t.fs AS floor_strike, t.n_fs AS n_floor_strikes,
       m.rules_primary, m.rules_secondary
FROM nfl_prop_market_terms m JOIN t USING (ticker), p
WHERE m.observed_at < p.as_of
ORDER BY m.ticker COLLATE "C", m.observed_at, m.rules_sha256
