-- wx_terms: weather TERMS CARD rows (outcome-blind: rules text only, no result column read).
-- Adapted from the PR3 scouting card (cards/wx_terms.sql). One row per (series, template).
-- Latest determination per requested_ticker with fetched_at < :'as_of'; target date <= :'train_end'.
-- Template normalization N1 (fixed, in this order): month names (full | 3-letter) -> 'MON';
--   digit runs (with an optional .d) -> '#'; whitespace before '(' -> one space;
--   a letter directly before '(' gets a space. example_text is the verbatim text of the
--   first ticker (COLLATE "C") with that template.
-- geom is parsed from the TEXT ('between' | 'less than' | 'greater than'), never the ticker letter.
-- The builder numbers T### in Python (series, td_first, sha256(template)).
-- Target date: ticker segment 2 parsed as YYMONDD only when it has that shape (else NULL,
--   so the row fails the TRAIN predicate and is excluded).
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, split_part(requested_ticker,'-',1) series,
             (CASE WHEN split_part(requested_ticker,'-',2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{2}$' THEN to_date(split_part(requested_ticker,'-',2),'YYMONDD') END) td, venue_rules_primary r
      FROM venue_determination, p WHERE domain='weather' AND fetched_at < p.as_of
      ORDER BY requested_ticker, fetched_at DESC, determination_id),
n AS (SELECT v.*, regexp_replace(regexp_replace(regexp_replace(
          regexp_replace(r,'\m(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\M','MON','g'),
          '[0-9]+(\.[0-9]+)?','#','g'), '\s+\(', ' (', 'g'), '([A-Za-z])\(', '\1 (', 'g') tp
      FROM v, p WHERE coalesce(r,'')<>'' AND v.td <= p.train_end),
agg AS (SELECT series, tp, count(*) n, min(td) td_first, max(td) td_last,
               (array_agg(t ORDER BY t COLLATE "C"))[1] ex_t,
               (array_agg(r ORDER BY t COLLATE "C"))[1] ex_r
        FROM n GROUP BY series, tp)
SELECT series, n, to_char(td_first,'YYYY-MM-DD') AS td_first, to_char(td_last,'YYYY-MM-DD') AS td_last,
  ex_t AS ex_ticker,
  CASE WHEN tp ~* 'between' THEN 'between' WHEN tp ~* 'less than' THEN 'less' WHEN tp ~* 'greater than' THEN 'greater' END AS geom,
  CASE WHEN tp ~* 'Climatological Report' THEN 'NWS CLI' WHEN tp ~* 'Weather Company' THEN 'TWC' ELSE '?' END AS src,
  substring(tp from '\(([A-Z]{4,6})\)') AS station_code, tp AS template, ex_r AS example_text
FROM agg ORDER BY series COLLATE "C", td_first, md5(tp)
