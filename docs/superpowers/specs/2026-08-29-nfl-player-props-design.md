# NFL Player Props on Kalshi — Design (DRAFT, pending operator approval)

**Date:** 2026-08-29 (kickoff Sep 9/10 — 11 days)
**Status:** DESIGN APPROVED by operator 2026-08-29 12:12 EDT (incl. the manual sportsbook execution lane, §7.1). Implementation plan: `docs/superpowers/plans/2026-08-29-nfl-props-phase0.md`
**Inputs:** live Kalshi public-API probe; gmk PG probe; 6-reader + critic repo map (Workflow `wf_b2ea559b-057`, 281 tool calls); 7-leg expert panel (raw legs in `.claude/handoff/2026-08-29/props_panel_raw.md`, adjudicated in §11)
**Governs under:** ADR-027 (satellite mandate), ADR-021 (measurement-first), ADR-025 §4 (forward gate), ADR-004 §7 (live-routing floor)

## 0. One-paragraph answer

Kalshi lists NFL player props as **ladders of independent binary `greater` contracts** (`KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350`, `floor_strike=349.5`) — the weather exceedance-ladder shape, not a partition. The books are ~100-300× thinner than the game-winner market and maker-dominated (asks of 500-3,000 contracts against bids of 19-40; 15-50¢ spreads off the traded rungs), so for a $100 live / $1,000 paper operator **props do not increase returns on small wagers** — the panel was unanimous, and Sibyl's own sizing path proves it (an 8¢ rung is a $4 wager; fees and the favorite-longshot bias tax the cheap tails hardest). What props do offer is **information per game**: ~12 player-stat ladders settle per game against a real two-sided quote, so a market-paired verdict of the kind that took MLB two months is reachable in a few NFL weeks — the ADR-027 D3 throughput argument, honestly counted in game clusters. Sibyl has the substrate (play-by-play 2010-2025 with per-play player ids, snap counts, rosters with jersey numbers, the 2026 schedule with named starting QBs) and the ladder machinery (weather PAVA, crypto scan-cache/event-ladder, the CRPS prototype), but **every NFL seam is game-grain** and would fail silently on a prop ticker, and the registry allows one `production` model per domain. The design is therefore **C → B**: a record-only **ladder observer** as a new `nfl_props` domain (hourly capture of every open ladder with quotes plus a results sweep — Kalshi rotates settled markets out of its API after ~2-3 months, so the observer is the archive and there is no 2025 Kalshi history to backfill; cheap baselines scored against the decision-time market ladder as ladders settle — this *is* the ADR-027 D0 instrument for NFL), then, **only if the first paired read (n=19 game clusters, ≈Sep 22) shows a baseline beating the market net of costs**, a market-anchored distributional model paper-traded under a game-keyed exposure unit and a pre-registered gate; live capital (1-5 contracts per rung, ≤$6/game) only after the gate and the ADR-004 floor. (An earlier draft flagged the NFL scanner's `KXNFL` series entry as a P1 — `KXNFLGAME` is its own series and `KXNFL` returns zero events — but #2000 had already fixed it upstream the same morning; see Appendix A.1.)

## 1. Premise check

**Claim under test:** "prop betting is a way to increase returns on small wagers."

**Refuted in dollar terms (panel 7/7):**
- Bids are 19-40 contracts deep 12 days out; the sizing path is `int($/price)` capped at 50 contracts, Baker-McHale shrinkage zeroes edges <~4.5¢, and the 0-5¢/5-15¢ buckets demand 4×/2.2× `min_edge`. An 8¢ rung is ≤$4; a 50¢ moneyline is $25. Props *shrink* dollar exposure.
- Round-trip taker cost at a traded 50¢ rung ≈ 3.5¢ fee + 3-5¢ spread → ~5-6¢ minimum edge before any model edge; at untraded rungs (Purdy 250+: 25/53) crossing costs 14¢ one way — no plausible edge survives. Exit = buying the other side = a second fee.
- ADR-027 D5: cheap tails are typically *over*-priced; convexity is a payoff shape, not edge. The 1+/2+ TD and 350+ passing rungs are the worst-priced, worst-taxed part of the ladder.

**Supported:**
- **Information per game.** Week-1 ladders: PASSYDS 17-18 rungs, RECYDS 44-51, RSHYDS 32, REC 37-43, TD 16-18. A slate yields ~16 games × ~12 player-stat ladders ≈ 190 ladders, each settling against a two-sided quote, versus 16 binary outcomes.
- **A younger, thinner, retail-flow market** (preseason median ~10k contracts/market vs 2.66M for KXNFLGAME) with many rungs per belief — more room for a coherent distribution to find a mispriced rung than a moneyline offers.
- **A free market-implied distribution**: PAVA over a ladder's mids gives the market's CDF — the ADR-027 D1 benchmark, natively.

**Unit of analysis (the correction the panel earned):** rungs of a ladder are one scalar (perfectly dependent); ladders within a game share game script, pace, weather and the QB (receiving ladders are mechanically tied to the passing ladder). So: **scoring unit = player-game-stat ladder; independence unit = game cluster (~16/week).** Props do not turn 16 games into hundreds of trials — they make each game-level observation far more informative. Report `n_rungs`, `n_ladders`, `n_games`; gate on games. **Count assignments, not measurements.**

## 2. ADR-027 compliance — sequenced, not dodged

- **D0.** A prop *sleeve* is discovery widening. A record-only *observer* is the D0 instrument: it stamps real quotes at decision time, settles, and pairs — for NFL, which today has zero settled live rows and a paper path that persists `edge_vs_market = 0.0` from model-seeded prices. Crypto's paired read (model loses) satisfies D0 literally; this design does not lean on that reading — Phase 0 places no orders and emits no routable signals either way.
- **D1.** Phase 0 threads the scanner's real `yes_bid/yes_ask` into `register_contract(..., quote_source="kalshi_live")` for `nfl_props` and stamps `quote_bid/ask/observed_at` with **no fallback**; a rung with a one-sided or >20¢ quote is market-ineligible and excluded from the paired score, never defaulted. (The same fix should be applied to the NFL game book — `factory.py:3525` gates the real-quote sweep on `"crypto" in domain_names` — flagged as a follow-up, not folded in.)
- **D3.** Props are the highest information-per-week domain Sibyl can add; the candidate count is capped at one model family + three baselines in season one. If the first paired reads say significance needs >12 months, it is labelled a hobby at the n=19 look, not after a season.
- **D5.** Tails (<20¢, >80¢) are recorded, never traded.
- **Prereg discipline.** The pre-registration (§6) is committed and locked **before the first Sep 10 settlement**; amendments forward-only.

