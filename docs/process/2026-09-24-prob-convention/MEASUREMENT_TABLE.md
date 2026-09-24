# What each `alpha_event_ledger.predicted_prob` is a probability OF

Measured 2026-09-24 on gmk, read-only. This is step 1 of the probability-convention lane: the
table the recorded-convention design is reviewed against.

## Evidence (all verbatim, none re-typed)

Files in this directory unless marked. The two raw agent-output JSONs are kept OUT of the repo (size) in
`/Users/dro/rice/sibyl/.claude/handoff/2026-09-24/pconv/`.

| File | What |
|---|---|
| `q1_groupby.sql` / `.out` | `GROUP BY domain, strategy, side, record_only, is_backtest` over ALL rows, `SET default_transaction_read_only = on`, measured `2026-09-24 21:54:49.150043+00` |
| `trace_verify_raw.json` (handoff dir) | 5 code-path tracers (one per writer group), each followed by an adversarial verifier told to refute it, plus an inventory of every `predicted_prob` consumer (workflow `wf_1d486901-bac`, 11 agents). The per-cell proofs with `file:line@sha` live here. |
| `q3_classify.sql` / `.out` | **The adjudicated rules below**, expressed as ONE `CASE` and run read-only, measured `2026-09-24 23:00:25.501851+00`. Every row lands in exactly one rule; **0 rows `UNCLASSIFIED`**. |
| `q2_classify.sql` / `.out` | SUPERSEDED by q3. It carried the lead's extrapolation of the ladder/shadow evening and post-expiry mechanisms onto crypto `directional`, and it filed validity failures under `not_p_yes`. Kept to show the correction. |
| `refute_crypto_directional_raw.json` (handoff dir) | Two independent refuters of that extrapolation (workflow `wf_2fa5af41-727`). Both NARROWED or REFUTED it: 493 rows → at most 147, unproven. |
| `q6_dir.*`, `q7_dirlabel.*` | Crypto `directional` geometry by ticker letter and timing bucket: every letter-fallback geometry is post-close or evening era 3. |
| `q4_late.*`, `q5_weather_late.*` | Timing: rows predicted at or after settle or after the target day's 10:00 cutoff (tau's review point 1; see `DESIGN_PROPOSAL.md`). |

Rules of evidence:

- **No convention was inferred from the data.** No agent queried `predicted_prob` values or any statistic of them.
  SQL was used only for identity/time facts (counts, contract ids, timestamps, strike geometry).
- **The code that wrote a row is the code RUNNING on gmk at `predicted_at`**, not HEAD. A commit date is when code
  existed, not when it ran. A pull does not restart a persistent daemon. Where the restart onto a boundary commit is
  unproven, that window is `UNKNOWN`. (The user journal on gmk starts 2026-09-18, so July restarts are unrecoverable.)
- **Adjudication:** where a verifier NARROWED or REFUTED a tracer, the narrower verdict is used.
- The ledger's rule today (`alpha_event_ledger.py:855-858`): `predicted_prob = meta['forecast_prob']` if stamped, else
  `signal.model_prob`. **Which branch ran is not recorded on the row.** That is the gap this lane closes.

## Vocabulary

- `P_YES`: the probability that THIS row's `contract_id` settles YES at the venue.
- `NOT_P_YES`: proven, per row, to be a probability of a DIFFERENT event than the venue settles (wrong period,
  geometry, team or expiry). Validity failures (stamped after close, lookahead) are NOT this label; they stay `UNKNOWN`
  here and belong to the validity axis (see `DESIGN_PROPOSAL.md`).
