-- wx_coverage: weather DATA CARD coverage (X of N) and exclusion ledger, TRAIN rows only.
-- Adapted from cards/wx_coverage.sql; the post-train_end row count is NOT read.
-- TRAIN predicate on venue_determination too (ADR-032 §2): v reads only tickers whose
--   target date is <= :'train_end' (the wx_inputs.sql rule).
-- Quote exclusions (F1), X of N with N = train_quote_n (non-quarantined rows with a touch):
--   train_quote_late  = quote observed after predicted_at, or not observed at all;
--   train_quote_stale = observed at/before predicted_at but more than :'max_quote_age_s' before.
-- Target date: ticker segment 2 parsed as YYMONDD only when it has that shape (else NULL,
--   so the row fails the TRAIN predicate and is excluded).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of,
                  make_interval(secs => (:'max_quote_age_s')::int) AS max_age),
raw AS (
  SELECT a.contract_id t, split_part(a.contract_id,'-',1) series, (CASE WHEN split_part(a.contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(a.contract_id,'-',2),'YYMONDD') END) td,
         a.predicted_at, a.quote_observed_at qo, a.quote_bid_cents::int bid, a.quote_ask_cents::int ask, a.quarantined
  FROM alpha_event_ledger a, p
  WHERE a.domain='weather' AND a.strategy='weather_baseline' AND NOT a.is_backtest AND a.created_at < p.as_of
    AND (CASE WHEN split_part(a.contract_id,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(a.contract_id,'-',2),'YYMONDD') END) <= p.train_end),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, venue_result
      FROM venue_determination, p WHERE domain='weather' AND fetched_at < p.as_of
        AND (CASE WHEN split_part(requested_ticker,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(requested_ticker,'-',2),'YYMONDD') END) <= p.train_end
      ORDER BY requested_ticker, fetched_at DESC, determination_id)
SELECT coalesce(series,'*ALL') AS series,
  count(*) AS rows_train,
  count(*) FILTER (WHERE quarantined) AS train_quarantined,
  count(*) FILTER (WHERE NOT quarantined AND (bid IS NULL OR ask IS NULL)) AS train_no_touch,
  count(*) FILTER (WHERE NOT quarantined AND NOT (bid>=1 AND ask<=99 AND ask>bid)) AS train_not_two_sided,
  count(*) FILTER (WHERE NOT quarantined AND bid IS NOT NULL AND ask IS NOT NULL) AS train_quote_n,
  count(*) FILTER (WHERE NOT quarantined AND bid IS NOT NULL AND ask IS NOT NULL
                   AND (qo IS NULL OR qo > predicted_at)) AS train_quote_late,
  count(*) FILTER (WHERE NOT quarantined AND bid IS NOT NULL AND ask IS NOT NULL
                   AND qo <= predicted_at AND predicted_at - qo > p.max_age) AS train_quote_stale,
  count(DISTINCT t) FILTER (WHERE NOT quarantined) AS train_tickers,
  count(DISTINCT t) FILTER (WHERE NOT quarantined AND v.venue_result IN ('yes','no')) AS train_tickers_settled,
  count(DISTINCT series||td) FILTER (WHERE NOT quarantined) AS train_clusters,
  count(DISTINCT series||td) FILTER (WHERE NOT quarantined AND v.venue_result IN ('yes','no')) AS train_clusters_settled,
  to_char(min(td),'YYYY-MM-DD') AS td_min, to_char(max(td),'YYYY-MM-DD') AS max_cluster_date
FROM raw LEFT JOIN v USING (t) CROSS JOIN p
GROUP BY ROLLUP (series) ORDER BY coalesce(series,'*ALL') COLLATE "C"
