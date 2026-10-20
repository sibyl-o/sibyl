-- wx_export_quotes: sandbox table wx_quotes (TRAIN cohort quotes; no outcome column).
-- One row per non-quarantined weather_baseline ledger row with a touch, target date
-- <= :'train_end', created_at < :'as_of', and the quote observed at or before the decision and
-- at most :'max_quote_age_s' (120 s) before it (the late and stale rows the data card excludes
-- are excluded here too; the builder re-checks every exported row).
-- Timestamps are UTC ISO text; ttc_h as in wx_facts.sql (local standard time day end).
-- Target date: ticker segment 2 parsed as YYMONDD only when it has that shape (else NULL,
--   so the row fails the TRAIN predicate and is excluded).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of,
                  make_interval(secs => (:'max_quote_age_s')::int) AS max_age),
off AS (SELECT * FROM (VALUES ('KXHIGHCHI',6),('KXHIGHDEN',7),('KXHIGHLAX',8),('KXHIGHMIA',5),('KXHIGHNY',5)) o(series,h)),
q AS (
  SELECT a.prediction_id::text AS prediction_id, a.contract_id AS ticker,
         split_part(a.contract_id,'-',1)||'-'||split_part(a.contract_id,'-',2) AS event_ticker,
         split_part(a.contract_id,'-',1) AS series,
         (CASE WHEN split_part(a.contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(a.contract_id,'-',2),'YYMONDD') END) AS td,
         a.predicted_at, a.quote_observed_at AS qo, a.quote_bid_cents::int AS yes_bid, a.quote_ask_cents::int AS yes_ask
  FROM alpha_event_ledger a, p
  WHERE a.domain='weather' AND a.strategy='weather_baseline' AND NOT a.is_backtest AND a.created_at < p.as_of
    AND NOT a.quarantined AND a.quote_bid_cents IS NOT NULL AND a.quote_ask_cents IS NOT NULL
    AND a.quote_observed_at <= a.predicted_at AND a.predicted_at - a.quote_observed_at <= p.max_age
    AND (CASE WHEN split_part(a.contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(a.contract_id,'-',2),'YYMONDD') END) <= p.train_end)
SELECT q.prediction_id, q.ticker, q.event_ticker, q.series, to_char(q.td,'YYYY-MM-DD') AS target_date,
       to_char(q.predicted_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS predicted_at,
       to_char(q.qo AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS quote_observed_at,
       q.yes_bid, q.yes_ask,
       extract(epoch FROM (q.predicted_at - q.qo))::int AS quote_age_s,
       round((extract(epoch FROM (((q.td + 1)::timestamp + make_interval(hours=>o.h)) AT TIME ZONE 'UTC' - q.qo))/3600.0)::numeric, 3)::float8 AS ttc_h
FROM q JOIN off o USING (series)
ORDER BY q.prediction_id COLLATE "C"