## 3. Architecture — C then B, never A

**Decision: a new domain `nfl_props`, built observer-first.** Forced by structure, not taste:
1. `model_registry` has a partial UNIQUE index `(domain) WHERE status='production'` (migration 003:60-61); the ledger's `model_id` is an FK to it. A prop model cannot be `production` under `nfl` while `nfl_lf4_20260711` holds the slot.
2. `scoreboard._BINARY_GAME_TICKER_PREFIXES["nfl"] = ("KXNFLGAME-",)` — prop rows under `nfl` accrue with no series and never trigger a recompute.
3. The score shape (ladder) and gate metric differ, so the domain-keyed routing tables (`_LEDGER_DOMAINS`, `ScoreboardConfig`, `BINARY_LEDGER_DOMAINS`, `LIVE_GATE_DOMAINS`, `autopilot.toml`) need an explicit entry anyway; they are test-pinned together (`test_scoreboard_gate_consistency.py`), which is the safety net for adding one.

**Why not A.** Every game-grain seam (Appendix A.3) fails *silently* on a prop: parser claims-then-drops, scanner discards geometry, generator filters unknown types with no log line, model returns 0.5, dedup passes unknown types through, risk group `None` skips the correlation layer, ledger guard terminally drops the row. A is less code today and a permanent conflation of two models in one slot, one gate, one series.

**Parser precedence (must ship with P0-2).** `NFLContractParser.can_handle` is `startswith("KXNFL")`. Narrow `NFL_PREFIXES` to the series it actually parses (`KXNFLGAME`, `KXNFL-`, `KXSB`, `KXAFC`, `KXNFC`, `KXNFLDIV`, `KXNFLMVP`), register `nfl_props` ahead of `nfl`, and add a regression test that no configured prop series is claimed by `nfl`. An unparsed ticker must be **unroutable**, never risk-group `None`.

### 3.1 Components

