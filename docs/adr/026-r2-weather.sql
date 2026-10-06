-- ADR-026 R2 for weather, over the 30 days of settlements before one LOOK.
--
-- Run read-only against the production database:
--   psql -v ON_ERROR_STOP=1 -c "SET default_transaction_read_only = on" -f docs/adr/026-r2-weather.sql
--
-- Every statement reads the same :look (captured once below) and sees only ledger
-- settlements AND venue captures from before it, so all five results describe one
-- population as of the look. (Rows are not locked: a correction that rewrites an
-- `outcome` between two statements can still differ between them; run it once, at
-- the look, and read the five together.) An event is the venue's event (the ticker without its
-- last '-' segment); its held rungs are every non-backtest ledger ticker of that
-- event, QUARANTINED ROWS INCLUDED (compared, never filtered); it is fully settled
-- when every held rung has settled, and belongs to the window of its last
-- settlement. "Usable" mirrors determination_store._USABLE_SQL. "Inherited" is either
-- settle reason a settler writes for a verdict copied from the venue:
-- 'venue_determination' (finalized) or 'venue_determined_unfinalized' (the 24h
-- fallback, #2326) — determination_store.INHERITED_SETTLE_REASONS.
-- OUTCOME REVIEW (#2394 round 3): a ticker with a confirmed, error-free `disputed` or
-- `amended` capture (determination_store._REVIEW_ROW_SQL) reads, after its LATEST
-- review, ONLY usable `finalized` captures strictly later than it (`rv` / `u` below).
-- None — a review still outstanding, or one released by an empty result — leaves it no
-- usable verdict, so its row is `unverifiable` (R2a) or `no_usable_capture` (R2c) and
-- R2 FAILs: the pre-review verdict is never compared, or certified.

\pset footer off
SELECT now() AS look, now() - interval '30 days' AS window_start \gset
SELECT :'look'::timestamptz AT TIME ZONE 'UTC' AS look_utc,
       :'window_start'::timestamptz AT TIME ZONE 'UTC' AS window_start_utc;

-- floor: fully settled events in the window, and the settle dates they span
WITH w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l WHERE l.domain = 'weather' AND NOT l.is_backtest),
ev AS (
  SELECT event, bool_and(settled_at IS NOT NULL) AS all_settled, max(settled_at) AS last_settled
  FROM w GROUP BY event)
SELECT 'floor' AS c, count(*) AS fully_settled_events,
       count(DISTINCT (last_settled AT TIME ZONE 'UTC')::date) AS settle_dates
FROM ev
WHERE all_settled AND last_settled >= :'window_start'::timestamptz AND last_settled < :'look'::timestamptz;

-- R2a: inherited rows settled in the window, judged on their copy
WITH rv AS (
  SELECT requested_ticker, max(fetched_at) AS last_review
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND lower(venue_status) IN ('disputed', 'amended')
    AND fetched_at < :'look'::timestamptz
  GROUP BY requested_ticker),
u AS (
  SELECT d.requested_ticker, array_agg(DISTINCT lower(d.venue_result)) AS v
  FROM venue_determination d LEFT JOIN rv ON rv.requested_ticker = d.requested_ticker
  WHERE d.domain = 'weather' AND d.fetch_error IS NULL AND d.attachment = 'confirmed'
    AND d.venue_result IS NOT NULL AND d.venue_result <> ''
    AND d.fetched_at < :'look'::timestamptz
    AND (rv.last_review IS NULL
         OR (lower(d.venue_status) = 'finalized' AND d.fetched_at > rv.last_review))
  GROUP BY d.requested_ticker)
SELECT 'R2a' AS c, count(*) AS inherited_rows, count(*) FILTER (WHERE l.quarantined) AS of_which_quarantined,
  count(*) FILTER (WHERE u.v IS NULL) AS unverifiable,
  count(*) FILTER (WHERE cardinality(u.v) > 1) AS contradicted,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] NOT IN ('yes','no')) AS unreadable,
  count(*) FILTER (WHERE u.v IS NOT NULL AND l.outcome IS NULL) AS null_outcome,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] IN ('yes','no') AND l.outcome IS NOT NULL
                   AND l.outcome <> (u.v[1] = 'yes')) AS copy_mismatch
