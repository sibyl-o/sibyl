-- nfl_export_snapshots: sandbox table nfl_snapshots (TRAIN live ladder snapshots, PRE-KICKOFF).
-- source='live' rows of TRAIN games (ET kickoff date <= :'train_end'), captured_at < :'as_of',
-- cut at kickoff on observed_at (observed_at < kickoff, never captured_at) and restricted to
-- the last :'window_h' hours before kickoff (default 24): the full pre-kickoff history is
-- ~2.5M rows, the 24 h window ~0.6M (scouting nfl_facts ttc buckets). No result column.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of, (:'window_h')::int AS wh),
g AS (
  SELECT kickoff,
         upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key
  FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end)
SELECT s.ticker, s.series, s.stat, s.player_key, s.game_key, s.floor_strike,
       to_char(s.observed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS observed_at,
       to_char(s.captured_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"') AS captured_at,
       floor(extract(epoch FROM (g.kickoff - s.observed_at))/60.0)::int AS mins_to_kickoff,
       s.yes_bid, s.yes_ask, s.yes_bid_size, s.yes_ask_size, s.last_price, s.volume, s.open_interest
FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key), p
WHERE s.source='live' AND s.captured_at < p.as_of
  AND s.observed_at < g.kickoff AND s.observed_at >= g.kickoff - make_interval(hours => p.wh)
ORDER BY s.ticker COLLATE "C", s.observed_at
