# NFL player-prop observer (nfl_props) — shipped, deployed, §1 LOCKED (2026-08-30)

**What it is:** Phase-0 RECORD-ONLY observer for Kalshi NFL player-prop ladders (PASSYDS/RECYDS/RSHYDS/REC/TD/PASSTDS — ladders of independent binary `greater` rungs, the weather-exceedance shape). NOT a trading domain: no factory/LiveTrader/risk wiring, grep-verified. Kalshi rotates settled markets out of its public API ~2-3 months after settlement, so the observer IS the archive.

**Shipped:** PR #2013 → main `abd424d5` (package `src/sibyl/domains/nfl_props/`, migrations 064/065, `scripts/{capture,backfill,score}_nfl_prop_*.py`, Odds-API prop module, 2 systemd user units); #2019 `95c01682` (scanner test hygiene); #2028 `0e0faf67` (**prereg §1 fill + LOCK**, `docs/preregistration/2026-09-nfl-props-observer.md`). ~65 commits, Rulings 1-39 in `.claude/handoff/2026-08-30/props_phase0_sdd_ledger.md` (mac primary checkout, untracked) with 3 panel raw-leg files + both paired-read JSONs + the archived pull driver.

**Live on gmk:** alembic 065 (matview `player_game_stats`, 86,301 rows); `sibyl-nfl-props-capture.timer` hourly :07 (first run 325/325 markets, exit 0) + `sibyl-nfl-props-backfill.timer` Tue 10:00 UTC; both `OnFailure=sibyl-alert@%N`. Exit contract: 1 = breakage (incl. sweep errors), 2 = detection (empty in-season slate / wrote nothing / unmeasurable read), 0 = ok (incl. off-season empty slate — WARN only; empty `games` = can't-answer stays a detection).

**§1 LOCKED results:** (a) preseason Kalshi read STRUCTURALLY unmeasurable — nflverse has no preseason schedule/pbp (`games`/`plays` REG+POST only), 79 ladders all `no_kickoff`; (b) sportsbook-2025 prior (funded, 2,943/3,000 credits): **n=275 ladders / 142 game clusters, `empirical_player` excess −0.01471, 95% game-cluster CI [−0.02088, −0.00857]** — books beat the cheap baseline decisively; STOP-direction only.

**Non-obvious facts future sessions need:**
- Sign convention: scorer excess = market_mtB − model_mtB; **negative ⇒ market better**. §4 GO bar +0.01 at n=19/50/100 game clusters. A panel leg inverted this — check before "correcting".
- `player_pass_yds_alternate` is **Over-only at every book** — line-level devig impossible; the 2025 prior used main-pair anchored devig (Ruling 38), rows under `bookmaker='<book>:anchored'`. Driver: `scripts/oneoff/pull_2025_passyds_anchored.py` — READ ITS RE-RUN CAVEATS; the 3,000-credit campaign is SPENT.
- Two stamps on snapshots: `captured_at` = hour-truncated PK bucket, `observed_at` = real per-response instant; the anchor filters on `observed_at` (Ruling 31). The exec-EV statistic is UNFLOORED (`None` = nothing tradeable) — a floor had disarmed the pre-registered STOP (`mem:feedback` lesson: simulate every gate's null once).
- Migration 065 is a conditional no-op without the R-owned `plays`/`games`; `box_score_ddl.py` creates the matview on first `sibyl ingest nfl` (DDL pinned byte-equal by test).

**Next event:** the n=19 GO/STOP look ≈ **Sep 22** (`score_nfl_prop_history.py --season 2026` on gmk; settlements accrue from Sep 10). Deferred hardening: TODOS NFLP-5..12. Watch: SF DSAMUEL19 unresolved until 2026 rosters ingest.
