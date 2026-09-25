SET default_transaction_read_only = on;
SET max_parallel_workers_per_gather = 2;
SET statement_timeout = '120s';
SELECT now() AS measured_at;
SELECT side, COALESCE(strike_type,'<null>') st,
       substring(split_part(contract_id,'-',array_length(string_to_array(contract_id,'-'),1)) from 1 for 1) AS letter,
       (floor_strike IS NULL) AS floor_null, (cap_strike IS NULL) AS cap_null, count(*),
       min(contract_id) AS example
FROM alpha_event_ledger
WHERE domain='crypto' AND strategy='directional' AND predicted_at >= '2026-07-02' AND predicted_at < '2026-07-17'
GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5;