FROM alpha_event_ledger l LEFT JOIN u ON u.requested_ticker = l.contract_id
WHERE l.domain = 'weather' AND NOT l.is_backtest
  AND l.settle_reason IN ('venue_determination', 'venue_determined_unfinalized')
  AND l.settled_at >= :'window_start'::timestamptz AND l.settled_at < :'look'::timestamptz;

-- R2b: YES rungs per fully settled event, ours vs the venue's on the same rungs
WITH rv AS (
  SELECT requested_ticker, max(fetched_at) AS last_review
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND lower(venue_status) IN ('disputed', 'amended')
    AND fetched_at < :'look'::timestamptz
  GROUP BY requested_ticker),
u AS (
  SELECT d.requested_ticker, array_agg(DISTINCT lower(d.venue_result)) AS v
  FROM venue_determination d LEFT JOIN rv ON rv.requested_ticker = d.requested_ticker
  WHERE d.domain = 'weather' AND d.fetch_error IS NULL AND d.attachment = 'confirmed'
    AND d.venue_result IS NOT NULL AND d.venue_result <> ''
    AND d.fetched_at < :'look'::timestamptz
    AND (rv.last_review IS NULL
         OR (lower(d.venue_status) = 'finalized' AND d.fetched_at > rv.last_review))
  GROUP BY d.requested_ticker),
w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l WHERE l.domain = 'weather' AND NOT l.is_backtest),
ev AS (
  SELECT event,
    bool_and(settled_at IS NOT NULL) AS all_settled,
    max(settled_at) AS last_settled,
    count(DISTINCT contract_id) FILTER (WHERE outcome) AS our_yes,
    count(DISTINCT contract_id) FILTER (WHERE EXISTS (
      SELECT 1 FROM u WHERE u.requested_ticker = w.contract_id AND u.v = ARRAY['yes'])) AS venue_yes,
    bool_and(settle_reason IN ('venue_determination', 'venue_determined_unfinalized')) AS all_inherited,
    bool_or(quarantined) AS any_quarantined
  FROM w GROUP BY event)
SELECT 'R2b' AS c, CASE WHEN all_inherited THEN 'all inherited' ELSE 'some derived' END AS population,
       our_yes, venue_yes, count(*) AS events, count(*) FILTER (WHERE any_quarantined) AS with_quarantined_rung
FROM ev
WHERE all_settled AND last_settled >= :'window_start'::timestamptz AND last_settled < :'look'::timestamptz
GROUP BY 2, 3, 4 ORDER BY 2, 3, 4;

-- R2c: derived rows settled in the window; "could not compare" is reported, not dropped
WITH rv AS (
  SELECT requested_ticker, max(fetched_at) AS last_review
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND lower(venue_status) IN ('disputed', 'amended')
    AND fetched_at < :'look'::timestamptz
  GROUP BY requested_ticker),
u AS (
  SELECT d.requested_ticker, array_agg(DISTINCT lower(d.venue_result)) AS v
  FROM venue_determination d LEFT JOIN rv ON rv.requested_ticker = d.requested_ticker
  WHERE d.domain = 'weather' AND d.fetch_error IS NULL AND d.attachment = 'confirmed'
    AND d.venue_result IS NOT NULL AND d.venue_result <> ''
    AND d.fetched_at < :'look'::timestamptz
    AND (rv.last_review IS NULL
         OR (lower(d.venue_status) = 'finalized' AND d.fetched_at > rv.last_review))
  GROUP BY d.requested_ticker)
SELECT 'R2c' AS c, count(*) AS derived_rows,
  count(*) FILTER (WHERE u.v IS NULL) AS no_usable_capture,
  count(*) FILTER (WHERE cardinality(u.v) > 1) AS contradicted,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] NOT IN ('yes','no')) AS unreadable,
  count(*) FILTER (WHERE u.v IS NOT NULL AND l.outcome IS NULL) AS null_outcome,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] IN ('yes','no') AND l.outcome IS NOT NULL) AS compared,
  count(*) FILTER (WHERE cardinality(u.v) = 1 AND u.v[1] IN ('yes','no') AND l.outcome IS NOT NULL
                   AND l.outcome <> (u.v[1] = 'yes')) AS mismatched
