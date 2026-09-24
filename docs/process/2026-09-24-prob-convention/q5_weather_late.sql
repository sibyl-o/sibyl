SET default_transaction_read_only = on;
SET max_parallel_workers_per_gather = 2;
SET statement_timeout = '120s';
SELECT now() AS measured_at;
WITH w AS (
  SELECT strategy, record_only, quarantined, predicted_at,
         regexp_match(split_part(contract_id,'-',2), '^(\d{2})([A-Z]{3})(\d{2})$') AS d
  FROM alpha_event_ledger
  WHERE domain = 'weather' AND predicted_at >= '2026-06-01'
), t AS (
  SELECT *, make_date(2000+d[1]::int,
     array_position(ARRAY['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'], d[2]), d[3]::int) AS target
  FROM w WHERE d IS NOT NULL
)
SELECT strategy, record_only, count(*) FILTER (WHERE NOT quarantined) AS nonquar,
  count(*) FILTER (WHERE NOT quarantined AND predicted_at >= (target + 1)::timestamp AT TIME ZONE 'America/Los_Angeles') AS after_target_day_ended_everywhere,
  count(*) FILTER (WHERE NOT quarantined AND predicted_at >= target::timestamp AT TIME ZONE 'America/New_York') AS on_or_after_target_day_start_et,
  count(*) FILTER (WHERE NOT quarantined AND predicted_at >= (target::timestamp + interval '10 hours') AT TIME ZONE 'America/Los_Angeles') AS after_10am_pacific_on_target
FROM t GROUP BY 1,2 ORDER BY 1,2;
SELECT count(*) AS unparsed FROM alpha_event_ledger WHERE domain='weather' AND predicted_at >= '2026-06-01'
  AND regexp_match(split_part(contract_id,'-',2), '^(\d{2})([A-Z]{3})(\d{2})$') IS NULL;
