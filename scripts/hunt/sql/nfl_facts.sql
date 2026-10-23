-- nfl_facts: NFL props DATA CARD fact rows (TRAIN only), one JSON object per row.
-- Adapted from the PR3 scouting card (cards/nfl_facts.sql, 3 identical-sha runs, 70-74 s;
-- the builder gives this query statement_timeout 300 s).
-- psql variables: :'train_end' last ET kickoff date in TRAIN (inclusive); :'as_of' ingestion
--   cutoff (snapshot captured_at, results settled_at); :'window_h' the sandbox export's
--   pre-kickoff window in hours (the builder's --nfl-window-hours); :'rollup_h' the hours
--   the kept buckets cover (hunt_packets.nfl_rollup_hours of window_h).
-- Quotes: nfl_prop_ladder_snapshots source='live' (hourly; captured_at = hour label,
--   observed_at = the real fetch). The candlestick backfill is excluded (no size).
-- Cluster: game_key joined to games (season 2026, REG) by ET kickoff date + away||home
--   (LA->LAR, JAX->JAC).
-- ttc = hours from observed_at (never captured_at) to kickoff (negative = in-game). Buckets
--   are (lo, hi] hours, the sandbox export's own half-open cut (nfl_export_snapshots.sql:
--   observed_at < kickoff AND observed_at >= kickoff - window_h): a quote AT kickoff
--   (ttc_h = 0) is in-game 'a:<0h', one at exactly kickoff - 24h is in 'd:6-24h'.
-- ttc='*ALL' roll-ups aggregate ONLY in_window quotes (that same predicate, verbatim), so no
--   roll-up mixes in quotes the sandbox does not export (audit #9 ruling a), and only those
--   with ttc_h <= rollup_h, so *ALL is exactly the buckets the builder keeps: a window that
--   cuts through a bucket (12 h through 'd:6-24h') stops the roll-up at that bucket's lo.
--   The per-bucket rows still cover every quote; the builder drops the uncovered buckets
--   and counts them.
-- Legs: YES buys at yes_ask (size yes_ask_size); NO buys at 100-yes_bid (size yes_bid_size);
--   a leg needs displayed size >= 1.
-- lag_*: capture lag observed_at - captured_at (venue last-update time is not stored).
-- Results: filtered on settled_at, NOT fetched_at (the upsert rewrites fetched_at).
-- TRAIN predicate on results (ADR-032 §2): a result is read only for a ticker of a TRAIN game
--   (tt: live snapshots of games with ET kickoff date <= :'train_end'), the nfl_inputs.sql rule.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of, (:'window_h')::int AS wh,
           (:'rollup_h')::int AS rh),
g AS (
  SELECT game_id, kickoff, (kickoff AT TIME ZONE 'America/New_York')::date kd,
         upper(to_char(kickoff AT TIME ZONE 'America/New_York','YYYY-MONDD'))||'-'||
         (CASE away_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE away_team END)||
         (CASE home_team WHEN 'LA' THEN 'LAR' WHEN 'JAX' THEN 'JAC' ELSE home_team END) AS game_key
  FROM games, p WHERE season=2026 AND game_type='REG' AND (kickoff AT TIME ZONE 'America/New_York')::date <= p.train_end),
tt AS (SELECT DISTINCT s.ticker FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key), p
       WHERE s.source='live' AND s.captured_at < p.as_of),
r AS (SELECT ticker, result FROM nfl_prop_market_results, p WHERE settled_at < p.as_of
        AND ticker IN (SELECT ticker FROM tt)),
s AS (
  SELECT s.ticker, s.series, s.game_key, s.observed_at, s.captured_at, s.yes_bid, s.yes_ask, s.yes_bid_size, s.yes_ask_size,
         g.kickoff, g.kd, r.result,
         (s.observed_at < g.kickoff AND s.observed_at >= g.kickoff - make_interval(hours => p.wh)) AS in_window
  FROM nfl_prop_ladder_snapshots s JOIN g USING (game_key) CROSS JOIN p
  LEFT JOIN r USING (ticker)
  WHERE s.source='live' AND s.captured_at < p.as_of),
