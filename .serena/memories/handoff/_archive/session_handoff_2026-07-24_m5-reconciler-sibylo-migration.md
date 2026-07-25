# Session handoff — 2026-07-24 (M5 settlement reconciler + sibyl-o migration day)

## What shipped today (all merged + gmk-deployed)

- **PR #1459 — M5 aged-open settlement reconciler + NFL class-aware stale-open window** (merge `2bd9835e`). THE sole v1.1 code gate (ADR-026 M5) closed:
  - `src/sibyl/learning/settlement_reconciler.py`: cache replay (`data/settled_crypto_results.jsonl`) → ONE bounded Kalshi bulk-API attempt (`/markets?tickers=` chunks of 50 + `/events/{ticker}` ≤60/run) → quarantine (`reconciler:api_lost_pre_capture`) ONLY for API-verified-gone contracts. Three no-unverified-quarantine guards: 404=authoritative vs transport-error=unchecked; returned-without-result → `unresolved` set (never quarantine-eligible); 404 on a GUESSED event ticker promotes nothing.
  - `settle_reason` param on `mark_settled_forecasts` (`reconciler_cache`/`reconciler_api` vs `'forecast'`); no scoreboard reader filters on it.
  - `measurement_health.aged_open_predicate()` = SINGLE source of truth for stale_open invariant AND reconciler discovery; `STALE_OPEN_CLASS_OVERRIDES = {"nfl": (("KXNFL-%", 24*240),)}` (season futures age on their own 240d window — never excluded, still page in March).
  - Ops: `scripts/run_settlement_reconciler.py` (dry-run default) + `sibyl-settlement-reconciler.timer` daily 14:30 UTC (enabled on gmk).
  - **EXECUTED on gmk**: 3,833 aged rows / 139 contracts → 87 cache + **45 live API-recovered** (the event/list endpoints DO retain results the single-market GET 404s on!) + 7 quarantined (254 rows). 0 errors, 0 unresolved. crypto stale_open FAIL→pass; scorecard M5 FAIL→WARN(non-blocking). v1.1 remaining: M1/M2/M4 calendar-locked Aug-19, M6 at-cut.
  - Panel: design consult (6 legs) + implementation review (6 legs; OpenAI quota-dead). Both consensus blockers fixed pre-merge (unresolved-market guard; class-aware discovery); 4 claims refuted with evidence (param order, int(row[0]), TZ, pagination).
- **PR #1457** — v1.1 close plan (`docs/superpowers/plans/2026-07-24-v11-close-plan.md`) + sibyl-o URL sweep (36 files). **PR #1458** — TODOS C8 waiver struck + ADR-026 → Accepted.
- **Repo migrated to sibyl-o/sibyl** (GitHub Enterprise). Branch protection classic, 7 required checks. Full quirk list in mac auto-memory `reference_sibyl_o_migration.md`.

## Live state / open threads

- v1.1 P0 remainder (next sessions, plan §): P0-2 economics evaluator model_dir fix (weekly retrain DISCARDED since May-19); P0-3 MLB serve-health conf-0 stub subset + MLB/NHL dual-writer race; P0-4 dead-daemon alerting + promotion try-restart. P1 hygiene batch (weather retrain honesty, NHL EDGE seasons hardcode, SIBYL_RETRAIN_CONSUMER, alpha_decay wire, worktree-ify gmk routines).
- External checkpoints: **Sun 2026-07-26 ~16:00 UTC** first panel-of-N synthesizer run (verify); Mon 07:00 UTC LLM-challenger maturity; **2026-08-19** pre-registered decision look → M1/M2/M4.
- gmk uv.lock churn: uv-version theory DISPROVEN (gmk=0.11.6=CI; controlled repro clean). Writer = 02:00 research-audit routine editing the shared checkout. Durable fix = worktree-ify routines (P1).
- measurement-health residual warns (all pre-existing/benign): reemission (informational, scoreboard dedups), mlb_v1 freshness (deprecated model residue).
- Crypto RV soak (`sibyl-crypto-rv-soak.service`) continues; v18 flag stays OFF until soak GO + operator sign-off.
