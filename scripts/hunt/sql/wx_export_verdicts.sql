-- wx_export_verdicts: sandbox table wx_verdicts (TRAIN venue verdicts and rules text).
-- Latest venue_determination row per weather ticker with fetched_at < :'as_of' and
-- target date <= :'train_end'. geometry is parsed from the rules TEXT, never the ticker letter.
-- Target date: ticker segment 2 parsed as YYMONDD only when it has that shape (else NULL,
--   so the row fails the TRAIN predicate and is excluded).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, venue_result, venue_expiration_value, venue_rules_primary r
      FROM venue_determination, p WHERE domain='weather' AND fetched_at < p.as_of
      ORDER BY requested_ticker, fetched_at DESC, determination_id)
SELECT t AS ticker, split_part(t,'-',1)||'-'||split_part(t,'-',2) AS event_ticker, split_part(t,'-',1) AS series,
       to_char((CASE WHEN split_part(t,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(t,'-',2),'YYMONDD') END),'YYYY-MM-DD') AS target_date,
       venue_result, venue_expiration_value,
       CASE WHEN r ~* 'between' THEN 'between' WHEN r ~* 'less than' THEN 'less'
            WHEN r ~* 'greater than' THEN 'greater' END AS geometry,
       r AS rules_primary
FROM v, p WHERE (CASE WHEN split_part(t,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(t,'-',2),'YYMONDD') END) <= p.train_end
ORDER BY t COLLATE "C"
