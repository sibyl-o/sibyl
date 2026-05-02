# NFL v5 Retrain Plan — Off-Season Prep

**Status:** Pre-Aug 2026 prep (off-season window). Implementation target: August 2026.
**Owner:** sibyl/domains/nfl
**Predecessor:** v4 (production), trained 2025 season; no Beta calibrator, no Venn-Abers, sibling-dir Bayesian bug present.

This document is the off-season prep for NFL v5. It captures the lessons
applied across NHL/MLB/equities during the May 2026 cross-domain Bayesian
audit and the audit's specific findings for NFL.

## Audit findings (state of v4 today)

| Component | v4 state | Status |
|---|---|---|
| XGBoost win/spread/total | Trained, deployed | ✅ working |
| Beta calibrator | **No artifact** | ❌ trainer code exists; was never produced for v3 or v4 |
| Venn-ABERS | **No artifact** | ❌ same — trainer-side support, no artifact |
| Bayesian artifact | `models/nfl_bayesian_v1/bayesian/posterior.json` | ⚠️ exists; 3 features only; sibling-dir bug |
| Series-state-equivalent features | Not in extractor | ❌ no week-in-season, divisional, byes, playoff-stakes |

The audit (May 2026) confirmed the same sibling-dir bug class found in
NHL, MLB, and equities. Unlike those domains, NFL is off-season so no
production same-week impact — the right fix is to bundle it into v5.

## v5 retrain goals

1. **Match the calibration baseline of NHL/MLB/equities.** Beta calibrator
   + Venn-ABERS artifacts must ship with v5 (the trainer already has the
   code; just needs to run cleanly and persist).
2. **Bridge the Bayesian-XGBoost feature schema.** v4 Bayesian has only
   3 features (`spread_diff`, `rest_days`, `injury_load`) — too thin to
   contribute meaningful regime information. Retrain with a richer set
   that *also matches the extractor's current names* so no per-domain
   adapter is needed (the cleanest case: equities's `_load_macro_features`
   already produces what the artifact expects).
3. **Add NFL-specific situational features** that the v4 model lacks but
   are well-known to the public — and crucially, well-known to be
   *under-priced* by retail markets. Same logic as the NHL series-state
   features: not magic, just structure the model couldn't see before.

## Concrete feature additions (Tier 1, planned for v5)

| Feature | Definition | Rationale |
|---|---|---|
| `week_in_season` | 1-18 (regular) + 19-22 (playoffs) | Late-season teams play differently than early; explicit week is more useful than a continuous date proxy |
| `is_divisional` | Boolean: same division opponent | Divisional games are tighter (~2pt favorite advantage compresses to ~1pt empirically) |
| `is_primetime` | Boolean: SNF/MNF/TNF flag | Primetime visiting teams underperform vs Sunday-1pm baseline |
| `home_bye_last_week` / `away_bye_last_week` | Boolean: came off bye | ~1.5pt edge for off-bye historically; bigger when off-bye is also home |
| `playoff_implication_score` | Continuous: how much current week's outcome shifts each team's projected playoff probability | Captures motivation differential late season |
| `weather_extreme` | Boolean: outdoor + temp < 20°F or wind > 20mph | Compressed scoring + flips totals; underdog favorite for unders |
| `qb_starts_continuity` | Int: # weeks current QB has started | Backup-QB markets are systematically over-shaded toward the team's "true" rating |

These are deliberately simple and inferable from existing data sources
(`nflfastR`-style schedule + weather + injury report). No new external
APIs required. Implementation goes into a new
`src/sibyl/domains/nfl/features/situational_v5.py` (mirror of the NHL
`series_state.py` pattern).

## Bayesian retrain scope

The current 3-feature artifact (`spread_diff`, `rest_days`, `injury_load`)
adds little signal beyond what XGBoost already captures. The v5 Bayesian
should be designed for the **regime overlay** role, not as a redundant
team-strength model.

Proposed Bayesian feature set (15-20 features, all macro/structural —
NOT per-game):

- Week-of-season (1 feature)
- Day-of-week / primetime flag (2 features)
- Weather composite (3 features: temp deviation, wind, precip)
- Injury-load differential (1 feature; pre-existing)
- Rest differential (1 feature; pre-existing)
- Travel distance + back-to-back-road indicator (2 features)
- Public-betting-line context (movement direction, sharp/square split)
   (3-4 features; requires consensus odds feed)
