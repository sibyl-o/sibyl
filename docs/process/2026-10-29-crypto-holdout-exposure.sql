-- The crypto holdout exposure audit, DB side (docs/process/2026-10-29-crypto-holdout-exposure.md).
-- COUNTS ONLY, read-only, run by the operator on gmk; never by an agent (counting holdout-dated
-- rows is itself a holdout read). One query per line, so each line is the verbatim text of
-- docker exec -e PGOPTIONS='-c default_transaction_read_only=on' sibyl-db-1 psql -U sibyl -d sibyl -c '<line>'
-- (string literals are dollar-quoted, so a line fits inside the shell's single quotes).
-- The holdout is 2026-06-22..2026-10-19 America/New_York (configs/hunt/crypto_split.toml).
-- No outcome column is selected: a settlement or a venue result is counted as PRESENT, never read.
--
-- Q1 alpha_event_ledger, crypto domain, per ET day of predicted_at: rows predicted, of which settled.
SELECT (predicted_at AT TIME ZONE $$America/New_York$$)::date AS et_day, COUNT(*) AS n_predicted, COUNT(*) FILTER (WHERE settled_at IS NOT NULL) AS n_settled, COUNT(*) FILTER (WHERE is_backtest) AS n_backtest FROM alpha_event_ledger WHERE domain = $$crypto$$ AND predicted_at >= $$2026-06-22 00:00 America/New_York$$::timestamptz AND predicted_at < $$2026-10-20 00:00 America/New_York$$::timestamptz GROUP BY 1 ORDER BY 1;
-- Q2 alpha_event_ledger, crypto domain, per ET day of settled_at: rows settled.
SELECT (settled_at AT TIME ZONE $$America/New_York$$)::date AS et_day, COUNT(*) AS n_settled, COUNT(*) FILTER (WHERE is_backtest) AS n_backtest FROM alpha_event_ledger WHERE domain = $$crypto$$ AND settled_at >= $$2026-06-22 00:00 America/New_York$$::timestamptz AND settled_at < $$2026-10-20 00:00 America/New_York$$::timestamptz GROUP BY 1 ORDER BY 1;
-- Q3 alpha_event_ledger, any domain, per ET day the KXBTC*/KXETH* contract_id itself dates (a holdout event predicted before 06-22 counts here): rows, of which settled.
SELECT d AS et_day, COUNT(*) AS n_rows, COUNT(*) FILTER (WHERE settled_at IS NOT NULL) AS n_settled FROM (SELECT to_date(substring(contract_id FROM $$^KX(?:BTC|ETH)[A-Z]*-([0-9]{2}[A-Z]{3}[0-9]{2})$$), $$YYMONDD$$) AS d, settled_at FROM alpha_event_ledger WHERE contract_id ~ $$^KX(BTC|ETH)[A-Z]*-[0-9]{2}[A-Z]{3}[0-9]{2}$$) t WHERE d BETWEEN DATE $$2026-06-22$$ AND DATE $$2026-10-19$$ GROUP BY 1 ORDER BY 1;
-- Q4 venue_determination, KXBTC*/KXETH* requested tickers, per ET day the ticker dates: rows, of which a venue result is present (non-empty).
SELECT d AS et_day, COUNT(*) AS n_rows, COUNT(*) FILTER (WHERE has_result) AS n_with_result FROM (SELECT to_date(substring(requested_ticker FROM $$^KX(?:BTC|ETH)[A-Z]*-([0-9]{2}[A-Z]{3}[0-9]{2})$$), $$YYMONDD$$) AS d, (venue_result IS NOT NULL AND venue_result <> $$$$) AS has_result FROM venue_determination WHERE requested_ticker ~ $$^KX(BTC|ETH)[A-Z]*-[0-9]{2}[A-Z]{3}[0-9]{2}$$) t WHERE d BETWEEN DATE $$2026-06-22$$ AND DATE $$2026-10-19$$ GROUP BY 1 ORDER BY 1;
-- Q5 venue_determination, KXBTC*/KXETH* requested tickers, per ET day of fetched_at inside the holdout: rows fetched.
SELECT (fetched_at AT TIME ZONE $$America/New_York$$)::date AS et_day, COUNT(*) AS n_rows FROM venue_determination WHERE requested_ticker ~ $$^KX(BTC|ETH)$$ AND fetched_at >= $$2026-06-22 00:00 America/New_York$$::timestamptz AND fetched_at < $$2026-10-20 00:00 America/New_York$$::timestamptz GROUP BY 1 ORDER BY 1;
