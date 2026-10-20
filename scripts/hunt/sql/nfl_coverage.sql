-- nfl_coverage: NFL props DATA CARD coverage (X of N) per series, TRAIN games only.
-- Adapted from cards/nfl_coverage.sql ('T' rows).
-- TRAIN predicate on results (ADR-032 §2): r reads only tickers of TRAIN games (t).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
g AS (
  SELECT (kickoff AT TIME ZONE 'America/New_York')::date kd,
         upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key
  FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end),
t AS (SELECT s.ticker, s.series, max(g.kd) kd FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key), p
      WHERE s.source='live' AND s.captured_at < p.as_of GROUP BY s.ticker, s.series),
r AS (SELECT ticker, result FROM nfl_prop_market_results, p WHERE settled_at < p.as_of
        AND ticker IN (SELECT ticker FROM t))
SELECT coalesce(series,'*ALL') AS series, count(*) AS tickers_train,
       count(*) FILTER (WHERE r.result IN ('yes','no')) AS settled_yn,
       count(*) FILTER (WHERE r.result='scalar') AS scalar,
       count(*) FILTER (WHERE r.ticker IS NULL) AS no_result_row,
       to_char(max(kd),'YYYY-MM-DD') AS max_cluster_date
FROM t LEFT JOIN r USING (ticker) GROUP BY ROLLUP (series) ORDER BY coalesce(series,'*ALL') COLLATE "C"
