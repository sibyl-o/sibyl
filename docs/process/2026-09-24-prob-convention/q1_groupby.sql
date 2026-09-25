SET default_transaction_read_only = on;
SELECT now() AS measured_at;
SELECT domain, COALESCE(strategy,'<null>') AS strategy, COALESCE(side,'<null>') AS side, record_only, is_backtest,
       count(*) AS n,
       count(*) FILTER (WHERE settled_at IS NOT NULL) AS settled,
       count(*) FILTER (WHERE quarantined) AS quar,
       min(predicted_at)::date AS first_pred, max(predicted_at)::date AS last_pred,
       count(DISTINCT model_id) AS n_models,
       string_agg(DISTINCT model_id, ',') FILTER (WHERE true) AS models
FROM alpha_event_ledger
GROUP BY 1,2,3,4,5
ORDER BY 1,2,3,4,5;
