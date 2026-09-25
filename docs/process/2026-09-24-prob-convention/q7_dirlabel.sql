SET default_transaction_read_only = on;
SET max_parallel_workers_per_gather = 2;
SET statement_timeout = '120s';
SELECT now() AS measured_at;
WITH b AS (
  SELECT side, strike_type, predicted_at,
    substring(split_part(contract_id,'-',array_length(string_to_array(contract_id,'-'),1)) from 1 for 1) AS letter,
    regexp_match(split_part(contract_id,'-',2), '^(\d{2})([A-Z]{3})(\d{2})(\d{2})$') AS ev
  FROM alpha_event_ledger
  WHERE domain='crypto' AND strategy='directional' AND predicted_at >= '2026-07-02' AND predicted_at < '2026-07-17'
), c AS (
  SELECT *, make_timestamptz(2000+ev[1]::int, array_position(ARRAY['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'], ev[2]), ev[3]::int, ev[4]::int, 0, 0, 'America/New_York') AS expiry_et,
    ev[4]::int BETWEEN 20 AND 23 AS evening FROM b
)
SELECT side, strike_type, letter,
  CASE WHEN predicted_at >= expiry_et THEN 'post_close'
       WHEN evening AND predicted_at >= '2026-07-14T23:33:16Z' THEN 'evening_era3'
       ELSE 'pre_close_other' END AS bucket, count(*)
FROM c GROUP BY 1,2,3,4 ORDER BY 1,2,3,4;
