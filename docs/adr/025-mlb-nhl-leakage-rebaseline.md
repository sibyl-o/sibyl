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

## §4 codification (2026-07-16 — panel 6/6 + operator sign-off)

Decision item 4 left the live-secondary check "operator-discretionary until
codified". This amendment codifies it. Context: two parallel operator
sessions independently signed §4 rules for the mlb_20260712 cycle — the
market-baseline look-1 rule (signed 2026-07-15, deployed as
`sibyl-adr025-mlb-look1.timer`) and a hybrid anchored-excess variant (signed
2026-07-16, not deployed). The panel adjudicated the collision 6/6.

**1. Look-1 preserved untouched.** The first-signed-and-deployed rule wins:
look-1 of mlb_20260712 runs EXACTLY as recorded in
`docs/runbooks/jul20-checkpoint-2026.md` §1 (market baseline, n≥100,
tolerance +0.01, ceiling 0.25, fail→revoke). The later-signed hybrid does
NOT replace or shadow it this cycle — a rule swap after interim data has
been seen is tainted regardless of whether the replacement is stricter, and
no advisory looks run alongside (the hybrid is retro-validated post-cycle
only, on the frozen look-1 window).

**2. The forward gate (look-2+, NHL from Oct-7, all future sports
promotions).** Implementation: `sibyl.autopilot.live_secondary.
evaluate_forward_gate`; runnable via `scripts/check_mlb_live_secondary.py
--baseline forward`.

- **Comparator**: same-game market-paired excess = Brier_model −
  Brier_market over the candidate's first-n genuine pre-game settled games
  (the look-1 pairing, kept because a candidate's window and the incumbent's
  window are never the same games across a handover — the market is the
  bridge).
- **Anchor**: the last VALID production model's live excess. For MLB:
  mlb_v1's **−0.0096** over its 19 paired pre-game live games (the last
  production model with an uncontaminated window; mlb_honest2_20260711 has
  none, ever).
- **Checkpoints**: cumulative paired-game counts **n = 19 / 50 / 100**
  (19 matches the anchor's own sample size). At each reached checkpoint,
  windows are prefixes (first-n), so re-runs replay identically.
- **Tolerance**: τ(n) = 0.01·√(100/n) — noise-scaled so the earliest
  checkpoint is not the strictest (τ(19)≈0.0229, τ(50)≈0.0141, τ(100)=0.01).
- **Verdicts**: FAIL iff excess > anchor + τ(n) at ANY reached checkpoint
  (earliest breach renders, later data cannot un-fail it); PASS renders only
  at the final checkpoint; otherwise ACCUMULATING = **default-stick** (the
  candidate keeps serving).
- **Ceiling**: the look-1 absolute-skill guardrail (live Brier ≤ 0.25)
  applies at the FINAL checkpoint only — at n=19 a genuinely-skillful model
  breaches a plain ceiling too often on sampling noise, and the paired
  excess test already kills catastrophic models early.

**3. Fail action codified: AUTO-REVOKE** (panel 5/6). On FAIL, the
candidate's production status is revoked and production falls back to the
market-follower baseline (never to a deprecated incumbent with an invalid
live record). Narrow pre-declared process-failure exception set — the ONLY
grounds for not executing the revoke: (a) data-pipeline failure (quote or
outcome ingestion outage corrupting the window), (b) market/venue outage,
(c) a verifiable bug in the gate implementation itself. The operator reviews
the *process*, never the *verdict*. Verdict surfacing follows the deployed
look-1 pattern (a daily watch timer journals ACCUMULATING/VERDICT and goes
RED on FAIL; the registry flip is operator-executed against the pre-declared
rule — "auto" means no discretion on the verdict, not an unattended
actuator). A stalled paired-count (quotes not accruing) shows up as a
perpetual ACCUMULATING with `n_no_market` climbing — that is a data-pipeline
process failure per (a), not a gate verdict.

**4. Min-incumbent-window precondition** (`sports_promotion.
auto_promote_domain`): a metric-winning candidate is HELD while the
incumbent's clean settled live-game count is in (0, 50) — displacing an
incumbent mid-window destroys the only live evidence this §4 check can ever
collect for it (the mlb_honest2_20260711 lesson: displaced after 1 day,
leaving no valid window, which forced the look-1 waiver). Zero games
(off-season / pre-first-settle) does not bind — there is no in-flight
window to protect, and holding would wedge legitimate off-season promotions
(e.g. NFL's pre-Sep-9 upgrade). Env `SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N`
(0 disables). The count is clean settled live GAMES (mlb: the pre-game
per-game reduction; other sports: distinct settled events, clean under the
live-trader game-start guard). Note the forward gate itself accrues on the
PAIRED subset (games with a usable quote) — where quote coverage is
materially below 100% the paired window lags this count; MLB decision-time
quote coverage is ~100%, and any displacing candidate is itself subject to
the forward gate, which bounds the residual risk.

**5. Operational checks recorded with the codification:**
- MLB accrual rate: the "~2 clean games/day" scare (2026-07-16) was an
  artifact of the Jul 13–16 All-Star break, not a pipeline defect. No
  dedicated job — the deployed daily `sibyl-adr025-mlb-look1.timer` already
  reports the running `n=X/100` clean-game count, so a normal post-break
  slate shows `n` jump ~12–15 on Jul 18 (panel-adjudicated 6/6: don't add
  redundant scheduled infra for a non-gate sanity check the watch covers).
- NHL forward-gate wiring: **DONE 2026-07-17** (not deferred to a pre-Oct-7
  reminder). `make_nhl_game_start_resolver` (`live_secondary.py`) resolves the
  scheduled start from `nhl_games.game_start_utc` keyed on the FULL
  `contract_id` (the bare `event_ticker` lacks the `-TEAM` suffix
  `NHLContractParser` needs), reusing the same parser + date-proximity SQL as
  `LiveTrader._resolve_nhl_game_start`; `reduce_pregame_events` takes a
  `game_start_resolver` seam; `check_mlb_live_secondary.py --domain nhl` picks
  it. Live-verified on gmk (5/5 real 2025-26 games round-tripped to their true
  start). The ONLY residual is data-bound: NHL's forward-gate anchor (its
  production model's live market excess) can't be derived until NHL accrues a
  live paired window post-Oct-7 — until then `--baseline forward --domain nhl`
  honestly returns ACCUMULATING/INSUFFICIENT and requires an explicit
  `--anchor-excess` (the default is mlb_v1's). NHL's FIRST cycle, like MLB
  look-1, will use `--baseline market` (no valid incumbent window yet).
