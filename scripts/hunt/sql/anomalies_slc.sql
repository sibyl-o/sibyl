-- anomalies_slc: recurring settlement_loss clusters (ANOMALY INPUTS, TRAIN only).
-- Adapted from cards/anom_clusters.sql ('SLC' rows). Source of record: research_queue
-- (anomaly_dedup is GC-pruned and is not read).
-- :'domain' = 'weather' -> payload domain 'weather'; 'nfl' -> KXNFL prop contracts
--   (KXNFLGAME game-winner tickets are not props and are excluded).
-- Cluster key: series x side x geometry (geometry from the venue rules text, latest
--   determination with fetched_at < as_of; none -> 'unknown').
-- Recurring = >= 3 tickets spanning >= 2 distinct ISO weeks (UTC) of created_at.
-- TRAIN: ticket created_at < as_of AND contract target date (ticker segment 2) <= train_end.
--   The venue_determination read (v) carries the same target-date predicate (ADR-032 §2).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of, :'domain'::text AS dom),
sl AS (
  SELECT rq.created_at, rq.payload->>'contract_id' t, split_part(rq.payload->>'contract_id','-',1) series,
         lower(coalesce(rq.payload->>'side','?')) side, (rq.payload->>'loss_cents')::bigint loss,
         (rq.payload->>'predicted_prob')::numeric pp,
         to_date(left(split_part(rq.payload->>'contract_id','-',2),7),'YYMONDD') td
  FROM research_queue rq, p
  WHERE rq.payload->>'origin'='settlement_loss' AND rq.created_at < p.as_of
    AND ((p.dom='weather' AND rq.payload->>'domain'='weather')
         OR (p.dom='nfl' AND rq.payload->>'contract_id' LIKE 'KXNFL%'
             AND split_part(rq.payload->>'contract_id','-',1) <> 'KXNFLGAME'))
    AND split_part(rq.payload->>'contract_id','-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}'
    AND to_date(left(split_part(rq.payload->>'contract_id','-',2),7),'YYMONDD') <= p.train_end),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, venue_rules_primary r
      FROM venue_determination, p WHERE fetched_at < p.as_of
        AND (CASE WHEN split_part(requested_ticker,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}' THEN to_date(left(split_part(requested_ticker,'-',2),7),'YYMONDD') END) <= p.train_end
      ORDER BY requested_ticker, fetched_at DESC, determination_id),
c AS (SELECT sl.*, CASE WHEN v.r ~* 'greater than' THEN 'greater' WHEN v.r ~* 'less than' THEN 'less'
                        WHEN v.r ~* 'between' THEN 'between' ELSE 'unknown' END geom
      FROM sl LEFT JOIN v USING (t))
SELECT series, side, geom, count(*) AS n_tickets, count(DISTINCT t) AS n_contracts,
       count(DISTINCT to_char(created_at AT TIME ZONE 'UTC','IYYY-IW')) AS n_weeks,
       to_char(min(created_at) AT TIME ZONE 'UTC','YYYY-MM-DD') AS first_day,
       to_char(max(created_at) AT TIME ZONE 'UTC','YYYY-MM-DD') AS last_day,
       percentile_disc(0.5) WITHIN GROUP (ORDER BY loss) AS loss_p50, sum(loss) AS loss_sum,
       round(percentile_disc(0.5) WITHIN GROUP (ORDER BY pp),4) AS pp_p50,
       (count(*) >= 3 AND count(DISTINCT to_char(created_at AT TIME ZONE 'UTC','IYYY-IW')) >= 2) AS recurring,
       to_char(max(td),'YYYY-MM-DD') AS max_target_date
FROM c GROUP BY series, side, geom ORDER BY series COLLATE "C", side COLLATE "C", geom COLLATE "C"