| # | Component | Path | Phase |
|---|---|---|---|
| P0-1 | **Scanner series fix (P1, independent of props):** add `KXNFLGAME` to `NFL_SERIES_TICKERS`; test mocks `get_events` per series and asserts the game series is queried | `domains/nfl/market_scanner.py:32-40` | 0 — first, own PR, deploy to gmk before Sep 9 |
| P0-2 | `nfl_props` package: `parser.py` (grammar → `ContractMetadata(domain="nfl_props", contract_type="player_prop", extra={series, stat, player_key, team, jersey, surname, home_team, away_team, game_date, season, rung, floor_strike, strike_type, game_key})`), `plugin.py`, registry entry, `series.toml` (season-scoped series allow-list — tickers churn: ANYTD→TD; a KXNFL* series with player-shaped tickers that is NOT configured raises an observer alarm), `NFL_PREFIXES` narrowing + regression test | `domains/nfl_props/` | 0 |
| P0-3 | **Ladder capture:** `scripts/capture_nfl_prop_ladders.py` + `sibyl-nfl-props-capture.{service,timer}` (hourly; authenticated client, 20 r/s bucket) → PG hypertable `nfl_prop_ladder_snapshots(captured_at, ticker, event_ticker, series, player_key, gsis_id, rung, floor_strike, yes_bid, yes_ask, bid_size, ask_size, last, volume, oi, status, source)` (migration 064) | `scripts/`, `deploy/systemd-user/`, `migrations/` | 0 |
| P0-4 | **Window backfill + results sweep** (was "2025 backfill" — Kalshi rotates settled markets out after ~2-3 months, see A.1): `scripts/backfill_nfl_prop_history.py` pulls every settled market still inside the window (the Aug-2026 preseason) with hourly candlesticks (`source="candlestick"`) + `nfl_prop_market_results(ticker, result, expiration_value, settlement_value, settled_at)`; the hourly capture also runs a **results sweep** — any ticker seen in snapshots whose `close_time` has passed and has no result row is fetched by direct `/markets/{ticker}` until `result` is non-empty, and an alarm fires at 45 days unresolved (before rotation). Resumable, rate-limit aware | `scripts/` | 0 |
| P0-5 | **Player resolver:** `(team, jersey, surname)` → `gsis_id` via `rosters_weekly` (latest snapshot ≤ game_date); team map reused from `factory._NFL_KALSHI_TO_DB`; collisions and misses **fail closed** into `nfl_props_unresolved_players` (alert), never fuzzy-matched at decision time; a hand-maintained override file for exceptions | `domains/nfl_props/players.py` | 0 |
| P0-6 | **`player_game_stats`:** a SQL VIEW over `plays ⋈ games` (per `gsis_id × game_id`: passing/rushing/receiving yards, attempts, completions, targets, receptions, pass/rush/rec TDs; return/fumble TDs flagged unattributable) + a materialized copy refreshed by `sibyl ingest nfl all` **after** `ingest_pbp.R` — no new R ingest, no new FK-cascade table (the 2026-08-01 postmortem). `nflreadr::load_player_stats` is deferred to Phase 1 as a *reconciliation* source only | `migrations/`, `cli/ingest_cli.py` | 0 |
| P0-7 | **Baselines** (no learned parameters): `market_ladder` (PAVA of Kalshi mids at the anchor), `empirical_player` (trailing 8/17-game same-stat distribution, position-prior shrunk, zero-snap games excluded), `sportsbook_anchor` (line → location; scale from `player_game_stats` residuals) | `domains/nfl_props/baselines.py` | 0 |
| P0-7b | **Sportsbook lines (backfill + live):** The Odds API `player_pass_yds` (+ `_alternate`) — (i) historical: the 2025 PASSYDS events, ONE region, ONE snapshot at the T-2h anchor, read `x-requests-remaining` first, hard cap 3,000 credits; (ii) live: the per-event props endpoint at the T-24h and T-2h anchors for the week's slate, capped at 500 credits/week — new table `nfl_prop_odds_lines(captured_at, event_id, game_key, gsis_id, stat, bookmaker, line, over_price, under_price, source)` (the `odds_history` shape does not fit props). Stores every book's line so **best-line vs consensus** is measured from week 1 (the line-shopping edge of §7.1) | `domains/nfl/ingestion/odds_props.py` | 0 (historical leg skipped if credits unavailable — not a blocker) |
| P0-8 | **Paired read (window-limited):** the same scorer runs on whatever settled ladders exist — the Aug-2026 preseason now (a pipeline proof, low information: backups play), then every week's regular-season ladders as they settle. Per ladder, at anchors T-2h (primary) and T-24h (secondary): mean-threshold Brier and CRPS of each baseline vs `market_ladder`, realized value from `player_game_stats`; game-cluster bootstrap CI; executable taker-EV in the 20-80¢/≤5¢ band net of fees; **plus** the scalar-void investigation on every `result="scalar"` market seen. **The 2025 prior, if wanted, can only come from the sportsbook side** (P0-7b historical alternate lines, paid credits) — an operator decision, see §8 | `scripts/score_nfl_prop_history.py` | 0 |
| P0-9 | **Pre-registration** `docs/preregistration/2026-09-nfl-props-observer.md` with the frozen 2025 numbers as §1 — merged before Sep 10 | docs | 0 |
| P1-1 | `PropDistributionModel` (§5) + trainer | `domains/nfl_props/model.py`, `trainer.py` | 1 |
| P1-2 | Ledger wiring: `nfl_props` in `_LEDGER_DOMAINS`; geometry branch in `_record_alpha_prediction` stamping `event_ticker = NFLPROP:{game_key}:{gsis_id}:{stat}`, `strike_type="greater"`, `floor_strike`, `horizon_bucket`; record-at-anchor policy (not record-once); quote stamping with no fallback; `meta["forecast_prob"]` = P(YES) before any side flip | `execution/live_trader.py`, `domains/shared/scalar_bracket.py` | 1 |
| P1-3 | Settler: Kalshi authoritative per-rung `result` via a generalised `settlement_reconciler.reconcile(domain="nfl_props")` (`scalar` → `settle_reason=kalshi_scalar_dnp`, settled at `expiration_value`/pre-game fair, excluded from skill scores) + `realized_value` from `player_game_stats` (Tuesday) for CRPS; `stale_open` window 96h for `nfl_props` | `learning/settlement_reconciler.py`, `monitoring/measurement_health.py` | 1 |
| P1-4 | Scoreboard: `nfl_props` series = mean-threshold Brier vs market (binary-compatible) + wire the CRPS prototype (`monitoring/weather_crps.py`) as `crps_domains=("weather","nfl_props")` — one shared measurement decision for both domains | `monitoring/scoreboard.py` | 1 |
| P2-1 | Paper book `configs/paper_nfl_props.toml` + `sibyl-paper-nfl-props.service`; game-keyed exposure unit (§7) via `_build_group_resolver` + `scalar_bracket_event_id` (`NFLPROP:{game_key}`) so Layer 3 and 4c bind; dollar caps plumbed from TOML; dedup key `(player_prop, event_ticker, gsis_id, stat)` → one rung per ladder | `cli/factory.py`, `risk/position_limits.py`, `domains/shared/binary_event_dedup.py` | 2 |
| P2-2 | Paper fill honesty: fills at ask (YES) / 100−bid (NO) capped at displayed size; reject if spread >8¢; venue-precision fee (`$0.000001` rounding, provenance-tagged) for `nfl_props` net-PnL; second fee on exits; maker orders credited **zero** fills until a trade-through queue proxy exists | `markets/paper_client.py`, `execution/trade_executor.py` | 2 |
| P2-3 | ADR-025 driver: NFL kickoff resolver from `games.kickoff` for `--domain nfl_props`; per-game averaging before the evaluators; anchor pre-declared | `autopilot/live_secondary.py`, `scripts/check_mlb_live_secondary.py` | 2 |

**Explicitly NOT built this season:** same-game parlays / `KXNFLPREPACK`; `KXNFLFIRSTTD`; H2H series; season-long props; `LONGREC/LONGRSH/SACK/TKL/INT`; `PASSCOMP/ATT/INT/PASSTDS` trading (score-only); TD/ANYTD trading (score-only — Poisson noise exactly where D5 says prices are worst, and `plays` lacks `td_player_id`); play-level simulators; a paid prop-odds *live* feed beyond the budgeted 2025 backfill; a production maker strategy without a queue model; an injury scraper (snap-count disappearance is the only proxy until `injuries` gets a writer); in-game trading.

## 4. Where the edge would come from — ranked (panel-consolidated), with kill tests

