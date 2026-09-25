SET default_transaction_read_only = on;
SET statement_timeout = '120s';
SET max_parallel_workers_per_gather = 2;
\pset format unaligned
\pset tuples_only on
SELECT 'MEASURED_AT|'||now();
WITH base AS (
  SELECT prediction_id, domain, strategy, side, record_only, model_id, contract_id, predicted_at, strike_type,
         substring(split_part(contract_id,'-',array_length(string_to_array(contract_id,'-'),1)) from 1 for 1) AS letter,
         regexp_match(split_part(contract_id,'-',2), '^(\d{2})([A-Z]{3})(\d{2})(\d{2})$') AS ev
  FROM alpha_event_ledger WHERE ((predicted_at >= '2026-07-03'::date AND predicted_at < '2026-07-03'::date + 1) OR (predicted_at >= '2026-07-14'::date AND predicted_at < '2026-07-14'::date + 1) OR (predicted_at >= '2026-07-15'::date AND predicted_at < '2026-07-15'::date + 1) OR (predicted_at >= '2026-07-21'::date AND predicted_at < '2026-07-21'::date + 1) OR (predicted_at >= '2026-07-25'::date AND predicted_at < '2026-07-25'::date + 1) OR (predicted_at >= '2026-08-10'::date AND predicted_at < '2026-08-10'::date + 1) OR (predicted_at >= '2026-06-29'::date AND predicted_at < '2026-06-29'::date + 1) OR (predicted_at >= '2026-07-01'::date AND predicted_at < '2026-07-01'::date + 1) OR (predicted_at >= '2026-08-05'::date AND predicted_at < '2026-08-05'::date + 1) OR (predicted_at >= '2026-09-10'::date AND predicted_at < '2026-09-10'::date + 1) OR (predicted_at >= '2026-07-07'::date AND predicted_at < '2026-07-07'::date + 1) OR (predicted_at >= '2026-07-11'::date AND predicted_at < '2026-07-11'::date + 1) OR (predicted_at >= '2026-08-04'::date AND predicted_at < '2026-08-04'::date + 1) OR (predicted_at >= '2026-07-28'::date AND predicted_at < '2026-07-28'::date + 1) OR (predicted_at >= '2026-09-21'::date AND predicted_at < '2026-09-21'::date + 1) OR (predicted_at >= '2026-09-23'::date AND predicted_at < '2026-09-23'::date + 1))
), cr AS (
  SELECT b.*,
    CASE WHEN domain='crypto' AND ev IS NOT NULL THEN
      make_timestamptz(2000+ev[1]::int,
        array_position(ARRAY['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'], ev[2]),
        ev[3]::int, ev[4]::int, 0, 0, 'America/New_York') END AS expiry_et,
    CASE WHEN domain='crypto' AND ev IS NOT NULL THEN ev[4]::int BETWEEN 20 AND 23 END AS evening,
    regexp_match(split_part(contract_id,'-',2), '^\d{2}[A-Z]{3}\d{2}\d{4}([A-Z]+)$') AS mlbblk
  FROM base b
), lab AS (
  SELECT domain, strategy, side, record_only, model_id, contract_id, predicted_at, strike_type,
  CASE
   -- EQUITIES: NaN rank-only sentinel
   WHEN domain='equities' AND strategy='equities_slate' THEN 'not_probability|eq_rank_only_nan'
   -- CRYPTO (identity axis only; post-close / sentinel VALIDITY is quarantine's axis, so such rows stay unknown)
   WHEN domain='crypto' AND expiry_et IS NULL THEN 'unknown|crypto_unparsed_ticker'
   WHEN domain='crypto' AND strategy='signal_ensemble' THEN 'unknown|crypto_ensemble_row_mixture'
   WHEN domain='crypto' AND strategy='shadow_forecaster' AND NOT record_only THEN 'unknown|crypto_shadow_observe_mixed_parse_and_intrinsic'
   WHEN domain='crypto' AND predicted_at >= expiry_et THEN 'unknown|crypto_post_close_validity'
   WHEN domain='crypto' AND strategy IN ('crypto_full_ladder','shadow_forecaster') AND record_only AND evening AND predicted_at < '2026-07-15T21:23:49Z' THEN 'not_p_yes|crypto_ladder_evening_wrong_expiry_tte0'
   WHEN domain='crypto' AND strategy IN ('crypto_full_ladder','shadow_forecaster') AND record_only AND evening AND predicted_at < '2026-08-02T10:48:06.452464Z' THEN 'unknown|crypto_ladder_evening_fix_unproven_running'
   WHEN domain='crypto' AND strategy IN ('crypto_full_ladder','shadow_forecaster') AND record_only THEN 'p_yes|crypto_ladder_venue_geometry'
   WHEN domain='crypto' AND strategy='directional' AND evening AND predicted_at >= '2026-07-14T23:33:16Z' THEN 'unknown|crypto_directional_evening_lognormal_era_unproven'
   WHEN domain='crypto' AND strategy='directional' AND strike_type='between' THEN 'p_yes|crypto_directional_between'
   WHEN domain='crypto' AND strategy='directional' AND ((strike_type='less' AND letter='T') OR (strike_type='greater' AND letter='B')) THEN 'p_yes|crypto_directional_tail_venue_proven_by_letter'
   WHEN domain='crypto' AND strategy='directional' THEN 'unknown|crypto_directional_tail_letter_ambiguous'
   -- ECONOMICS
   WHEN domain='economics' AND contract_id LIKE 'KXCPI-%' THEN 'not_p_yes|econ_cpi_yoy_vs_mom'
   WHEN domain='economics' AND contract_id ~ '^KXFEDDECISION-.*-H25$' THEN 'not_p_yes|econ_fed_h25_parsed_as_hold'
   WHEN domain='economics' AND contract_id ~ '^KX(PAYROLLS|RATECUTCOUNT)-[^-]+$' THEN 'not_p_yes|econ_strikeless_event_id'
   WHEN domain='economics' AND contract_id LIKE 'KXGDP-26Q1-%' THEN 'not_p_yes|econ_gdp_q1_priced_as_next_print'
   WHEN domain='economics' THEN 'unknown|econ_rule_based_plus_unrecorded_tracker'
   -- WEATHER
   WHEN domain='weather' AND strategy IN ('directional','weather_baseline') AND predicted_at >= '2026-09-20T16:28:15Z' THEN 'p_yes|weather_cell_geometry_207ccb271_running'
   WHEN domain='weather' AND strategy IN ('directional','weather_baseline') THEN 'not_p_yes|weather_survival_not_cell'
   -- NFL
   WHEN domain='nfl' AND model_id='nfl_v4' THEN 'not_p_yes|nfl_v4_season_future_as_single_game'
   WHEN domain='nfl' AND model_id='nfl_lf4_20260711' AND contract_id LIKE 'KXNFLGAME-%' THEN 'p_yes|nfl_lf4_ticker_team'
   -- MLB
   WHEN domain='mlb' AND mlbblk IS NULL THEN 'unknown|mlb_unparsed'
   WHEN domain='mlb' AND mlbblk[1] LIKE split_part(contract_id,'-',3)||'%' AND side='yes' THEN 'not_p_yes|mlb_away_slot_home_frame'
   WHEN domain='mlb' AND mlbblk[1] LIKE split_part(contract_id,'-',3)||'%' AND predicted_at >= '2026-07-03T00:19:40Z' THEN 'not_p_yes|mlb_away_slot_home_frame'
   WHEN domain='mlb' AND mlbblk[1] LIKE split_part(contract_id,'-',3)||'%' THEN 'unknown|mlb_away_slot_pre_f92_mix'
   WHEN domain='mlb' AND mlbblk[1] LIKE '%'||split_part(contract_id,'-',3) AND side='yes' THEN 'p_yes|mlb_home_slot'
   WHEN domain='mlb' AND mlbblk[1] LIKE '%'||split_part(contract_id,'-',3) AND predicted_at >= '2026-07-03T00:19:40Z' THEN 'p_yes|mlb_home_slot'
   WHEN domain='mlb' AND mlbblk[1] LIKE '%'||split_part(contract_id,'-',3) THEN 'unknown|mlb_home_slot_pre_f92_mix'
   ELSE 'unknown|UNCLASSIFIED'
  END AS label
  FROM cr
), ranked AS (
  SELECT *, row_number() OVER (PARTITION BY label ORDER BY predicted_at, contract_id) AS n FROM lab
)
SELECT json_build_object('q3_label', label, 'domain', domain, 'strategy', strategy, 'side', side,
  'record_only', record_only, 'model_id', model_id, 'contract_id', contract_id,
  'predicted_at', predicted_at, 'strike_type', strike_type)
FROM ranked WHERE n <= 3 ORDER BY label, n;
