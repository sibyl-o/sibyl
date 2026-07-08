# Session handoff 2026-06-21 — domain feature-source consistency + sports promotion gap

Long session. Two big arcs (feature-source consistency, sports model-promotion gap) on top of a lead-up
(OCaml/R expansion, ADR-020 Phase-1, MLB Statcast). All merged + gmk-deployed + verified. Detail lives in
the file-based auto-memory: `project_domain_feature_source_audit_2026-06-21`,
`project_sports_promotion_gap_2026-06-21`, `project_soak_prep_4items_2026-06-20`.

## Arc 1 — Sports model retrain→production promotion gap (3 layers)
Nightly sports retrains kept improving a model production never adopted. THREE layers:
1. No gate + trainer writes a FIXED dir (`models/<domain>_v1`) → orphaned (mlb_v2-prod) or blind-overwrites
   prod (nhl_v1); + `_auto_register_model` (training.py:34) preserves a stale `deprecated` status on
   re-register.
2. Stale registry pointer (`get_production` returned the old version).
3. **Config pin overrides registry (binding)**: the paper service loads a hardcoded `model_dir` from its
   TOML, so even a registry flip never reaches the flywheel.
FIXED:
- **#1049** `src/sibyl/autopilot/sports_promotion.py` + `sibyl model auto-promote <domain> [--candidate]
  [--dry-run]`: gate promotes to production iff Δacc≥+0.01 AND ΔAUC≥+0.015 AND Brier-not-worse on a
  trustworthy OOS holdout; fail-closed. `retrain_sports_weekly.sh` writes a VERSIONED candidate dir +
  runs the gate. Sports are paper-only → autonomous promotion is the ADR-005 paper-autonomous step.
- **#1050** `factory._resolve_model_dir`: config `model_dir = "@production"` follows the registry; sports
  paper configs switched to it (equities keeps its explicit pin per ADR-011). The binding layer.
- **#1052** NFL reconciled: a 5-lens adversarial workflow proved `nfl_v4` (pruned 418→92 + tuned, better
  on the SAME val, features a CLEAN SUBSET of nfl_v3 → zero gkx risk, ALREADY the running model) should
  be production. Manual `model promote nfl_v4` (gate would HOLD on Δacc, this is operator reconciliation)
  + `paper_nfl.toml → @production`. MLB whiff model (mlb_v1) also promoted + LIVE.
NOTE: `/etc/sibyl/paper_nfl.toml` uses UNDERSCORE (vs paper-mlb.toml hyphen) — verify the exact name a
service's ExecStart reads before `sudo cp`.

## Arc 2 — All-7-domain feature-source consistency ("make consistent across ALL domains")
Triggered by NFL paper logging `'NoneType' has no attribute fetch_one`. A 7-domain audit workflow found a
SYSTEMIC silent-degradation class: a starved feature pipeline → the model silently scores the neutral
0.5/confidence-0 stub (dark book, warn-not-fail). Operator selected all 4 follow-ups; all SHIPPED + LIVE:
- **#1054** NFL db auto-init: `NFLDomainPlugin.__init__` now builds `NFLDatabase(NFLDatabaseConfig.from_env())`
  (mirrors MLB/NHL; from_env not bare — NFL dataclass defaults hardcode password=""). Verified 0 errors.
- **#1055** (A) MLB/NHL season-starvation — **the CONFIRMED-LIVE 0.5-scoring bug**: `get_prediction_context`
  gated on `if "season" in self._config`; paper configs never set it → empty context → 0.5 every contract.
  Fix: default season per-sport (MLB=calendar year, NHL=Oct–Apr END year). + (D) MLB/NHL db now read env at
  CALL time (`_env_defaults()`, was import-time `_DEFAULTS` freeze).
- **#1056** (B) economics: `_wire_economics_macro` loud-warns when macro empty (was silent no-op).
  economics is healthy on gmk (FRED_API_KEY set); macro-None is SAFE (confidence-0 → trade gate blocks).
- **#1061** (C) observe-only feature-starvation tripwire `src/sibyl/monitoring/feature_starvation.py`:
  a 4-approach design panel chose RESULT-SHAPE detection (prob≈0.5 ∧ conf≈0) needing ZERO feature plumbing
  + ZERO risk-path edits; disambiguates starvation from a genuine 50/50 via NaN-degraded feature dict.
  Wired observe-only in `directional.py`/`hybrid.py` _get_prediction (reads, never mutates, fail-soft).
  Dashboard `GET /api/portal/feature-starvation`. VERIFIED LIVE: fires on synthetic stub, 0 false-positives
  + 0 errors on the healthy book. The panel REJECTED the risk-layer approach as most-dangerous (one missed
  fail-closed branch halts the soak).

## Lead-up (same session, all merged)
- OCaml/R alpha expansion: 13 PRs (#1029-#1047 cluster) — see `mem:systems/ocaml_r_alpha_expansion_audit_2026-06-20`
  + 6 R strategies (urca/KFAS/extRemes/rugarch/vars + base) via `r_strategy_runner` + StrategyTournament.
  nanoparquet not arrow (gmk install tax).
- ADR-020 Phase-1 D+A (#1047): equities live-path safety — `LIVE_CAPITAL_CEILING=$1000` refuses the $100k
  default before the broker is touched; §7 gate is now a real fail-closed interlock. Verified REFUSING on
  gmk. Deferred follow-up (in PR body): bind §7 approval to provenance before a real live order.
- MLB Statcast: backfill (whiff populated 2015-26) + retrain → mlb_v1 has real whiff (importance 0.0078).

## Standing gotchas reinforced this session
- `just pre-push` is diff-scoped → misses full-suite tests (test_retrain_sports_weekly, OpenAPI-drift).
  Always check the full non-domains shard / declare new portal routes in `docs/api/portal_openapi.yaml`.
- New portal endpoint → `check_portal_api_drift.py --strict-added` fails until declared in the yaml.
- `git -C <worktree>` form for commits (guard reads shell cwd). safe-merge --force past workflow-lint
  (billing block). worktree-per-PR.

## Open / not done
- ADR-020 §7 approval-provenance hardening (tracked in #1047) — before any real live order.
- Feature-starvation observer coverage gaps (documented, not bugs): weather pure-CDF path, futures/Elo-MC
  sub-models, Festina/equities-v7 conviction loop (separate score path, not DirectionalStrategy).
- The `if-none-match` OpenAPI CHANGED drift is pre-existing (warn-only), not mine.