| Rank | Hypothesis | Prior | Kill test (from the observer + 2025 backfill) |
|---|---|---|---|
| 1 | **(c) Kalshi rungs vs de-vigged sportsbook consensus** — the sharper reference; Kalshi may lag it at traded rungs | medium as executable alpha, high as a benchmark | Count 2025 PASSYDS rungs at T-2h where \|Kalshi mid − book-implied P\| > half-spread + fee. If that set is ~empty net of costs, taker edge is dead. Also tells us which reference is sharper per series |
| 2 | **(e) Making, not taking** — resting bids at model-fair on 15-50¢-wide rungs; the only dollar path ADR-027 endorses for Kalshi convexity | structurally supported; adverse selection unknown | Not representable in paper (no queue). Only via P2-2's trade-through proxy, later via 1-contract live resting orders as *measurement*. Kill: fills arrive only when the price then moves further against us |
| 3 | **(b) Stale pre-kickoff prices vs late role/inactive information** | real in principle; **no sensor** (`injuries` empty, `depth_charts` ends 2024) | 2025: final-3h drift on players later ruled out / limited; if Kalshi tracks the book within the hour, dead. Untradeable until a player-injury feed exists — abstain, do not claim |
| 4 | **(a) Ladder / cross-series incoherence** (non-monotone rungs; Σ receiving ladders vs passing; REC vs RECYDS) | medium for detection, low for capture | Count violations of the *executable* ladder (higher-rung YES **bid** > lower-rung YES **ask** after both fees), not of mids; if arbitrage-after-costs is ≤0 in >95% of cases, drop |
| 5 | **(d) Distributional skill beyond the market** | lowest — nothing in Sibyl has demonstrated market edge (NFL 0 rows, crypto loses, MLB revoked) | Offline: mean-threshold Brier / CRPS of the anchored model vs `market_ladder` on ≥40 game clusters; decompose location vs shape |

The paper fill model represents (a),(c),(d) and the taker version of (b) once quotes are stamped; it cannot represent (e), partial fills, or atomic multi-leg fills. Maker EV is never booked in paper.

## 5. Model and data

**Order:** PASSYDS (unanimous: 2 QBs/game whose identity is in `games`, deepest history 229 events, best per-market liquidity 2,746/35) → RECYDS + RSHYDS scored from week 2 → REC record-only (24 contracts of volume across 80 week-1 markets) → TD score-only, never traded.

**Training target:** `player_game_stats` (P0-6, SQL over `plays`), 2010-2025; zero-snap games excluded from the distribution; `scalar`-settled markets never trained as zero-stat losses.

**12-day horizon: no trained model.** Baselines only (§3.1 P0-7). The panel was 6/7 on this and the reason is D3: a model built against missing tables in 12 days is unfalsifiable.

**Season model (Phase 1, gated on the n=19 paired read — or an early STOP from a funded sportsbook 2025 read): market-anchored distributional model.**
- Location/scale prior from the T-2h market ladder (PAVA → μ, σ of a lognormal/gamma for yards; NB for counts); a low-capacity regularised residual on structural features; survival at every rung → PAVA. The un-anchored variant (trained on all 2010-2025 player-games) is the diagnostic; the anchored variant (trainable only where ladders exist, i.e. 2025 → ~450 QB-ladders, hence low capacity) is what gets pre-registered. Per-rung classifiers are rejected (they fragment observations and manufacture incoherence).
- **DNP:** explicit inactive filter at decision time (resolver + `rosters_weekly.status` + snap-count disappearance); a zero-inflation head only after the P0-8 scalar-void investigation says what "inactive" actually settles to.
- **Features (all populated today):** trailing 4/8/17-game mean/median/SD of the stat; dropback/target/carry share; snap share (`snap_counts`); team pace and neutral-script pass rate (`plays.qb_dropback`, `pass_attempt`); implied team total + spread (`odds_history`); opponent trailing yards-allowed and EPA-allowed by stat (`plays`); scheduled QB identity/continuity (`games.*_qb_id`); air yards / ADOT / YAC (`plays`); home/away, rest; weather via the existing situational features; market-implied μ/σ (anchor); sportsbook line where backfilled.
- **Resolver:** `SFBPURDY13` → (`SF`, `B`, `PURDY`, `13`) → `rosters_weekly` → `gsis_id`; verified live: SF|13|Purdy→00-0037834, SF|23|McCaffrey→00-0033280, SF|5|Evans→00-0031408. Fail closed on collision/miss.

## 6. Measurement and gate (pre-registered before Sep 10)

- **Anchor:** the last completed hourly snapshot before **T-2h** (primary; books are thick enough, the candle is complete, and it precedes the T-90min inactives the model cannot see). **T-24h** secondary/diagnostic and cannot replace the primary after results appear.
- **Ladder construction:** market = PAVA over Kalshi mids; model = PAVA over survival probabilities; both converted to bin masses `1−S₁, S₁−S₂, …, S_M`.
- **Gate metric (primary):** **mean-threshold Brier excess** = mean over rungs of `(market_Brier − model_Brier)` per ladder (≡ normalised RPS on the bin partition), averaged per ladder, then **averaged per game so each game contributes one observation** — Brier units, so `evaluate_market_baseline` / `evaluate_forward_gate` are reusable unchanged. Bar: excess ≥ **+0.01** and model mean-threshold Brier ≤ **0.25** at checkpoints **n = 19 / 50 / 100 game clusters**, plus at n=100 a positive game-block-bootstrap lower bound and no degradation vs the sportsbook benchmark where available. FAIL → the model family stays record-only for the season. Expected: n=19 ≈ Sep 22, n=50 ≈ Oct 6, n=100 ≈ late Oct (settled-game count controls, not the calendar).
- **Diagnostic (reported, not gated):** ladder CRPS (energy form, width-correct) once the prototype is wired; per-rung Brier/log-loss/ECE by price band; executable taker-EV after fees in the 20-80¢/≤5¢ band vs **ask** (YES) or **bid** (NO), never mid.
- **Eligibility:** resolved identity; normal binary settlement (scalar excluded, rate reported); ≥4 rungs with a two-sided quote ≤20¢ wide at the anchor; else `n_no_market`.
- **Prereg contents:** family PASSYDS; anchor T-2h; eligibility rules; metric/bar/checkpoints as above; the frozen 2025 offline numbers for every baseline as §1; model/version or anchor change resets prospective n; look dates as above; amendments forward-only.
- **Prior (corrected 2026-08-29; operator chose option (ii) at 13:55 EDT — the sportsbook 2025 pull is FUNDED, hard cap 3,000 credits):** Kalshi's 2025 prop markets are rotated out of the API, so there is **no Kalshi offline prior**. Two honest options: (i) **forward-only** — the first Kalshi paired read is the n=19 game-cluster look (≈Sep 22), and Phase 1 waits for it; (ii) **sportsbook prior** — The Odds API historical `player_pass_yds_alternate` lines at T-2h for the 2025 season give a sportsbook-implied ladder per QB-game (~285 games × 10 credits ≈ 2,850 credits, PASSYDS only), scored the same way against `player_game_stats` — a prior about the *books*, not about Kalshi, useful for model selection and for the §7.1 lane. Either way: never `last_price` or a post-anchor candle, predictions frozen before joining outcomes, identical eligibility/scalar/missing-quote rules, no look-ahead. Neither satisfies the prospective soak.