- `UNKNOWN`: the code history cannot establish it. This includes row-level mixtures that no column can separate.
- `NOT_PROBABILITY`: not a probability of any event.
- `P_SIDE` (the lane's original framing): **no cell is proven pure P_SIDE.** Even the canonical corruption
  (crypto `signal_ensemble`, ADR-021 #24) is a row-level MIXTURE of P(side), P(YES) and a market-price mean.
  The dominant real failure is **event identity**, not side: the value is a P(YES) of the wrong event.

## The table (row counts from `q3_classify.out`)

| Rule (`q3_classify.sql`) | domain / strategy | side, record_only | rows | convention | Code-path proof (full chain in `trace_verify_raw.json`) |
|---|---|---|---:|---|---|
| `crypto_ladder_venue_geometry` | crypto / crypto_full_ladder, shadow_forecaster | no+yes, t | 924,876 + 652,169 | **P_YES** | `domains/crypto/model.py` `_coherent_partition_for_event`, then `event_ladder.band_probabilities`: probs keyed by each venue ticker ("ticker → P(bracket settles YES)", `event_ladder.py:81`). Geometry is Kalshi's own `strike_type/floor/cap` (`schemas.py` `parse_market_listing`), with no letter guess. Writers: `live_trader.py:5343-5371@d296a1358` (HEAD ~7021-7086) and `shadow_forecaster.record_event_ladder`, both stamping `forecast_prob=p_yes`. |
| `crypto_ladder_evening_wrong_expiry_tte0` | crypto / ladder, shadow | all, t | 526 + 526 | NOT_P_YES | WRONG EXPIRY, a different event. Before `42255b508` reached gmk disk (2026-07-15T21:23:49Z), `parser.py:279` (`(hour_et - utc_offset_h) % 24`, date not carried) stamped ET-evening events (HH 20-23) as expiring 24h early. The lognormal ladder at tte=0 returns a flat 0.5 (`event_ladder.py:214-215`). |
| `crypto_ladder_evening_fix_unproven_running` | crypto / ladder, shadow | all, t | 120,474 + 67,572 | UNKNOWN | Evening rows from the fix reaching disk until 2026-08-02T10:48:06.452464Z, the first row that proves a process running it. |
| `crypto_post_close_validity` | crypto / ladder, shadow, directional | all | 50,748 + 29,400 + 468 | UNKNOWN | Stamped at or after the ticker-encoded expiry. The orientation is P(YES), but this is a VALIDITY failure (post-close), which is not this column's axis, so these rows are never upgraded. Note: every `less`+B and `greater`+T directional row (the letter-fallback geometries) falls here or in the next row (`q7_dirlabel.out`). A closed market has left the scan cache, so it is parsed from its letter. |
| `crypto_directional_evening_lognormal_era_unproven` | crypto / directional | no+yes, f | 147 | UNKNOWN | Evening rows after `f0024783b` (the lognormal ladder) reached gmk disk (2026-07-14T23:33:16Z). The 0.5 sentinel is plausible, but the tournament daemons' restart onto it is unproven. |
| `crypto_directional_between` | crypto / directional | no+yes, f | 8,076 | **P_YES** | Tournament variant books (`challenger_name` ∈ baseline/aggressive/conservative) with no ensemble wrap. `directional.py:1001` snapshots `forecast_prob` BEFORE the NO flip at `:1013`, then stamps it at `:1344@1557713ef`. Exits carry raw P(YES). `between` comes only from venue geometry. Evening rows before `f0024783b` are XGB outputs, not sentinels. The intrinsic tte=0 branches return confidence 0.0 and are dropped at `directional.py:829` before any Signal exists (`refute_crypto_directional_raw.json`). |
| `crypto_directional_tail_venue_proven_by_letter` | crypto / directional | yes, f | 1,942 | **P_YES** | All `less`+T. The letter fallback yields only T→greater and B→less (`parser.py _make_metadata:262`), so `less` on a T ticker must be venue geometry. |
| `crypto_shadow_observe_mixed_parse_and_intrinsic` | crypto / shadow_forecaster | no+yes, f | 5,405 | UNKNOWN | `observe()` parsed through a scan cache holding only the capped traded ladder (`bracket_scan.py:226@f724ec1f0`). It also has NO confidence gate, so the intrinsic tte=0 branch reaches the ledger here. A per-row mixture. |
| `crypto_ensemble_row_mixture` | crypto / signal_ensemble | no+yes, f | 13,222 | UNKNOWN | The main paper-crypto book auto-wrapped `[Directional, MeanReversion]` (`factory.py:1059-1060`, `:730-769@1557713ef`). Each row is a confidence-weighted blend of a directional entry (P(NO) pre-2b1d6e5a1, P(YES) after), a directional exit (raw P(YES), mis-converted to P(NO) after 2b1d6e5a1), and a mean-reversion rolling mean YES market price. The children's identities were discarded before 59b17e89a. |
| `econ_cpi_yoy_vs_mom` | economics / directional | no+yes | 50 + 23 | NOT_P_YES | P(CPI **YoY** > T) written against a **MoM** contract (`distribution_model.py:9,47`; the rule `_predict_cpi` ignores the threshold). |
| `econ_fed_h25_parsed_as_hold` | economics / directional | no+yes | 18 + 3 | NOT_P_YES | `economics/parser.py:335-336` maps `H`→`hold`, so a "hike 25bp" contract is priced as P(hold). |
| `econ_gdp_q1_priced_as_next_print` | economics / directional | no+yes | 138 + 1 | NOT_P_YES | Features are as-of now (`features.py:657`, GDPNow mean); 2026Q1 had already printed, so this is P(the next print > T). |
| `econ_strikeless_event_id` | economics / directional | no | 3,226 | NOT_P_YES | `KXPAYROLLS-26MMM` / `KXRATECUTCOUNT-26DEC31` are event-level ids with no YES contract; a threshold-free heuristic. 0 ever settled; all 3,226 are the quarantined rows. |
| `econ_rule_based_plus_unrecorded_tracker` | economics / directional | no+yes | 953 + 5 | UNKNOWN | **The economics experts never loaded**: `model_dir="@production"` is passed raw (`factory.py:740@9fb96f1d6`, and in every version since 5b4c4c7cc), and `/home/sibyl/sibyl/@production` does not exist on gmk. Trade logs show `model_type='rule_based'` on every economics signal. Then `calibration_tracker.adjusted_prob` may replace the value with a bucket YES-rate built partly from pre-b11f2800f side-relative tallies; whether it fired is unrecorded. |
| `weather_cell_geometry_207ccb271_running` | weather / directional, weather_baseline | all | 80 + 85 + 724 | **P_YES** | `weather/model.py:457/505/708/820@9fb96f1d6`: the cell mass `S(lo)-S(hi)` of a venue-placed cell (`parser.py:157-252` cut points). The model refuses when a cell cannot be placed. Boundary: `sibyl-paper-weather` restarted onto 207ccb271 at 2026-09-20T16:28:15Z (journal-proven). |
| `weather_survival_not_cell` | weather / directional, weather_baseline | all | 992 + 4,921 + 2,014 | NOT_P_YES | Before 207ccb271, `p = P(daily high > strike)` for EVERY leg regardless of letter. That is ≈P(NO) for T-less legs, and for B legs a survival probability rather than the cell's mass. |
| `nfl_lf4_ticker_team` | nfl / directional | no+yes | 356 + 111 | **P_YES** | `nfl/parser.py:206,214` (`is_home = team == home`), then `nfl/model.py:553-565` `clamp(home_win_prob if is_home else 1 - home_win_prob)` = P(ticker team wins). Entries are snapshotted before the flip; exits are unflipped. |
| `nfl_v4_season_future_as_single_game` | nfl / directional | no | 6,265 | NOT_P_YES | `KXNFL-26-WIN-{TEAM}` season futures priced as a single game against an empty opponent (`nfl/model.py@d354ba1ee:232,380-381`). `abeba5a41` is the first commit that refuses. |
| `mlb_home_slot` | mlb / directional | yes (all) + no (from 2026-07-03T00:19:40Z) | 51 + 582 | **P_YES** | `mlb/model.py:656-657@9fb96f1d6` returns `home_win_prob` for 'win' and ignores `is_home`. For a HOME-team ticker that equals P(YES). |
| `mlb_away_slot_home_frame` | mlb / directional | yes (all) + no (post) | 109 + 185 | NOT_P_YES | The same line on an AWAY-team ticker: P(home wins) = the model's P(this contract NO). **This is a trading bug at HEAD**, not only a measurement bug. |
| `mlb_home_slot_pre_f92_mix` / `mlb_away_slot_pre_f92_mix` | mlb / directional | no, before 2026-07-03T00:19:40Z | 328 + 28 | UNKNOWN | Pre-f92 (and the unproven restart window) mixes NO entries (P_SIDE) with exits of held YES (P_YES), and nothing on the row says which. |
| `eq_rank_only_nan` | equities / equities_slate | NULL, t | 8,477 | NOT_PROBABILITY | `predicted_prob = RANK_ONLY_PREDICTED_PROB = float('nan')` (`equities_slate_ledger.py:150,276,416-423`). The content is `predicted_rank` of the Festina composite. |
| — | nfl/mlb/nhl cohort_runner | — | 0 | (would be UNKNOWN) | Zero rows for all time: the scan filter `getattr(parsed,'home_team','')` reads a `ContractMetadata` attribute that does not exist (`extra` holds it), so every market is dropped. If it wrote, the value would be raw P(home) under `side='yes'`, which is NOT_P_YES on away tickers. |

**Totals by convention** (summed from `q3_classify.out` with awk): P_YES 1,589,052 · NOT_P_YES 18,997 ·
UNKNOWN 288,750 · NOT_PROBABILITY 8,477 · total 1,905,276, with 0 rows `UNCLASSIFIED`. q1's total was 1,905,274; the
difference is 2 live rows written in between.

## Findings outside this lane (for the owner, not fixed here)

1. **MLB away-team contracts are TRADED with the home team's win probability** (`mlb/model.py:656-657@9fb96f1d6`).
   Tracked as **#2315** (open).
   MLB is pinned off the ledger by config since 2026-08-08. An unpin restores recording and trading at the buggy frame.
2. **Economics has never run its Bayesian/per-indicator experts on gmk** (`model_dir="@production"` is unresolved for
   economics only). The ledger's `model_dir='models/economics_bayesian_v3'` names an artifact that produced none of the
   4,417 rows.
3. **Side-relative readers in the validator/settlement channel:** `research/binary_gate.py:178` (tau),
   `scripts/alpha_decay_watcher.py:158` (a live unit) and `monitoring/portal_routes.py:4849` read `signal_predicted_prob`
   as P(YES). `learning/drift_detector.py:51` and `monitoring/calibration_drift_alerting.py:116` read
   `SettlementEvent.predicted_prob` raw, and the latter SPAWNS REFITS. These are a different channel from the ledger
   column; listed in `trace_verify_raw.json` → `consumers`.
4. `domains/equities/streaming_residual.py:82-85`'s docstring says equities `predicted_prob` is "a rank-derived score in
   [0, 1]". It is NaN.
5. Crypto rows stamped after expiry (80,616 non-quarantined; q3 `crypto_post_close_validity`) are non-forecasts that the
   producer should never have recorded. That is a writer guard plus a validity/quarantine decision, separate from labeling.
