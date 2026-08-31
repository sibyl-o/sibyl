# Session handoff — 2026-08-29→31 (NFL player-props Phase 0: design → build → ship → deploy → first reading)

## Arc summary (three days, one program)

**A panel-planned design became a LIVE, pre-registered observer taking real readings.** PRs: #2013 (`abd424d5`, the observer: spec + plan + 12 SDD tasks + 3 fix waves), #2019 (`95c01682`, scanner test hygiene), #2028 (`0e0faf67`, **prereg §1 fill + LOCK**), #2036 (`8991efa7`, SESSION_LOG/WORKLOG/stats sync). Rulings 1-40 + 4 panel raw-leg files + both paired-read JSONs + task reports: `/Users/dro/rice/sibyl/.claude/handoff/2026-08-30/` (untracked cold store; ledger = `props_phase0_sdd_ledger.md`). Full detail: `mem:systems/nfl_props_observer_2026-08-30`.

1. **Design** (08-29): premise "props increase returns on small wagers" ruled FALSE in dollars (7/7 panel); value = information per game; observer-first C→B under ADR-027. Kalshi rotates settled markets out at ~2-3 months ⇒ no 2025 history exists; the observer IS the archive; GO/STOP at the n=19 game-cluster look ≈ **Sep 22**.
2. **Build + review gauntlet** (08-29/30): per-task SDD reviews → fable whole-branch review (2 Criticals every scoped review MISSED: the sweep×`--resume`×candlestick-scorer interlock scoring the in-season read as zero ladders silently; the missing `_alternate` market key) → CI fresh-DB catch (migration 065 vs the R-owned `plays`) → panel pass 1 (the exec-EV `max(best,0)` floor made the pre-registered STOP unsatisfiable — null model +0.63¢; per-ticker anchor; `observed_at` schema fix) → panel pass 2 ON THE FIX DIFF (belt backfill `observed_at=captured_at`, per-response stamps, empty-schedule = can't-answer).
3. **Deploy + readings** (08-30 evening, operator "1 then 2 then 3 then 4 then 5"): gmk deployed (alembic 065 → `player_game_stats` 86,301 rows; both timers live; acceptance capture 325/325 exit 0). Preseason read STRUCTURALLY unmeasurable (nflverse has no preseason schedule/pbp) — recorded as §1's result. Funded Odds-API pull: `player_pass_yds_alternate` is **Over-only at every book** ⇒ Ruling-38 anchored devig (main-pair devig × multiplicative anchor, median 0.939), stride-2 143/285 games, spend 2,943/3,000. **First measurable read: sportsbook-2025 T-2h, n=275 ladders / 142 clusters, `empirical_player` excess −0.01471, 95% CI [−0.02088, −0.00857]** — books beat the cheap baseline decisively; STOP-direction prior. §1 LOCKED eleven days before the first settlement it governs.

## NEXT — one calendar-gated event

**≈ Sep 22: the Kalshi n=19 GO/STOP look** — on gmk: `set -a; . /etc/sibyl/env; set +a; .venv/bin/python scripts/score_nfl_prop_history.py --season 2026 --label week3-look` (settlements accrue from Sep 10; the hourly sweep archives them; 45-day rotation alarm armed). Read against §4's bar (+0.01 / ≤0.25) AND the sportsbook prior's difficulty signal. **Sign convention: excess = market − model; NEGATIVE ⇒ market better** (a panel leg inverted this — don't repeat).

## Standing cautions

- The 3,000-credit Odds-API campaign is SPENT (2,943). Any re-run of `scripts/oneoff/pull_2025_passyds_anchored.py`: read its RE-RUN CAVEATS (coarse resume key; per-process cap) + TODOS NFLP-12 first.
- TODOS NFLP-5..12 = deferred hardening (backfill exit-code split, credit self-seed, zero-price guard, preseason game_id token, backfill-only-ticker hole, anchored-parse productization).
- Watch: SF DSAMUEL19 unresolved until 2026 `rosters_weekly` ingests; `sibyl-alert@` pages on capture/backfill exit 1-2.
- Host gotcha: the Mac on battery (pmset sleep=1) killed 5 agent turns mid-review; `caffeinate -i` blocks only idle sleep — keep it plugged in for long agent sessions.
- New durable lesson: a FLOORED statistic can never satisfy a "≤ 0" gate — simulate every gate's null once (auto-memory `feedback_floored_statistic_disarms_a_gate`).
- Parallel session note (08-31): an A8 session is active on this repo (#2024/#2029/#2030-31, `.remember/now.md`) — its worktrees/state were not touched by this arc.