FROM alpha_event_ledger l LEFT JOIN u ON u.requested_ticker = l.contract_id
WHERE l.domain = 'weather' AND NOT l.is_backtest
  AND (l.settle_reason IS NULL
       OR l.settle_reason NOT IN ('venue_determination', 'venue_determined_unfinalized'))
  AND l.settled_at >= :'window_start'::timestamptz AND l.settled_at < :'look'::timestamptz;

-- R2d: events in the window with BOTH scalars — the venue's and ours. NOT restricted to
-- fully settled events, deliberately: the scalar is one number per EVENT, published
-- once the venue settles it, whatever our rungs' state. Requiring every held rung
-- settled measured 0 events on 2026-09-24 and hid a 4-of-5 disagreement as
-- "unmeasured". Ours is rounded with PostgreSQL round(numeric, 0): half AWAY FROM
-- ZERO, the rule ADR-026 names. An event with more than one distinct value on either
-- side is reported (`ambiguous`), not judged.
-- THE VENUE'S VALUE IS CAST ONLY WHEN IT IS A NUMBER (tau's ruling 2026-10-02). `v` reads
-- every weather capture before the look, with no window floor, from an append-only table,
-- and the venue has written prose there ('No'; '84. Although the Daily Climate Report
-- ...'): one such capture from any date made this statement error, leaving R2 UNMEASURED
-- for every later round. The cast reads only an UNPADDED FINITE decimal or scientific
-- number with BOUNDED parts (at most 30 digits on each side of the point, an exponent of
-- at most 2 digits), the rule determination_store.venue_realized_value reads by. It is a
-- policy, not PostgreSQL's input grammar: a padded ' 70', NaN and Infinity, which the cast
-- would take, are counted, not compared; and the bounds make every accepted value cast on
-- any PostgreSQL version ('1e131072' matched an unbounded grammar and still overflowed,
-- round 1 F1). Everything else is left out of the comparison and COUNTED, over the same
-- scope the cast reads: `venue_scalar_unparseable`. Informational: no status reads it.
WITH w AS (
  SELECT l.*, regexp_replace(l.contract_id, '-[^-]+$', '') AS event
  FROM alpha_event_ledger l WHERE l.domain = 'weather' AND NOT l.is_backtest),
o AS (
  SELECT event, bool_and(settled_at IS NOT NULL) AS all_settled, max(settled_at) AS last_settled,
         array_agg(DISTINCT realized_value) FILTER (WHERE realized_value IS NOT NULL) AS vals
  FROM w GROUP BY event),
v AS (
  SELECT regexp_replace(requested_ticker, '-[^-]+$', '') AS event,
         array_agg(DISTINCT venue_expiration_value::numeric) AS vals
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_expiration_value IS NOT NULL AND venue_expiration_value <> ''
    AND venue_expiration_value ~ '^[+-]?([0-9]{1,30}(\.[0-9]{0,30})?|\.[0-9]{1,30})([eE][+-]?[0-9]{1,2})?$'
    AND fetched_at < :'look'::timestamptz
  GROUP BY 1),
x AS (
  SELECT count(*) AS unparseable
  FROM venue_determination
  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'
    AND venue_expiration_value IS NOT NULL AND venue_expiration_value <> ''
    AND venue_expiration_value !~ '^[+-]?([0-9]{1,30}(\.[0-9]{0,30})?|\.[0-9]{1,30})([eE][+-]?[0-9]{1,2})?$'
    AND fetched_at < :'look'::timestamptz)
SELECT 'R2d' AS c, count(*) AS events_with_venue_scalar,
  count(*) FILTER (WHERE cardinality(v.vals) = 1 AND cardinality(o.vals) = 1
                   AND round(o.vals[1]::numeric, 0) = v.vals[1]) AS equal_at_whole_units,
  count(*) FILTER (WHERE o.vals IS NULL) AS no_realized_value,
  count(*) FILTER (WHERE cardinality(o.vals) > 1 OR cardinality(v.vals) > 1) AS ambiguous,
  (SELECT unparseable FROM x) AS venue_scalar_unparseable
FROM o JOIN v USING (event)
WHERE o.last_settled >= :'window_start'::timestamptz AND o.last_settled < :'look'::timestamptz;
