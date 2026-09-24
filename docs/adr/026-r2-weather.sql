\pset footer off
-- ADR-026 R2, weather, over the 30 settle days before the look. Quarantined rows are
-- INCLUDED everywhere (compared, never filtered). Read-only.
SELECT now() AT TIME ZONE 'UTC' AS look_utc, (now() - interval '30 days') AT TIME ZONE 'UTC' AS window_start_utc;
-- R2a: inherited rows settled in the window
WITH u AS (
  SELECT requested_ticker, array_agg(DISTINCT lower(venue_result)) AS v
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_result IS NOT NULL AND venue_result <> ''
  GROUP BY requested_ticker),
w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l
  WHERE l.domain = 'weather' AND NOT l.is_backtest)
SELECT 'R2a' AS c, count(*) AS inherited_rows, count(*) FILTER (WHERE w.quarantined) AS of_which_quarantined,
  count(*) FILTER (WHERE u.v IS NULL) AS unverifiable,
  count(*) FILTER (WHERE cardinality(u.v) > 1) AS contradicted,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] NOT IN ('yes','no')) AS unreadable,
  count(*) FILTER (WHERE u.v IS NOT NULL AND w.outcome IS NULL) AS null_outcome,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] IN ('yes','no') AND w.outcome IS NOT NULL
                   AND w.outcome <> (u.v[1] = 'yes')) AS copy_mismatch
FROM w LEFT JOIN u ON u.requested_ticker = w.contract_id
WHERE w.settled_at >= now() - interval '30 days' AND w.settle_reason = 'venue_determination';
-- R2b: fully settled events (every held rung settled) whose last settlement is in the window
WITH u AS (
  SELECT requested_ticker, array_agg(DISTINCT lower(venue_result)) AS v
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_result IS NOT NULL AND venue_result <> ''
  GROUP BY requested_ticker),
w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l
  WHERE l.domain = 'weather' AND NOT l.is_backtest),
ev AS (
  SELECT event,
    bool_and(settled_at IS NOT NULL) AS all_settled,
    max(settled_at) AS last_settled,
    count(DISTINCT contract_id) AS rungs,
    count(DISTINCT contract_id) FILTER (WHERE outcome) AS our_yes,
    count(DISTINCT contract_id) FILTER (WHERE EXISTS (SELECT 1 FROM u WHERE u.requested_ticker = w.contract_id AND u.v = ARRAY['yes'])) AS venue_yes,
    bool_and(settle_reason = 'venue_determination') AS all_inherited,
    bool_or(quarantined) AS any_quarantined
  FROM w GROUP BY event)
SELECT 'R2b' AS c, CASE WHEN all_inherited THEN 'all inherited' ELSE 'some derived' END AS population,
       our_yes, venue_yes, count(*) AS events, count(*) FILTER (WHERE any_quarantined) AS with_quarantined_rung
FROM ev WHERE all_settled AND last_settled >= now() - interval '30 days'
GROUP BY 2, 3, 4 ORDER BY 2, 3, 4;
-- the floor: fully settled events and distinct settle dates in the window
WITH u AS (
  SELECT requested_ticker, array_agg(DISTINCT lower(venue_result)) AS v
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_result IS NOT NULL AND venue_result <> ''
  GROUP BY requested_ticker),
w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l
  WHERE l.domain = 'weather' AND NOT l.is_backtest),
ev AS (SELECT event, bool_and(settled_at IS NOT NULL) AS all_settled, max(settled_at) AS last_settled FROM w GROUP BY event)
SELECT 'floor' AS c, count(*) AS fully_settled_events, count(DISTINCT (last_settled AT TIME ZONE 'UTC')::date) AS settle_dates
FROM ev WHERE all_settled AND last_settled >= now() - interval '30 days';
-- R2c: derived rows settled in the window
WITH u AS (
  SELECT requested_ticker, array_agg(DISTINCT lower(venue_result)) AS v
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_result IS NOT NULL AND venue_result <> ''
  GROUP BY requested_ticker),
w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l
  WHERE l.domain = 'weather' AND NOT l.is_backtest)
SELECT 'R2c' AS c, count(*) AS derived_rows,
  count(*) FILTER (WHERE u.v IS NULL) AS no_usable_capture,
  count(*) FILTER (WHERE cardinality(u.v) > 1) AS contradicted,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] NOT IN ('yes','no')) AS unreadable,
  count(*) FILTER (WHERE u.v IS NOT NULL AND w.outcome IS NULL) AS null_outcome,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] IN ('yes','no') AND w.outcome IS NOT NULL) AS compared,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] IN ('yes','no') AND w.outcome IS NOT NULL
                   AND w.outcome <> (u.v[1] = 'yes')) AS mismatched
FROM w LEFT JOIN u ON u.requested_ticker = w.contract_id
WHERE w.settled_at >= now() - interval '30 days' AND w.settle_reason IS DISTINCT FROM 'venue_determination';
-- R2d: events settled in the window with a venue scalar; ours rounded half-up to whole units
WITH u AS (
  SELECT requested_ticker, array_agg(DISTINCT lower(venue_result)) AS v
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_result IS NOT NULL AND venue_result <> ''
  GROUP BY requested_ticker),
w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l
  WHERE l.domain = 'weather' AND NOT l.is_backtest),
v AS (
  SELECT regexp_replace(requested_ticker, '-[^-]+$', '') AS event, array_agg(DISTINCT venue_expiration_value::numeric) AS vals
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_expiration_value IS NOT NULL AND venue_expiration_value <> ''
  GROUP BY 1),
o AS (
  SELECT event, array_agg(DISTINCT realized_value) FILTER (WHERE realized_value IS NOT NULL) AS vals, max(settled_at) AS last_settled
  FROM w WHERE settled_at IS NOT NULL GROUP BY event)
SELECT 'R2d' AS c, count(*) AS events_with_venue_scalar,
  count(*) FILTER (WHERE cardinality(v.vals) = 1 AND cardinality(o.vals) = 1
                   AND round(o.vals[1]::numeric, 0) = v.vals[1]) AS equal_at_whole_units,
  count(*) FILTER (WHERE o.vals IS NULL) AS no_realized_value
FROM v JOIN o USING (event)
WHERE o.last_settled >= now() - interval '30 days';
