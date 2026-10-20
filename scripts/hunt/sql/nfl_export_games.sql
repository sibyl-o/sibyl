-- nfl_export_games: sandbox table nfl_games (TRAIN games: season 2026 REG, ET kickoff date
-- <= :'train_end'). No score or odds column is exported.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of)
SELECT upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key,
       game_id, week, away_team, home_team,
       to_char(kickoff AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"') AS kickoff,
       to_char((kickoff AT TIME ZONE 'America/New_York')::date,'YYYY-MM-DD') AS kickoff_et_date
FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end
ORDER BY game_id COLLATE "C"
