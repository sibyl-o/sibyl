-- wx_facts: weather DATA CARD fact rows (TRAIN only), one JSON object per row.
-- Adapted from the PR3 scouting card (cards/wx_facts.sql, 2 identical-sha runs).
-- psql variables (bound with -v, never interpolated by the builder):
--   :'train_end'  last target date in TRAIN (inclusive), YYYY-MM-DD
--   :'as_of'      ingestion cutoff for every source row (ledger created_at, vd fetched_at)
-- Quotes: alpha_event_ledger strategy='weather_baseline' record-only cohort (raw YES touch).
-- Settlement: latest venue_determination row per requested_ticker with fetched_at < as_of.
-- TRAIN predicate on venue_determination too (ADR-032 §2): v reads only tickers whose
--   target date is <= :'train_end' (the wx_inputs.sql rule).
-- Side legs: YES buys at ask; NO buys at 100-bid. Band on the side's own ask. Size: NOT STORED.
-- ttc = hours from quote_observed_at to the end of the target day in local STANDARD time
--   (offsets CHI -6, DEN -7, LAX -8, MIA -5, NY -5) [UNVERIFIED: climate-day text not stored].
-- Fee (alpha_event_ledger.kalshi_fee_cents): ceil(7*C*p*(100-p)/10000), integer arithmetic.
-- Excluded: quarantined rows; quotes observed AFTER predicted_at (look-ahead, "late"); quotes
--   observed more than :'max_quote_age_s' (120 s, hunt_spec.QUOTE_MAX_AGE_S_DEFAULT) before
--   predicted_at ("stale": e.g. an hours-old substitute quote, F1). wx_coverage.sql counts both.
-- percentile_disc only; rates round(x,4); cent means round(x,2); fee per contract round(x,1).
-- max_cluster_date: the builder refuses the packet when any row's value is after train_end.
-- Target date: ticker segment 2 parsed as YYMONDD only when it has that shape (else NULL,
--   so the row fails the TRAIN predicate and is excluded).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of,
                  make_interval(secs => (:'max_quote_age_s')::int) AS max_age),
off AS (SELECT * FROM (VALUES ('KXHIGHCHI',6),('KXHIGHDEN',7),('KXHIGHLAX',8),('KXHIGHMIA',5),('KXHIGHNY',5)) o(series,h)),
raw AS (
  SELECT a.contract_id t, split_part(a.contract_id,'-',1) series,
         (CASE WHEN split_part(a.contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(a.contract_id,'-',2),'YYMONDD') END) td,
         a.predicted_at, a.quote_observed_at qo, a.quote_bid_cents::int bid, a.quote_ask_cents::int ask, a.quarantined
  FROM alpha_event_ledger a, p
  WHERE a.domain='weather' AND a.strategy='weather_baseline' AND NOT a.is_backtest AND a.created_at < p.as_of
    AND (CASE WHEN split_part(a.contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(a.contract_id,'-',2),'YYMONDD') END) <= p.train_end),
q AS (SELECT r.*, (r.bid>=1 AND r.ask<=99 AND r.ask>r.bid) two_sided FROM raw r, p
      WHERE NOT r.quarantined AND r.bid IS NOT NULL AND r.ask IS NOT NULL AND r.qo <= r.predicted_at
        AND r.predicted_at - r.qo <= p.max_age),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, venue_result
      FROM venue_determination, p WHERE domain='weather' AND fetched_at < p.as_of
        AND (CASE WHEN split_part(requested_ticker,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(requested_ticker,'-',2),'YYMONDD') END) <= p.train_end
      ORDER BY requested_ticker, fetched_at DESC, determination_id),
leg AS (
  SELECT q.*, s.side, CASE s.side WHEN 'YES' THEN q.ask ELSE 100-q.bid END px,
         CASE WHEN q.two_sided THEN q.ask-q.bid END spread,
         extract(epoch FROM (q.predicted_at - q.qo))::int age_s,
         extract(epoch FROM (((q.td + 1)::timestamp + make_interval(hours=>o.h)) AT TIME ZONE 'UTC' - q.qo))/3600.0 ttc_h,
         v.venue_result vr
  FROM q JOIN off o USING (series) CROSS JOIN (VALUES ('YES'),('NO')) s(side)
  LEFT JOIN v ON v.t=q.t),
b AS (
  SELECT leg.*,
    CASE WHEN px BETWEEN 1 AND 5 THEN '01-05' WHEN px BETWEEN 6 AND 10 THEN '06-10' WHEN px BETWEEN 11 AND 20 THEN '11-20'
         WHEN px BETWEEN 21 AND 40 THEN '21-40' WHEN px BETWEEN 41 AND 60 THEN '41-60' WHEN px BETWEEN 61 AND 80 THEN '61-80'
         WHEN px BETWEEN 81 AND 89 THEN '81-89' WHEN px BETWEEN 90 AND 95 THEN '90-95' WHEN px BETWEEN 96 AND 99 THEN '96-99' END band,
    CASE WHEN ttc_h < 0 THEN 'a:<0h' WHEN ttc_h < 6 THEN 'b:0-6h' WHEN ttc_h < 12 THEN 'c:6-12h'
         WHEN ttc_h < 24 THEN 'd:12-24h' WHEN ttc_h < 48 THEN 'e:24-48h' ELSE 'f:>=48h' END ttc,
    (7*px*(100-px) + 9999)/10000 fee1, ((70*px*(100-px) + 9999)/10000) fee10_total
  FROM leg WHERE px BETWEEN 1 AND 99)
SELECT coalesce(series,'*ALL') AS series, side, band, coalesce(ttc,'*ALL') AS ttc,
  count(*) AS n_quotes, count(DISTINCT t) AS n_tickers, count(DISTINCT series||'|'||td) AS n_clusters,
  count(spread) AS n_two_sided,
  percentile_disc(0.1) WITHIN GROUP (ORDER BY spread) AS sp_p10,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY spread) AS sp_p50,
  percentile_disc(0.9) WITHIN GROUP (ORDER BY spread) AS sp_p90,
  percentile_disc(0.1) WITHIN GROUP (ORDER BY age_s) AS age_p10,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY age_s) AS age_p50,
  percentile_disc(0.9) WITHIN GROUP (ORDER BY age_s) AS age_p90,
  percentile_disc(0.5) WITHIN GROUP (ORDER BY fee1) AS fee1_p50,
  round(percentile_disc(0.5) WITHIN GROUP (ORDER BY fee10_total)/10.0,1) AS fee10_pc_p50,
  -- OUTCOME-REVEALING (class O): TRAIN settlement of the side bought
  count(*) FILTER (WHERE vr IN ('yes','no')) AS n_settled_quotes,
  count(DISTINCT t) FILTER (WHERE vr IN ('yes','no')) AS n_settled_tickers,
  round(avg(CASE WHEN vr IN ('yes','no') THEN ((vr='yes') = (side='YES'))::int END)::numeric,4) AS side_win_rate_q,
  round(avg(CASE WHEN vr IN ('yes','no') THEN px END)::numeric,2) AS mean_px_settled,
  to_char(max(td),'YYYY-MM-DD') AS max_cluster_date
FROM b
GROUP BY GROUPING SETS ((series, side, band, ttc), (series, side, band), (side, band, ttc), (side, band))
ORDER BY coalesce(series,'*ALL') COLLATE "C", side COLLATE "C", band COLLATE "C", coalesce(ttc,'*ALL') COLLATE "C"
