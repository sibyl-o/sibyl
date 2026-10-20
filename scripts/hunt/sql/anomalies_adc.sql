-- anomalies_adc: alpha_decay tickets per (domain, model) (ANOMALY INPUTS, TRAIN only).
-- Adapted from cards/anom_clusters.sql ('ADC' rows). :'domain' filters payload domain.
-- TRAIN: created_at < as_of AND the ticket's UTC day <= train_end (an alpha_decay ticket has
--   no contract target date, so its own UTC creation day is its cluster date).
-- Recurring = >= 3 tickets spanning >= 2 distinct ISO weeks (UTC).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of, :'domain'::text AS dom)
SELECT payload->>'domain' AS domain, payload->>'model' AS model, count(*) AS n_tickets,
       count(DISTINCT to_char(created_at AT TIME ZONE 'UTC','IYYY-IW')) AS n_weeks,
       to_char(min(created_at) AT TIME ZONE 'UTC','YYYY-MM-DD') AS first_day,
       to_char(max(created_at) AT TIME ZONE 'UTC','YYYY-MM-DD') AS last_day,
       round(percentile_disc(0.5) WITHIN GROUP (ORDER BY (payload->>'ic_delta')::numeric),4) AS ic_delta_p50,
       round(percentile_disc(0.5) WITHIN GROUP (ORDER BY (payload->>'current_ic')::numeric),4) AS current_ic_p50,
       round(percentile_disc(0.5) WITHIN GROUP (ORDER BY (payload->>'baseline_ic')::numeric),4) AS baseline_ic_p50,
       (count(*) >= 3 AND count(DISTINCT to_char(created_at AT TIME ZONE 'UTC','IYYY-IW')) >= 2) AS recurring,
       to_char(max(created_at) AT TIME ZONE 'UTC','YYYY-MM-DD') AS max_day
FROM research_queue, p
WHERE payload->>'origin'='alpha_decay' AND created_at < p.as_of AND payload->>'domain' = p.dom
  AND (created_at AT TIME ZONE 'UTC')::date <= p.train_end
GROUP BY payload->>'domain', payload->>'model'
ORDER BY (payload->>'domain') COLLATE "C", (payload->>'model') COLLATE "C"
