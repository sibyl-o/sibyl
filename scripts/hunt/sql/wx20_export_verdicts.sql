-- wx20_export_verdicts: sandbox table wx_verdicts for the WEATHER-20 packet (--wx-quotes-v4).
-- Same columns and target-date rule as wx_export_verdicts.sql (the legacy 5-series export,
-- unchanged), but the verdicts are the UNION of venue_determination WHERE domain='weather'
-- and the research verdict table :"wx20_verdict_table" (a schema clone of
-- venue_determination written by #2676 for the 15 new series; the builder binds its name
-- and runs this query only when that table exists). Per requested_ticker the row with the
-- latest fetched_at < :'as_of' wins, whichever table it is in; on an exact fetched_at tie
-- venue_determination wins, then the lower determination_id.
-- geometry is parsed from the rules TEXT, never the ticker letter.
-- venue_expiration_value is the venue's value only when it is a NUMBER, else NULL; any other
-- non-empty value (KXHIGHLAX-26OCT22's bracket label "70° to 71°") is venue_value_label,
-- so no reader can coerce a label into a number (SQLite reads '70° to 71°'+0 as 70).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
u AS (SELECT requested_ticker, venue_result, venue_expiration_value, venue_rules_primary, fetched_at, determination_id, 0 AS src
      FROM venue_determination WHERE domain='weather'
      UNION ALL
      SELECT requested_ticker, venue_result, venue_expiration_value, venue_rules_primary, fetched_at, determination_id, 1 AS src
      FROM :"wx20_verdict_table"),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, venue_result, venue_expiration_value, venue_rules_primary r
      FROM u, p WHERE fetched_at < p.as_of
      ORDER BY requested_ticker, fetched_at DESC, src, determination_id)
SELECT t AS ticker, split_part(t,'-',1)||'-'||split_part(t,'-',2) AS event_ticker, split_part(t,'-',1) AS series,
       to_char((CASE WHEN split_part(t,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(t,'-',2),'YYMONDD') END),'YYYY-MM-DD') AS target_date,
       venue_result,
       CASE WHEN venue_expiration_value ~ '^-?[0-9]+(\.[0-9]+)?$' THEN venue_expiration_value::numeric END
           AS venue_expiration_value,
       CASE WHEN venue_expiration_value <> '' AND venue_expiration_value !~ '^-?[0-9]+(\.[0-9]+)?$'
            THEN venue_expiration_value END AS venue_value_label,
       CASE WHEN r ~* 'between' THEN 'between' WHEN r ~* 'less than' THEN 'less'
            WHEN r ~* 'greater than' THEN 'greater' END AS geometry,
       r AS rules_primary
FROM v, p WHERE (CASE WHEN split_part(t,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(t,'-',2),'YYMONDD') END) <= p.train_end
ORDER BY t COLLATE "C"
