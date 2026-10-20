-- nfl_inputs: input-drift digest for the NFL TRAIN results (recorded in the data card).
-- nfl_prop_market_results is UPSERTED; settled_at is COALESCE-preserved, fetched_at is not read.
-- TRAIN only (PR3 review fix: the first draft digested EVERY result settled before as_of,
--   holdout games included): a result counts only when its ticker has a live snapshot of a
--   TRAIN game (season 2026 REG, ET kickoff date <= :'train_end'), the same cluster rule as
--   nfl_facts.sql. max_cluster_date is that game's ET kickoff date; the builder refuses the
--   packet when it is after train_end.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
g AS (
  SELECT (kickoff AT TIME ZONE 'America/New_York')::date kd,
         upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key
  FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end),
t AS (SELECT s.ticker, max(g.kd) kd FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key), p
      WHERE s.source='live' AND s.captured_at < p.as_of GROUP BY s.ticker)
SELECT count(*) AS nfl_results_rows,
       md5(string_agg(r.ticker||'|'||r.result||'|'||coalesce(to_char(r.settled_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US'),''),
           ',' ORDER BY r.ticker COLLATE "C")) AS nfl_results_md5,
       to_char(max(t.kd),'YYYY-MM-DD') AS max_cluster_date
FROM nfl_prop_market_results r JOIN t USING (ticker), p WHERE r.settled_at < p.as_of
