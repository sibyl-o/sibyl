-- wx_inputs: input-drift digests for the weather TRAIN inputs (recorded in the data card).
-- Two builds with equal digests read the same rows; a differing digest means the database
-- moved below as_of (e.g. a later quarantine), not that the builder is nondeterministic.
-- Target date: ticker segment 2 parsed as YYMONDD only when it has that shape (else NULL,
--   so the row fails the TRAIN predicate and is excluded).
-- TRAIN only (PR3 review fix: the first draft counted every weather venue_determination row
--   fetched before as_of, holdout target dates included): BOTH the ledger cohort and the
--   venue_determination rows carry the target-date predicate. max_cluster_date is the later
--   of their max target dates; the builder refuses the packet when it is after train_end.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
c AS (SELECT count(*) n, md5(string_agg(prediction_id::text||'|'||quarantined::text||'|'||coalesce(quote_bid_cents::text,'')||'|'||
               coalesce(quote_ask_cents::text,'')||'|'||coalesce(to_char(quote_observed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US'),''),
               ',' ORDER BY prediction_id)) d,
             max(CASE WHEN split_part(contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(contract_id,'-',2),'YYMONDD') END) td
      FROM alpha_event_ledger, p
      WHERE domain='weather' AND strategy='weather_baseline' AND NOT is_backtest AND created_at < p.as_of
        AND (CASE WHEN split_part(contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(contract_id,'-',2),'YYMONDD') END) <= p.train_end),
vd AS (SELECT count(*) n, to_char(max(fetched_at) AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US') mx,
              max(CASE WHEN split_part(requested_ticker,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(requested_ticker,'-',2),'YYMONDD') END) td
       FROM venue_determination, p WHERE domain='weather' AND fetched_at < p.as_of
         AND (CASE WHEN split_part(requested_ticker,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(requested_ticker,'-',2),'YYMONDD') END) <= p.train_end)
SELECT c.n AS wx_cohort_rows, c.d AS wx_cohort_md5, vd.n AS vd_weather_rows, vd.mx AS vd_weather_max_fetched_at,
       to_char(greatest(c.td, vd.td),'YYYY-MM-DD') AS max_cluster_date
FROM c, vd