leg AS (
  SELECT s.*, x.side,
    CASE x.side WHEN 'YES' THEN yes_ask ELSE 100-yes_bid END px,
    CASE x.side WHEN 'YES' THEN yes_ask_size ELSE yes_bid_size END sz,
    CASE WHEN yes_bid>=1 AND yes_ask<=99 AND yes_ask>yes_bid THEN yes_ask-yes_bid END spread,
    extract(epoch FROM (observed_at-captured_at))::int lag_s,
    extract(epoch FROM (kickoff-observed_at))/3600.0 ttc_h
  FROM s CROSS JOIN (VALUES ('YES'),('NO')) x(side)),
b AS (
  SELECT leg.*,
    CASE WHEN px BETWEEN 1 AND 5 THEN '01-05' WHEN px BETWEEN 6 AND 10 THEN '06-10' WHEN px BETWEEN 11 AND 20 THEN '11-20'
         WHEN px BETWEEN 21 AND 40 THEN '21-40' WHEN px BETWEEN 41 AND 60 THEN '41-60' WHEN px BETWEEN 61 AND 80 THEN '61-80'
         WHEN px BETWEEN 81 AND 89 THEN '81-89' WHEN px BETWEEN 90 AND 95 THEN '90-95' WHEN px BETWEEN 96 AND 99 THEN '96-99' END band,
    CASE WHEN ttc_h <= 0 THEN 'a:<0h' WHEN ttc_h <= 1 THEN 'b:0-1h' WHEN ttc_h <= 6 THEN 'c:1-6h'
         WHEN ttc_h <= 24 THEN 'd:6-24h' WHEN ttc_h <= 72 THEN 'e:24-72h' ELSE 'f:>=72h' END ttc,
    (7*px*(100-px) + 9999)/10000 fee1, (70*px*(100-px) + 9999)/10000 fee10_total
  FROM leg WHERE px BETWEEN 1 AND 99 AND sz >= 1),
-- every quote once under its own bucket, and once more under '*ALL' only when in_window and
-- in a kept bucket
k AS (SELECT b.*, ttc AS ttc_k FROM b
      UNION ALL
      SELECT b.*, '*ALL' AS ttc_k FROM b, p WHERE in_window AND ttc_h <= p.rh)
SELECT coalesce(series,'*ALL') AS series, side, band, ttc_k AS ttc,
  count(*) AS n_quotes, count(DISTINCT ticker) AS n_tickers, count(DISTINCT game_key) AS n_clusters,
  count(spread) AS n_two_sided,
  percentile_disc(0.1) WITHIN GROUP (ORDER BY spread) AS sp_p10,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY spread) AS sp_p50,
  percentile_disc(0.9) WITHIN GROUP (ORDER BY spread) AS sp_p90,
  percentile_disc(0.1) WITHIN GROUP (ORDER BY sz) AS sz_p10,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY sz) AS sz_p50,
  percentile_disc(0.9) WITHIN GROUP (ORDER BY sz) AS sz_p90,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY lag_s) AS lag_p50,
  percentile_disc(0.99) WITHIN GROUP (ORDER BY lag_s) AS lag_p99,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY fee1) AS fee1_p50,
  round(percentile_disc(0.5) WITHIN GROUP (ORDER BY fee10_total)/10.0,1) AS fee10_pc_p50,
  count(*) FILTER (WHERE result IN ('yes','no')) AS n_settled_quotes,
  count(DISTINCT ticker) FILTER (WHERE result IN ('yes','no')) AS n_settled_tickers,
  round(avg(CASE WHEN result IN ('yes','no') THEN ((result='yes') = (side='YES'))::int END)::numeric,4) AS side_win_rate_q,
  round(avg(CASE WHEN result IN ('yes','no') THEN px END)::numeric,2) AS mean_px_settled,
  to_char(max(kd),'YYYY-MM-DD') AS max_cluster_date
FROM k
GROUP BY GROUPING SETS ((series, side, band, ttc_k), (side, band, ttc_k))
ORDER BY coalesce(series,'*ALL') COLLATE "C", side COLLATE "C", band COLLATE "C", ttc_k COLLATE "C"
