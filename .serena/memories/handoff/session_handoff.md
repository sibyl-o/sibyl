# Session handoff — 2026-09-30 → 10-03 (tau, PM)

(The prior 2026-09-23/25 handoff was archived to `_archive/handoff_2026-09-23-25.md`, not deleted.)

## Where things stand (2026-10-03 ~17:30Z)

- `main` = `c55021fbe` (#2472). gmk HEAD = `c55021fbe` (tau pulled manually and asserted it at 17:07Z). alembic 074.
- **gmk does NOT auto-pull.** Deploy is manual; the post-merge hook then runs sync_user_units and restart_stale_daemons (smoke first).
- **Release criteria (ADR-026 v1.1.1 = weather), measured read-only 10-03 ~02:25Z:**
  - R1, R2 and R4 PASS. R3 INSUFFICIENT (45 settles on 5 dates; ETA 10-04/05). ANCHOR waits on R3.
  - M8 and M9 PASS. M5 and M6 WARN (non-blocking). M1–M4 are pending the rounds.
- **The weather v3 loop:**
  - The first scored round is Mon 10-05 02:45 EDT; the first judging is 10-12.
  - The operator accepted the revised ETAs: **flip ~10-26, M4 ~11-08/09**.
  - The operator also accepted that an M4 PASS may come from a market-copy θ.
- **G2 "false-complete" defect:** a listed leg missing from baseline observations because it was one-sided (no bid; the NY upper tail on 8 of 14 days) leaves the event with no rest cell. The identity θ then renormalises and the max-stat crit is 1416, so every θ FAILs that round.
  - The operator chose a **REST CELL** fix. 0c owns it; only the design was due before the budget pause.
  - **The merge must land before Mon 10-12 06:45Z**, with an ADR-026 amendment the operator accepts.
- **#2472 (v4-next forward capture) is LIVE:** the daily user timer runs at 13:17 ET. The first run on 10-03 captured 10-02: CLI 20/20, METAR 20/20, venue OK for 5 series, venue = CLI, 22 IEM requests, the tripwire clean.
- **Kalshi:**
  - The full API docs re-read (10-02) showed the venue REMOVED the integer cent/count fields that sibyl's client still read (#2473).
  - PR-1 is parked locally at `41b0b6493` (26). A listing-price carve-out stays byte-identical through look-1 because the v3 challenger reads `mid_yes`. The WS recovery redesign moved to **#2476**.
  - Perps: the account IS enabled (27 markets). Funding carry is marginal (BTC ≈ +7.7%/yr, ETH negative). PARKED until after look-1.

## Parked (budget, 10-03)

- **26:** #2473 PR-1 round-3 fold (resume note `.claude/handoff/2026-10-02/kalshi_2473/r3_PARKED_resume.md`).
- **0c:** the G2 rest-cell design → `.claude/handoff/2026-10-03/g2_restcell_design.md`.
- **12:** PR-B (Kalshi WS order-book recorder, Ed25519 key on gmk). Deploying it waits for R3 and the operator's OK.
- **e2:** two items wait:
  - r2guard **#2474**: approved; merges after the 10-05 round and before 10-19. It is docs/ + tests only, so no daemon restart.
  - Release tooling, local at `7b98fdc3a`: a MERGE verdict; CI after the reset.

## Rules that bit this week

- **Quiet windows:** no merges/deploys 12:30–17:00Z daily (weather-book restarts thin the scored passes), or Sun 20:00 – Mon 04:30 EDT (the round).
- **Grep every reader of a changed value, including model inputs,** before claiming "X doesn't reach Y". weather_predictor.py:317 reads mid_yes.
- **A review that can reach a network host must be inert by construction.** The 302 test used a live Location; tau's mutation agents run under a loopback-only guard.

Detail: `.claude/handoff/2026-09-24/SESSION_STATE.md` (the append-only running log), `.claude/handoff/2026-10-02/v111scan/`.
