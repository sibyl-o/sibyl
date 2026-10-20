-- nfl_export_results: sandbox table nfl_results (TRAIN settlement of the exported tickers).
-- Tickers of live snapshots of TRAIN games within the same pre-kickoff window as
-- nfl_export_snapshots.sql; results with settled_at < :'as_of' (never fetched_at).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of, (:'window_h')::int AS wh),
g AS (
  SELECT kickoff, (kickoff AT TIME ZONE 'America/New_York')::date kd,
         upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key
  FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end),
t AS (SELECT s.ticker, max(g.kd) kd FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key), p
      WHERE s.source='live' AND s.captured_at < p.as_of
        AND s.observed_at < g.kickoff AND s.observed_at >= g.kickoff - make_interval(hours => p.wh)
      GROUP BY s.ticker)
SELECT r.ticker, r.event_ticker, r.result, r.expiration_value,
       to_char(r.settled_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"') AS settled_at,
       to_char(t.kd,'YYYY-MM-DD') AS kickoff_et_date
FROM nfl_prop_market_results r JOIN t USING (ticker), p
WHERE r.settled_at < p.as_of
ORDER BY r.ticker COLLATE "C"