## 7. Sizing and execution

- **Phase 0:** no orders — orders are the bug.
- **Caps (ceilings, plumbed from TOML; size = min(quarter-Kelly, displayed size, every cap)):**

| Limit | $1,000 paper | $100 live |
|---|---|---|
| Per rung | $10 (≤ displayed size) | $2 (≤5 contracts) |
| Per player-stat ladder | one rung only (best net-EV rung) until joint sizing exists | one rung |
| Per game (all ladders + that game's ML/spread/total) | $40 | $6 |
| Per week | $120 | $25 |
| Total open prop risk | $200 | $30 |

- **Price band:** 20-80¢ with a two-sided spread ≤5¢; net edge after entry fee + half-spread + 1¢ slippage ≥ **5¢**. Sub-20¢ and >80¢ are observation-only. The bucket multipliers and Baker-McHale shrinkage stay **on** — they encode D5 and there is zero prospective evidence; revisit `n_eff` only after a passed checkpoint, per domain.
- **Take vs make:** taker for the evidence path (observable); maker credited zero fills in paper until P2-2's trade-through proxy; live resting orders only as a deliberate 1-contract measurement after the gate. NFL maker-fee status must be read from Kalshi's live fee page first; **if the fee tier or maker fee cannot be verified, live routing is prohibited.**
- **When:** decide at T-2h; cancel anything resting at T-90min unless the player is confirmed active; prefer hold-to-settlement (an exit pays the opposite spread and a second fee).
- **Exposure unit:** rung → ladder (one exposure, max loss = Σ premiums) → player-game → **game** (`NFLPROP:{game_key}`, upper-cased) including the game's own moneyline/spread/total. Group = game, not team. Unparsed → unroutable.

### 7.1 Manual sportsbook execution lane (approved 2026-08-29)

Sportsbooks have no retail placement API and prohibit automation, so this lane is **model-recommends, operator-places**. It is a Phase-2 *execution* choice, not a design change: the observer, baselines, ledger and gate are venue-agnostic.

- **Trigger:** Phase-2 outcome (c) in §8 — the pre-registered model beats the **sportsbook consensus** (not only the Kalshi ladder) at the prospective checkpoints (and on the sportsbook 2025 read, if that pull was funded).
- **Signal:** at the T-2h anchor, for each eligible ladder, the model's P(over) at the main line and each alt line vs the **best available book price** across `nfl_prop_odds_lines` (line shopping is measured as `best_line_edge − consensus_edge` and reported separately from model edge).
- **Recording:** the recommendation is written to the ledger like any other prediction (`venue="sportsbook"`, `market_price_cents` = the best-book de-vigged P(over), `quote_bid/ask` = the over/under prices at the book, `bookmaker` in `metadata`); the operator records the actual placed price and stake by hand (`sibyl nfl-props record-bet <prediction_id> --book --price --stake`) or marks it unplaced. Unplaced recommendations still settle and score as SIGNAL; placed ones also score as EXECUTED — the ADR-021 SIGNAL/EXECUTED split, unchanged.
- **Caps:** the §7 live table applies per bet (rung ≡ line); promos/boosts are recorded as a separate `promo` flag so promo EV is never mistaken for model edge.
- **What it does not do:** no scraping, no automated placement, no parlays/SGPs (15-30% hold), no alt-line ladders beyond the model's eligibility band. State availability of props is the operator's to confirm.
- **Honesty note:** the sportsbook is the sharper side of the trade; this lane is where the *line-shopping* and *promo* edges live, and the gate must show the model beats consensus before any of it is attributed to the model.

## 8. Phasing

| When | Ship | Gate to next |
|---|---|---|
| **Aug 30-31** | PR-1 scanner `KXNFLGAME` fix (P0-1) → gmk before kickoff; freeze the PASSYDS protocol shape (anchor/metric/eligibility) in a DRAFT prereg | in-season game events discovered (`sibyl markets`) |
| **Aug 31-Sep 2** | PR-2 `nfl_props` parser + series allow-list + resolver + `NFL_PREFIXES` narrowing (P0-2, P0-5) | regression test: no prop series claimed by `nfl` |
| **Sep 1-3** | PR-3 capture timer + results sweep + migration 064 + window backfill running on gmk (P0-3, P0-4) — observer LIVE on the two kickoff games | hourly snapshots landing; preseason backfill complete |
| **Sep 3-6** | PR-4 `player_game_stats` view + baselines + paired-read scorer + scalar-void investigation on the preseason (P0-6, P0-7, P0-8); sportsbook historical pull (P0-7b) **only if the operator funds it** | pipeline proven end-to-end on preseason ladders; sportsbook prior exists iff funded |
| **Sep 7-8** | PR-5 pre-registration locked (P0-9) with the preseason numbers (and the sportsbook 2025 read if funded) as §1 | merged before the first Sep 10 settlement |
| **Sep 9-10** | observe + record baselines for both kickoff games. **Zero orders.** | — |
| **Weeks 1-3** (only on GO) | Phase 1: anchored model, ledger/settler/scoreboard wiring (P1-*); record-only forecasts at T-2h | rows settle and score; `measurement_health` clean |
| **Weeks 3-5** | Phase 2 — venue decided by the n=19/50 looks (plus the sportsbook 2025 read if funded): **(a)** Kalshi lags the books → Kalshi paper book, game-keyed exposure, fill honesty, ADR-025 driver (P2-*); **(b)** neither venue beatable → observer only (STOP); **(c)** model beats consensus → the manual sportsbook lane (§7.1) with the same ledger/gate | checkpoints pass |
| **Week 7+** | n=100 look; ADR-004 §7 clock starts only on PASS → earliest live ≈ November, 1-5 contracts/rung | — |

**Earliest STOP (corrected — there is no Kalshi 2025 read):** the GO/STOP for Phase 1 moves to the **first Kalshi paired read at n = 19 game clusters (≈Sep 22)**: if the strongest cheap baseline (sportsbook-anchored where available, else `empirical_player`) fails to beat the T-2h `market_ladder` by +0.01 mean-threshold Brier **and** executable taker-EV in the 20-80¢ band is ≤0 net of fees, keep the observer running as pure measurement (it remains the D0 instrument) and do not build Phases 1-2 this season. If the operator funds the sportsbook 2025 pull (P0-7b), the same rule applied to the sportsbook read on ≈Sep 7 can STOP early — it cannot GO early, because it says nothing about Kalshi. Do not spend the season searching other stats, anchors, or families for a passing backtest. **Second STOP:** if the scalar-void investigation shows settlement behaviour that cannot be reconstructed from data, nothing trades. **Third:** if <50% of week-1/2 ladders are market-eligible at T-2h, props are unmeasurable at this liquidity.

## 9. Risks and open verification items
1. **NFL maker fee / account fee tier** — unverified (fee page 429 twice). Read before P2-2; unresolved ⇒ no live routing.
2. **Inactive-player settlement rule** — not in `rules_secondary`; the P0-8 scalar-void investigation is the empirical answer.
3. **Series-ticker churn** (ANYTD→TD) — allow-list is config; unconfigured player-shaped KXNFL* series alarm.
4. **Rate limits** — authenticated client (20 r/s bucket) for capture; backfill resumable.
5. **`rosters_weekly` is not weekly** — resolver uses the latest snapshot; switch `ingest_bulk.R:127` to `load_rosters_weekly` as a small follow-up.
6. **Tuesday ingest cadence + timer state** — `sibyl-ingest-nfl.timer` is `active` on gmk (verified 2026-08-29) but `plays` lags Sunday by ~2 days; Kalshi's per-rung `result` is the settlement authority, the box score only feeds CRPS.
7. **Game-book quote poisoning** — the same `model_seed` defect makes the NFL moneyline paper book's `edge_vs_market` vacuous; fixing the `"crypto" in domain_names` gate for `nfl` is a follow-up the operator should schedule.
8. **Weather CRPS prototype** — wiring is a shared measurement decision.
9. **Operator capacity** — v1.1 (M2/M4) and the RSI lane compete; Phase 0 is ~5 small PRs + two timers; Phases 1-2 are gated on the n=19 look (≈Sep 22).
10. **Sportsbook lane (§7.1)** — availability and prop rules vary by state; books limit winning accounts (deferred at $-size, not absent); The Odds API credit budget for live props (500/week cap) must be checked against the plan's monthly allowance before P0-7b(ii) is enabled.
11. **Kalshi rotates settled markets out of the public API ~2-3 months after settlement** (verified 2026-08-29: May-24 ticker 404, Jun-28 OK; Dec-2025 prop events list with zero markets). Consequences: no 2025 Kalshi prior exists; the observer is the only archive; `result` must be harvested within the window (results sweep in P0-4, alarm at 45 days); and any measurement that needs a settled market's fields after ~60 days must read Sibyl's tables, never the venue.

## 10. Test plan
- Parser: golden tickers for every configured series incl. a `scalar` result; property test that `nfl` never claims a configured prop series; malformed player token → fail closed.
- Capture: fake Kalshi server emitting `*_dollars/*_fp` fields; one test with **no injected client** that resolves `from_env` (the "consumer whose producer was never wired" lesson).
- Resolver: the three live-verified triples as fixtures; collision → fail closed; team-code map round-trips.
- `player_game_stats`: aggregation equality vs a hand-computed 2024 week fixture; zero-snap exclusion.
- Scoring: PAVA + bin-mass conversion invariants (masses sum to 1, monotone); mean-threshold Brier ≡ normalised RPS on a fixture; game-cluster bootstrap reproducible with seed.
- Exposure (Phase 2): two rungs + a WR ladder + the game total in one game share one Layer-3 group and one Layer-4c event; unparsed ticker is unroutable.
- Mutation tests: break the T-2h anchor (use `last_price`) and confirm the anchor test reddens; break the scalar exclusion and confirm the eligibility test reddens.

## 11. Panel adjudication (7 legs, `reasoning_effort=high`)

| Topic | Legs | Verdict vs source |
|---|---|---|
| Premise false in dollars; value = throughput | 7/7 | **Confirmed** by `directional.py:2491-2496` count cap, `:180-197` bucket multipliers, fee curve, week-1 book depth |
| Independence unit = game cluster; ladders are the scoring unit; rungs never count | OpenAI, Grok, GLM, Kimi, DeepSeek explicit; Gemini/Mistral counted ladders as independent | **Adopted cluster = game.** My draft's "n=100 in one week" was wrong; corrected to game-cluster checkpoints |
| C → B, never A | 7/7 | **Confirmed** by migration 003:60-61 unique index + scoreboard prefix gate + silent-failure seams |
| Keep anti-longshot shrinkage/buckets | 6/7 (Mistral: bypass) | **Keep** — D5 + zero prospective evidence; Mistral refuted |
| Price band | 20-80¢ (OpenAI, Kimi, Grok 25-75, Gemini, GLM 15-85, DeepSeek 20-60); Mistral 5-95 | **20-80¢, ≤5¢ spread** |
| Anchor | T-1h (Gemini, OpenAI, GLM, DeepSeek), T-2h (Grok, Kimi), Mistral Tue-Thu | **T-2h primary** (complete hourly candle, pre-inactives), T-24h secondary. Mistral's Tue-Thu refuted by book depth (25/75 quotes mid-week) |
| Gate metric | CRPS (GLM, Mistral), RPS-on-partition (Gemini, Kimi, Grok), mean-threshold Brier per game (OpenAI), per-rung Brier (DeepSeek) | **Mean-threshold Brier per ladder → per game** as the gate (≡ normalised RPS; Brier units reuse ADR-025 evaluators); CRPS diagnostic. Per-rung Brier as *n* rejected (`weather_crps.py` false-precision argument; DeepSeek refuted) |
| Training target | `plays` SQL only (6/7); Grok also `load_player_stats` | **View over `plays`**; `load_player_stats` deferred to Phase 1 as reconciliation |
| Sportsbook lines in Phase 0 | Gemini, OpenAI, Grok, Kimi yes; GLM, DeepSeek defer | **Budgeted PASSYDS-only backfill, hard credit cap, non-blocking** |
| No trained model in 12 days | 6/7 (Mistral: ship model + B by day 8) | **Adopted**; Mistral refuted by D3 and the empty tables |
| Edge ranking | (c) first: Gemini, Grok, Kimi, OpenAI; (a) first: DeepSeek, Mistral; (e) first: GLM | **(c) > (e) > (b) > (a) > (d)**; (a) demoted because violations must be executable at bid/ask, not mids (OpenAI/Grok) |
| Gemini "(b) has zero confidence because scratches settle scalar" | Gemini | **Partially refuted**: scalar applies to active-no-snap only; (b) is real but Sibyl has no sensor — abstain |
| Fee precision fix for props net-PnL | GLM, Kimi, DeepSeek, Grok | **Adopted for `nfl_props` only** (no history to restate); tier caveat stays open |
| Fix game-book quote seeding in the same pass | Kimi, Grok | **Flagged as follow-up** (scope), not folded in |
| Dollar caps | wide range | **Consolidated table §7** (OpenAI/Grok blend) |
| STOP = 2025 offline read | 7/7 (Gemini adds "Kalshi ≈ sportsbook ⇒ stop") | **Adopted**, with the executable-EV leg (Grok) and scalar-void leg (Kimi) |
| P1 scanner defect (`KXNFL` → 0 events) | Grok: "operational STOP already true — fix the parser this weekend regardless" | **Confirmed live**; P0-1 ships first |

## Appendix A — Verified facts (2026-08-29)

### A.1 Venue (live Kalshi public API)
| Fact | Value | How verified |
|---|---|---|
| Prop shape | Ladders of independent binary `greater` contracts (cumulative exceedance), NOT a partition | `/markets?series_ticker=KXNFLPASSYDS&status=open` → `strike_type="greater"`, `floor_strike=349.5` |
| Ticker grammar | `KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350` = `{SERIES}-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}{INITIAL}{SURNAME}{JERSEY}-{RUNG}`; event_ticker `{SERIES}-{YY}{MON}{DD}{AWAY}{HOME}` groups all players of one game for one stat | same |
| Rungs per event (wk 1) | PASSYDS 17-18, RECYDS 44-51, RSHYDS 32, REC 37-43, TD 16-18, PASSTDS 8-9 | same |
| Game-level prop series | PASSYDS, RECYDS, RSHYDS, REC, TD (2026; 2025 = ANYTD), PASSTDS, FIRSTTD, RRYDS, PASSCOMP/ATT/INT, RSHATT, SACK/TKL/INT, LONGREC/LONGRSH, *H2H | `/series` (13,627 series; 425 NFL-titled) |
| Team structure series | KXNFLGAME (2/game), KXNFLSPREAD (~25 rungs), KXNFLTOTAL (~19), KXNFLTEAMTOTAL, 1H/1Q variants | same |
| DNP rule | "active but never takes a snap → settles to the fair market price before game start", `result="scalar"`; inactive rule NOT in rules text | rules_secondary of a settled preseason market |
| Open/close | opens ~13 d pre-kickoff for the next slate; closes ~2 d post-game; expiration ~3 h post-game | open_time/close_time |
| Liquidity (12 d out) | PASSYDS 35 mkts / 2,746 contracts; TD 34 / 2,611; RECYDS 95 / 1,374; REC 80 / 24. Asks 500-3,000 vs bids 19-40; spreads 3-5¢ traded rungs, 15-50¢ untraded | `*_dollars`/`*_fp` fields |
| Relative depth | preseason settled median ~10k contracts/market (PASSYDS) vs KXNFLGAME 2.66M → 100-300× thinner | settled listing |
| History — **CORRECTED 2026-08-29 (review)** | Settled EVENTS Oct-2025→Jan-2026 are still listed (PASSYDS 229, RECYDS 210, …) but their **markets are rotated out of the public API ~2-3 months after settlement**: `/events/{t}` (nested), `/markets?event_ticker=`, and direct `/markets/{ticker}` all return nothing for a Dec-2025 event; a May-24-2026 crypto ticker → 404 while Jun-28 → OK. The repo's reconciler already treats 404 as "authoritative rotated-out". **There is no Kalshi 2025 prop price history; only the Aug-2026 preseason (26 PASSYDS events) is retrievable.** The observer IS the archive, and `result` must be harvested within the window | direct probes; `data/settled_crypto_results.jsonl` (`__notfound__` for May tickers) |
| Price history (within window) | hourly candlesticks per market: price OHLC + yes_bid/yes_ask OHLC + volume + OI; settled markets expose `settlement_ts`, `settlement_value_dollars`, `expiration_value`, `result` | `/series/{s}/markets/{t}/candlesticks?period_interval=60`; `/markets/{t}` |
| Scanner defect — **already fixed upstream** | `get_events(series_ticker="KXNFL")` → 0 open events; `KXNFLGAME` → 34. True at this spec's base (`51aa49c6`), but **#2000 (`511139f5`, merged 2026-08-29 06:42 by another session) added `KXNFLGAME` to `NFL_SERIES_TICKERS` with the same measurement** before this spec was written. Not a P1 for this arc; the plan's Task 1 is reduced to test hygiene (8 stale positional mocks + a scan-level discovery test). gmk still needs the post-#2000 `sudo cp` + `systemctl --user restart sibyl-paper-nfl` noted in that PR | live probe; `git show 511139f5`; gmk `/etc/sibyl/paper_nfl.toml` has `contract_ids = []` |
| Fees | taker `ceil(0.07·C·P(1−P))`, cap $0.035/contract; maker `0.0175·…` on some series; NFL maker-fee status UNVERIFIED (fee page 429) | secondary summaries; Kalshi PDF unreachable |
| Rate limit | ~30 unauthenticated reads/min before 429 | observed |

### A.2 Data (gmk `sibyl-db-1`)
| Table | Coverage | Note |
|---|---|---|
| `plays` | 2010-2025, ~48k/season | passer/rusher/receiver_player_id, passing/rushing/receiving_yards, pass/rush_touchdown, complete_pass, air_yards, YAC, attempts, sack, qb_dropback, qb_epa; NO season/week (join `games`); NO td_player_id |
| `snap_counts` | 2016-2025 (wk 22) | keyed pfr_player_id + game_id |
| `rosters_weekly` | 2016-2026 | season snapshots (~4-6/season), NOT weekly; has `jersey_number`, `last_name`, `status`; only gsis↔pfr crosswalk |
| `games` | 2010-2026 (272 2026 games loaded) | has home/away_qb_id + names, kickoff |
| `ftn_charting` 2022-25, `pfr_passing` 2018-25, `participation` | populated | |
| `odds_history` | 2020-2026, 149k rows 2025 | spread/total/moneyline only (The Odds API) |
| `nextgen_passing/rushing/receiving` | **0 rows** | schema only; `ingest_tracking.R` exists but never ran |
| `injuries` (player) | **0 rows** | `ingest_injuries.R` writes only `team_injury_load`, which nothing reads |
| `depth_charts` | 2018-2024 | no 2025/2026 |
| per-player per-game box score | **absent** | `nflreadr::load_player_stats` never called |
| player-prop odds | **absent** | The Odds API `player_pass_yds` etc. per-event, historical since 2023-05, 10 credits × markets × regions |

### A.3 Code seams (file:line verified by readers + critic)
- Parser `domains/nfl/parser.py:42` `NFL_PREFIXES` / `:162-165` `can_handle` = `startswith("KXNFL")` → any KXNFL* prop ticker is CLAIMED then `parse()` → None → unscored and unroutable.
- Scanner `domains/nfl/market_scanner.py:32-40` series list (no KXNFLGAME, no prop series); `:191-221` `_build_result` discards `strike_type/floor_strike/cap_strike` that `exchanges/kalshi/schemas.py:481-500` supplies.
- Generator `domains/nfl/contract_generator.py:78-99` `_GAME_TYPES=("moneyline",)`; unknown types silently dropped.
- Dedup `domains/shared/binary_event_dedup.py:36-68` key None (pass-through) for unknown contract_type; `exchanges/kalshi/dedup.py:119-124` string-level pass covers NHL/NBA/NCAA only; `BinaryPortfolio`/`BracketExposure` have no production callers.
- Model `domains/nfl/model.py:470-523` win/moneyline/spread/total; terminal `return 0.5` at :523; refuses without `away_team`/`is_home` (:313-320); static confidence (:432).
- Ledger guard `execution/live_trader.py:5653-5687` requires `extra[game_date/home_team/away_team]` else TERMINAL drop; `_LEDGER_DOMAINS` :188; record-ONCE for nfl :250; geometry branches crypto/weather only :5962-5985; `_default_event_ticker` rsplit would mis-key a prop.
- Scoreboard `monitoring/scoreboard.py:1166` `_BINARY_GAME_TICKER_PREFIXES["nfl"]=("KXNFLGAME-",)`; config tuples :134/:138/:148 pinned to `_LEDGER_DOMAINS` by `tests/unit/monitoring/test_scoreboard_gate_consistency.py`; `monitoring/weather_crps.py` = cumulative-ladder scorer, **prototype not wired**; RPS requires exactly-one-YES.
- Registry `migrations/versions/003_registries_and_state.py:60-61` partial UNIQUE (domain) WHERE status='production'; ledger `model_id` FK → registry (039:63).
- Quotes `cli/factory.py:1946-1969` sports registration → `quote_source="model_seed"`; `:3525` real bid/ask sweep gated `if "crypto" in domain_names`; `execution/price_feed.py:517-532` KalshiPriceFeed last-trade only, 3-failure blacklist.
- Settler `cli/factory.py:5008-5262` moneyline-only vs `games`; `learning/settlement_reconciler.py:393` Kalshi bulk-result reconciler defaults `domain="crypto"`, settlement-time parser crypto-only (:206).
- Risk `cli/factory.py:1414-1430` group = extra[asset|team|domain]; `risk/position_limits.py:481-510` bracket event id None for sports (Layer 4c no-op); `LimitConfig` knobs `max_same_expiry_contracts`/`max_bracket_event_pct` not TOML-plumbed (:60-89).
- Sizing `trading/directional.py:2165-2202` KL-Kelly + Baker-McHale (n_eff=500); `:180-197` price-bucket multipliers (0-5¢ ×4.0, 5-15¢ ×2.2); `:2491-2496` quantity = int($/price) capped by `max_contracts_per_signal`; `:2121-2141` correlation group = extra['team'].
- ADR-025 driver `scripts/check_mlb_live_secondary.py:137-146` MLB/NHL kickoff resolvers only; `autopilot/live_secondary.py:230` `reduce_pregame_events(game_start_resolver=…)` seam.
- Reuse: `domains/weather/ladder_cache.py` + `weather/model.py:1166 enforce_monotonicity` (PAVA); `domains/crypto/bracket_scan.py:212 register_scanned_markets` / `:245 get_scanned_market`; `crypto/event_ladder.py:44 pav_non_increasing`; `execution/crypto_bracket_fields.py:40`; `markets/base.py:83 ContractType.PLAYER_PROP` (zero consumers); `monitoring/calibration_tracker.py` (inherited props code against a non-existent `mart.*` schema — delete or retarget).
