SET default_transaction_read_only = on;
SET max_parallel_workers_per_gather = 2;
SET statement_timeout = '120s';
SELECT now() AS measured_at;
SELECT domain, strategy, record_only,
       count(*) FILTER (WHERE NOT quarantined) AS nonquar,
       count(*) FILTER (WHERE NOT quarantined AND settled_at IS NOT NULL) AS nonquar_settled,
       count(*) FILTER (WHERE NOT quarantined AND settled_at IS NOT NULL AND predicted_at >= settled_at) AS nonquar_pred_ge_settle,
       count(*) FILTER (WHERE quarantined AND settled_at IS NOT NULL AND predicted_at >= settled_at) AS quar_pred_ge_settle,
       max(predicted_at - settled_at) FILTER (WHERE NOT quarantined AND predicted_at >= settled_at) AS max_lateness
FROM alpha_event_ledger
WHERE domain IN ('economics','equities','mlb','nfl','nhl','weather')
  AND predicted_at >= '2026-04-01'
GROUP BY 1,2,3 ORDER BY 1,2,3;
