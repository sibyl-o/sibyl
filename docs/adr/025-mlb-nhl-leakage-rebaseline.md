# ADR-025: MLB + NHL Leakage Removal & Gate Rebaseline

**Status:** Accepted (executed 2026-07-11, ratified post-hoc — solo-operator audit trail)
**Related:** ADR-024 (the NFL template: leakage fix → exact rebaseline → honest gate), ADR-021 (measurement-first), #1272/#1275/#1277/#1279/#1286 (campaign P0–P2 PRs), `docs/adr/024-nfl-gate-rebaseline.md` §Anti-pattern

## Context

The MLB/NHL campaign audit (4 parallel code auditors, 2026-07-11) found the
NFL v4 disease classes in both domains:

- **MLB**: `mlb_pitching_stats`/`mlb_batting_stats`/`mlb_statcast` are
  season-cumulative with NO date column — every training row featurized a
  game with stats including the game's own row and FUTURE games.
  `starter_era_diff` (leak-fed) was the #1 importance feature. Separately,
  the serve path never supplied starter ids (16/80 features NaN at every
  live predict, 21.9% of importance) and live-fetched weather the trainer
  never saw (#1272 fixed both).
- **NHL**: `nhl_skater_stats`/`nhl_goalie_stats` same construction — 7 of
  nhl_v1's 54 features leak-fed (15.8% of importance; 3 of the top 4:
  `away/home_team_plus_minus`, `pp_pct_diff`), plus a season-cumulative
  goalie fallback. Separately, the parser minted calendar-year seasons
  against an end-year DB — ALL 54 features NaN every Oct–Dec (#1275 fixed).

The #1049 promotion gate compares frozen registry metrics, so both
production bars (mlb_v1 0.5907/0.5935/0.2438; nhl_v1 0.579/0.654/0.2369)
were minted under leaky extractors and are unreproducible — the ADR-024
fictional-bar anti-pattern, recurring exactly as predicted.

## Decision

1. **Leak removal at the source** (#1279, #1286): the MLB cumulative
   extractors were DELETED (their honest strict-before twins already exist
   in `rolling.py`, computed from per-game boxscore tables); the NHL PP /
   PK / plus-minus blocks and the goalie cumulative fallback were removed
   (NHL has NO per-game substrate — prune-first, per panel adjudication).
   Dead frame queries removed from both trainers/plugins; denylist +
   absence tests pin every removed name.
2. **Bayesian blends OFF in both domains** (MLB config 0.4→0.0; NHL code
   default 0.4→0.0): both posteriors were trained in the leaky-feature era
   — blending leak-fitted coefficients into honest rebaselines reintroduces
   the bias. This also makes the gate's evaluated object (XGB + beta-cal)
   EXACTLY the deployed object. Re-enable only via honest posterior
   re-fits, as gated iteration candidates.
3. **Honest rebaselines force-promoted** (ADR-024 operator path):
   - **NHL: `nhl_honest_20260711`** — seasons 2022–2026, val 2026 (the
     completed 2025-26 season), n_val=1312, both calibrators fitted:
     **acc 0.5733, AUC 0.6167, Brier 0.2422**. vs nhl_v1's leak-era bar:
     ΔAUC −3.7pts (0.6540 → 0.6167) — BELOW the pre-committed 5pt
     escalation trigger, so the game-log ingest remains an iteration
     candidate, not an emergency. `nhl_v1` → deprecated; paper-nhl verified
     resolving the new model (registry flip confirmed; first live games
     ~Oct 7 — no production verification until then).
   - **MLB: `mlb_honest2_20260711`** — seasons 2022–2026, val 2026 (in-season through
     Jul 11), n_val=1414, both calibrators fitted: **acc 0.5406,
     AUC 0.5311, Brier 0.2518** — after the 2026 boxscore backfill
     (round 1 without it: 0.5115/0.4934, +3.8pts AUC recovered by
     substrate alone). Live within the hour: signals flowing on the
     night's games with real starter ids and fresh rolling features. `mlb_v1` →
     deprecated. THE FIRST REBASELINE ATTEMPT WAS INVALID (see §Third
     starvation layer below) — its artifact (`mlb_honest_20260711`,
     acc 0.5115 / AUC 0.4934) is retained for forensics and must never be
     cited as a bar.
4. **The weekly retrain timers (already enabled) now gate against
   truthful bars.** MLB additionally gets the live-secondary check: any
   gate-passing candidate must not regress live Brier over ~100–200
   settled (~12-15/day) before it sticks — anchor: the candidate's live
   Brier over its first ~100 settled vs the incumbent's live Brier over the
   preceding same-length window, tolerance +0.01 (operator-discretionary
   until codified). NHL gets the same check once ≥100 settled games exist
   after the Oct 7 opener; until then the weekly gate alone governs.

## The third starvation layer (round-1 rebaseline invalidated)

The first MLB honest retrain scored **AUC 0.4934 — below coin flip**. That
number was an ARTIFACT, not honest skill: `mlb_game_pitching`/
`mlb_game_batting` (the honest rolling family's source tables) were
backfill-only and had **ZERO rows for 2026** — the entire validation
season's rolling features were NaN, and the LIVE serve's rolling family had
been starved all season too (starvation layer three, after starter-ids and
weather). The fix: backfill 2026 boxscores (~1,413 games), then retrain
(`mlb_honest2_20260711`); the daily ingest now carries
`--include-boxscores` (#1279) so the tables stay fresh in-season.

**Lesson (recurring; same shape as the crypto vol chain):** fixing one
starvation layer exposes the next. VERIFY SUBSTRATE FRESHNESS — max(season)
per source table vs the val season — before trusting any retrain's
validation numbers. The DeepSeek panel leg flagged exactly this risk
pre-merge ("HIGH if the tables were significantly behind").

## Feature mapping: removed leaky → honest replacement

| Removed (leak-fed) | Honest twin | Status |
|---|---|---|
| MLB starter era/whip/k9/bb9 (cumulative) | `starter_era_14g/30g`, `starter_whip_14g/30g`, `starter_kbb_14g/30g` | shipped (rolling.py) |
| MLB team ops/slg/obp/avg (cumulative) | `team_ops_14g/30g`, hr/bb/so/iso 14g rates | shipped (rolling.py) |
| MLB starter ip_per_start | `starter_ip_avg_5`, `pitch_trend_5`, `rest_days` | shipped (rolling.py) |
| MLB bullpen_era family | **none** — `bullpen_era_14g` computable from per-game boxscores | gated iteration candidate |
| MLB starter_fip | **none** — computable from per-game HR/BB/K/IP | gated iteration candidate |
| MLB starter_whiff_pct | **none** — needs pitch-level data we don't ingest | not planned |
| NHL pp_pct / pp_goals_per_game / pk_pct / team_plus_minus | **none** — needs per-game skater logs (not ingested) | game-log ingest = escalation trigger ΔAUC>5pts (NOT hit: −3.7) |
| NHL goalie SV%/GAA cumulative fallback | strict-before PIT path over nhl_games (unchanged) | shipped |

## Consequences

- Both domains' paper books now run honest, reproducible models with
  truthful gate bars; the ADR-005 paper-autonomous weekly loop is restored
  end-to-end for mlb/nhl (it was already enabled — now it gates against
  reality).
- Live-measurement continuity: the MLB starved-era baseline (n=380 settled,
  Brier 0.1642, hit 0.9816, Jun 29–Jul 7) is the before-anchor; the
  post-fix window accrues under the new model ids so the scoreboard
  separates the eras cleanly. NOTE: those numbers reflect TRADED-CONTRACT
  SELECTION (the starved model still produced real probabilities via
  XGBoost NaN default-branches and traded mostly extreme-priced NO
  contracts — 98% hit on cheap NOs is selection, not model skill); they
  must never be read as starved-model quality nor compared against
  validation Brier.
- Operator gotchas recorded: the LIVE MLB paper config is
  `/etc/sibyl/paper-mlb.toml` (HYPHEN — separate from the repo's
  `configs/paper_mlb.toml`; blend=0.0 must be deployed there explicitly);
  cross-domain test pins live in other domains' test dirs (the NHL blend
  default pin sat in `tests/unit/domains/mlb/` — diff-scoped pre-push
  missed it, CI caught it); manual gmk registry mutations must source
  `/etc/sibyl/env` (ADR-024 gotcha, re-confirmed).
- Found during rollout (fixed in this PR): `MLBDomainPlugin.routing_health`
  AND `NHLDomainPlugin.routing_health` called a `fetch_one` method that
  never existed on their DB classes — both probes threw AttributeError on
  every check since they shipped, reporting healthy DBs as unhealthy
  (pre-existing; non-blocking for paper trading, but any future consumer
  gating on routing_health would have false-tripped). NFL's probe was fine
  (NFLDatabase has fetch_one). Root cause in the TEST: the routing-health
  stub defined the phantom `fetch_one`, making the mock MORE permissive
  than the real interface — stub methods must mirror the real class.
  Fix verified: `fetch_dataframe` is MLBDatabase's query method (the probe
  discards the return — try/except only, so the DataFrame return type is
  irrelevant); post-deploy journal shows the preflight warning gone.
- Anti-pattern tally: this is the second and third instance of the
  metadata-frozen-gate + leakage-fix rebaseline (ADR-024 predicted
  recurrence). If a fourth domain grows a same-game/cumulative feature
  source, apply this ADR's checklist: remove at source → verify substrate
  freshness → retrain → force-promote → document.