- Home-coach / road-coach random effects (2 random-effect groups, like
  NHL's `goalie_home`/`goalie_away`)

Random-effect groups make NFL Bayesian a true partial-pooling regime model
(team strength shrinks low-sample teams toward the population mean) rather
than a flat-fixed-effects logistic.

## DATA PREREQUISITE (discovered 2026-05-02 during v4.1 attempt)

The current NucBox Postgres has only the **2025 season** in the `games`
table (285 completed games). v3 and v4 were trained against data that is
no longer present here — this NucBox was bootstrapped with a partial
ingest. Before any retrain can run:

```bash
# Backfill 2022-2024 schedules + scores via nflreadr.
# Run on NucBox where the DB lives:
ssh gmk
cd /home/sibyl/sibyl
Rscript src/sibyl/domains/nfl/ingestion/ingest_current_season.R --season 2022
Rscript src/sibyl/domains/nfl/ingestion/ingest_current_season.R --season 2023
Rscript src/sibyl/domains/nfl/ingestion/ingest_current_season.R --season 2024
# Plus pbp / tracking / injuries / qbr for each — see deploy/ for systemd
# timer wiring.
```

Until backfill lands, ``sibyl train nfl --seasons 2022,2023,2024`` will
fail with "No completed games found". This is a one-time prep cost and
should happen well before August so retrain timing isn't bottlenecked
on it.

## Checklist for August 2026 retrain

- [ ] Build `nfl/features/situational_v5.py` with the 7 Tier 1 features above. Tests in `tests/unit/domains/nfl/features/test_situational_v5.py`.
- [ ] Verify NFL trainer's `_fit_beta_calibration` + `_fit_venn_abers` produce artifacts on a v4-equivalent training run; if not, debug.
- [ ] Run v5 XGBoost training: `uv run sibyl train nfl --seasons 2022,2023,2024,2025 --val-season 2026` (assumes 2026 played-games available — schedule timing dependent). Confirm `models/nfl_v5/` ships with `beta_cal.json`, `venn_abers.json`, `feature_names.json`.
- [ ] Validate v5 via the generalized refit script: `scripts/refit_beta_cal.py --domain nfl --n-games 250` (NFL needs to be added to `_DOMAIN_REPLAYS` first — same template as NHL/MLB).
- [ ] Bayesian retrain: write `bayesian/train_nfl_v5.R` (mirror of `train_nhl.R`); export to `models/nfl_bayesian_v5/bayesian/posterior.json`.
- [ ] Run `scripts/validate_bayesian.py --domain nfl` against the new artifact. Activation gate: OOS Brier < 0.245 AND ECE < 0.05.
- [ ] Update `paper_nfl.toml` to point at `models/nfl_v5`. Restart `sibyl-paper-nfl` on NucBox. Confirm load lines: Beta cal, Venn-ABERS, NFL Bayesian (via sibling-dir helper).
- [ ] Add NFL adapter to `nfl/bayesian_expert.py` only if feature names diverge — preferably retrain Bayesian to match extractor exactly so no adapter is needed.

## Timeline

- **June-July 2026**: Implement situational_v5 features. Land in main behind a config flag (off by default) so v4 production is undisturbed.
- **Late July**: Run trial v5 training. Validate artifacts. Resolve any feature-engineering bugs caught by walk-forward backtest.
- **Mid-August**: Bayesian retrain via R/Stan. Run validation script. Iterate if validation gate fails.
- **Late August** (preseason): Promote v5 to paper trading. Soak through Week 1 paper before any LiveTrader change.
- **Mid-September** (Week 2-3): Promote to production if paper performance matches expectations.

## Out of scope for v5

- Deep learning experts (TFT, PatchTST, etc.) — NFL has < 300 games/season; sample size doesn't justify.
- Per-player random effects (offensive line, key receivers) — adds complexity, likely overfits at NFL sample sizes.
- Cross-domain features (equities macro, crypto vol) — speculative; revisit for v6.

## Risks

- **Bayesian retrain failure mode**: prior R/Stan workflow may bit-rot. Mitigation: run a smoke test on the existing `train_nhl.R` first to confirm the toolchain still works, before starting NFL-specific Stan code.
- **Schedule slip**: if v5 isn't ready by Week 1, leave v4 in production. Calibration improvements alone (Beta + Venn-Abers in v4 retrain) are higher-priority than new features. A v4.1 rerun with calibrators is a viable fallback.
- **In-sample overfit on new features**: enforced by the generalized refit script's OOS gate. Same protocol as the NHL/MLB workflow.

## What this plan does *not* commit to

This is prep, not a commitment. The retrain happens August 2026 only if:
1. v4 production performance has not materially degraded (current Brier baseline holds).
2. The 7 Tier 1 features survive walk-forward backtest (no leakage, real signal).
3. The R/Stan toolchain is in working order.

If any of those fail, fall back to v4.1 (calibrators only, no new features).
