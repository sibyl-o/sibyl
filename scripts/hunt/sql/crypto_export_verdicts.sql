-- crypto_export_verdicts: the crypto FORWARD look's verdicts (crypto plan step 6; look_reader).
-- venue_determination WHERE domain='crypto' (the capture of crypto_capture_determinations.py):
-- per requested_ticker the row with the latest fetched_at < :'as_of' wins (then the lower
-- determination_id). Bounded by the event's close ET day, read from the ticker
-- (<SERIES>-<YY><MON><DD><HH>, HH the ET hour of the venue close, crypto_determinations.py):
-- from the day before :'look_lo' (a look event's prior closes at its open, at most a day
-- earlier) to :'train_end' (the look's last day). The ticker is only this read's bound: the
-- view's strikes and times are the recorder's venue objects, and the look keeps only the
-- verdicts of tickers it recorded.
WITH p AS (SELECT DATE :'train_end' AS train_end, TIMESTAMPTZ :'as_of' AS as_of,
                  DATE :'look_lo' - 1 AS read_lo),
v AS (SELECT DISTINCT ON (requested_ticker) requested_ticker t, venue_result, venue_status,
             venue_expiration_value
      FROM venue_determination, p WHERE domain = 'crypto' AND fetched_at < p.as_of
      ORDER BY requested_ticker, fetched_at DESC, determination_id),
d AS (SELECT v.*, CASE WHEN split_part(t, '-', 2) ~ '^[0-9]{2}[A-Z]{3}[0-9]{4}$'
                       THEN to_date(left(split_part(t, '-', 2), 7), 'YYMONDD') END AS close_day
      FROM v)
SELECT t AS ticker, venue_result, venue_status, venue_expiration_value,
       to_char(close_day, 'YYYY-MM-DD') AS close_et_date
FROM d, p WHERE close_day >= p.read_lo AND close_day <= p.train_end
ORDER BY t COLLATE "C"
