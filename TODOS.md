# TODOS

Operator-visible todo list. Update by checking off items as they ship, not by deleting (preserves the audit trail). Add new items with a date and a link to where they came from.

**WORKLOG.md cross-link:** when checking an item off, append `→ WORKLOG <week_start>` — the Monday (YYYY-MM-DD) of the ISO week the work SHIPPED (PR merge date), e.g. `→ WORKLOG 2026-08-10` — so the closed item points into the weekly narrative. The matching WORKLOG bullet cites this item's exact code as `(closes TODOS <CODE>)` (one parenthetical per code; in `shipped` for work-closes, in `decisions` for obsolete/wontfix closes). Both directions are plain-grep anchors — no tooling required to follow them. Late check-offs point at the SHIPPED week, and the WORKLOG citation is backfilled there (an allowed additive fix).

**Autodev coupling (this file's ONLY one):** `scripts/todos_to_dispatch.py` (run by `auto_dev_supervisor.sh`) enqueues an item into the dispatch queue **only** when an OPEN `- [ ]` bullet carries a trailing `(auto-dev)` tag — explicit opt-in per item, nothing is auto-selected, and the parser ignores checked-off `- [x]` lines entirely (so the tag needs no stripping at close time). The tag has not been used since the June-2026 eval batch (AD-1..20). The rough edges from that era were in the surrounding loop, since fixed: draft-PR rot (→ `dispatch sweep-drafts`, the OPS #2146→#2160 class) and automerge squashing the first green commit (#1756 lesson). WORKLOG.md has no feeder and cannot trigger autodev.

---

## Open — Session 2026-08-16 (RSI endgame + release roadmap)

Provenance: post-reconciliation planning pass (WORKLOG 2026-08-10 week; ROADMAP Status 2026-08-16). RSI run-3 still computing; these sequence the path to block 1 and the v1.1 gates.

- [ ] **RSI-1 (P0) — Replay launch on run-3 completion.** `bash scripts/rsi_run3_replay.sh` on gmk (preconditions self-check: 12 artifacts + 12 .out + geometry sha). Hold ALL heavy CI while it runs (~30-35h uncontended). Then `rsi_pool_verdict.py replay/ --verify-against .` = the binding verdict. (2026-08-15 replay protocol)
- [ ] **RSI-2 (P0) — 2026-08-19 decision look.** ⚠️ CORRECTED 2026-08-17: there is NO §8 termination path — the frozen protocol contains `terminat` zero times, §8 is fix-forward + a §9-moved LOOK DATE, and §5 enumerates exactly three branches. The look reads **CONTINUATION / C-d** (every non-kill-path sleeve non-evaluable, which §5 says blocks FALSIFIED). Run the protocol, persist the full look table (`degenerate/NA` for non-evaluable, never an imputed value), log it append-only in the campaign log, then draft the #1618 post-look ADR. Operator-present. (docs/audits/2026-08-16-aug19-look-packet.md)
- [ ] **RSI-3 (P1) — Canary after a PASS verdict** (640 real-LLM proposals, 3 failable criteria, HALT on any; `scripts/rsi_run_canary.py`). Block 1 no earlier than 08-19.
- [ ] **REL-1 (P1) — Re-run contention-killed weeklies.** ✅ **MLB DONE 2026-08-17** (`models/mlb_20260816`, exit 0) — and the cause was PRIORITY, not the ceiling: it got 88% of ONE core against 12 RSI shards at the same Nice=10, so XGBoost never reached its parallel fits. Fixed with Nice=0 + a 4h seatbelt; M4 is now accruing. → WORKLOG 2026-08-10. REMAINING: sibyl-retrain-{dl-experts,nfl} + sibyl-weekly-pm-letter (same contention class, same fix likely applies).
- [ ] **REL-2 (P2, DOWNGRADED) — producer-side sizing fix (#1860).** ⚠️ No longer blocks the successor: Wave-3b's control averages the members evaluable ON EACH DATE instead of intersecting all of them, so one dead member removes only itself (#1869). Still worth doing — a dead member is still a lost member — but the 30-day clock no longer waits on it. #1859's non-binding risk limits (the other half of the root cause) are already fixed. (#1860, docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md)
- [ ] **REL-6 (P0) — Wave-3b pre-registration: THE remaining M2 blocker.** The §9 amendment (merged 2026-08-17) authorizes the successor's construction, not its verdicts — it requires a subsequent §9 amendment fixing membership, first look date and evaluability floor BEFORE the first observation. Nothing accrues until that is filed. Forward-only; no back-dating, no import of Wave-3 rows.
- [ ] **REL-3 (P2) — Operator: +1242c equities_252d reseed decision** — adjustment row vs stay-red-honest (#1844 diagnosis; `reseed_events` machinery).
- [ ] **REL-4 (P2) — Trader-owns-its-resources pair:** #1842 (LiveTrader.stop() cascades subscriber close) + #1845 (paper-ledger durable outbox) — one arc, shared design. Then #1834 (start()/stop() lifecycle lock completion).
- [ ] **REL-5 (P3) — #1545 residuals** (dx-paper fail-closed reads / assigned-shares hole) — recurring off-hours rescue cost.

## Open — Session 2026-06-14 (pre-GA pristine sweep → post-cut follow-ups)

Provenance: night-before-v1.0.0 pristine sweep. All Sibyl unit failures cleared (digest would-ticket=0); #938 fixed the retrain-equities prod→main push (exit-128) + the MLB retrain timeout; #934 train + straddle-disable applied. These three are **deliberately deferred to AFTER the GA cut** (none gates C5) and are **needs_human** (money-path / prod-git-surface), NOT `(auto-dev)`.

- [x] ~~**GA-FU-1 (P2) — Untrack the `models/` gitignore-drift.**~~ **CLOSED 2026-07-30 as OBSOLETE — do NOT run the untrack.** Superseded by the **ADR-011 addendum** (`docs/adr/011-model-artifact-store-deploy-topology-addendum.md`, 2026-06-16 — *two days after* this item was written), which considered untracking and **rejected** it: the live-order path loads weights from disk, and *"a fresh box that hydrates via `git pull` would lack any untracked file — so committed baselines must stay tracked."* Executing the runbook would have broken fresh-box deploys. The addendum solved the same dirty-tree problem the other way (listless `git update-index --skip-worktree` of exactly the files git reports mutated) and **all three of its changes shipped**: the `models/` step in `scripts/git_skip_worktree_seeds.sh`, `scripts/reconcile_gmk_model_tree.sh`, and `cleanup_models._skip_worktree_tracked`. Verified live on gmk 2026-07-30: **327 of 423** tracked model files skip-worktree'd, **zero** modified/deleted tracked files, and the only `models/` entries are `??` untracked new dirs — which never block `git pull --ff-only`. The premise ("perpetually dirties the prod tree and aborts the deploy pull") is no longer true. The #938 prod→main push it also cites was fixed separately by that PR.
- [x] **GA-FU-2 (P2) — Earnings-aware overlay reframe** (ADR-018 P1). The standalone `earnings_straddle_strategy.ml` is ADR-017 class B (retired) AND a stub (no exit, dead FMP feed). Salvage its substrate into the sanctioned short-premium overlays: (a) fix the dead earnings feed (`scripts/earnings_calendar_service.py` FMP→Finnhub/AlphaVantage, fail-closed); (b) `covered_call_strategy.ml` — suppress writing a call across an earnings date on a HOLD (serves the `assignment_rate<25%` soak gate); (c) `csp_strategy.ml` — earnings-proximity + implied-move skip/widen of the premium threshold. Class C ⇒ no override. Draft PR opened this session (`claude/earnings-overlay-2026-06-14`); merge post-cut. (workflow `wf_be4dc694-36a`, ADR-017/018) **CLOSED 2026-08-15 as SHIPPED — PR #940 (merged 2026-06-19) shipped the earnings-aware covered_call/csp gating + dead-earnings-feed fix (ADR-018 P1), exactly the (a)/(b)/(c) scope. → WORKLOG 2026-06-15**
- [x] **GA-FU-3 (P3) — Volatility strategy-suite soaks** (ADR-018 P2–P4). Under ADR-017 class D, paper-soak-gated, off by default: VRP harvest (`VRPHarvestStrategy` exists), dispersion (`dispersion_strategy.ml` exists), defined-width gamma scalp (`gamma_scalp_strategy.ml` exists). Each: wire to engine surfaces → soak behind `SIBYL_ADR002_OVERRIDE` → ADR-005 asymmetry (paper→shadow auto, live needs `/promote_from_shadow`). Sequential, lower priority than GA-FU-2. **CLOSED 2026-08-15 as SHIPPED — dispersion/gamma_scalp/vrp_harvest all run status=active as measured paper sleeves in `configs/strategy_manifest.toml` (ADR-023 Phase 4, PR #1223 + `sibyl-strat@.service`). → WORKLOG 2026-07-06**

## Open — Session 2026-06-12 (PR #866 deep-dive follow-ups)

Provenance: 24-agent adversarial review of PR #866 (crypto scalar-bracket leg cap, Layer 4c). Verdict MERGE_WITH_NITS, no blockers; these are the two should-fix items deferred past the merge. **Deliberately NOT `(auto-dev)`** — both touch the risk/strategy money-path (needs_human), so they are operator-scoped, not safe-path auto-merge.

- [x] **866-FU-1 (P2, was-major) — SHIPPED (this PR, 2026-06-12). Extend the bracket-leg cap to weather scalar-brackets.** Added a shared classifier `src/sibyl/domains/shared/scalar_bracket.py` (`is_scalar_bracket` / `scalar_bracket_event_id`) covering crypto price-event partitions AND all 5 weather threshold families (`KX{HIGH,LOW,SNOW,RAIN,WIND}`, compact + legacy + `FX-` forms); Layer 4c (`_bracket_event_id`) now keys on it instead of the crypto-only parser. Verified all 5 families are genuine same-print ladders (no independent binaries) and distinct (city, date, metric) stay separate (no over-collapse). The weather key is built from the parser's clean `(contract_type, target_date, city)` fields so negative-temperature strikes (`…-T-5`, routine winter daily-lows) and the `FX-` venue prefix can't split one event (FU-1 review findings WS1/CT2). (PR #866 review, finding GB1)
- [x] **866-FU-2 (P2) — SHIPPED (this PR, 2026-06-12). Aggregate-$ ceiling for scalar-bracket events (risk-side half).** Layer 4c now enforces an aggregate per-event cost-basis ceiling (`max_bracket_event_pct`, default 10%) in addition to the leg-count cap, reduce-to-fit like Layer 3 but **resolver-independent** — so the count cap (N) × per-position cap (Layer 1) can no longer compound into an N×(per-position) correlated bet when no `group_resolver` is wired (closes the DE2 gap: a 3-leg crypto event was bounded to 30% without a resolver, now 10%). Covers crypto + weather events. **Strategy-side joint-Kelly sizing (SP1) is intentionally NOT included** — that sizes legs jointly at signal-generation time (touches strategy code, a larger separate change); the risk-gate $-ceiling is the load-bearing safety half and is sufficient to bound the correlated drawdown. If joint-Kelly sizing is still wanted, track it as a fresh item. (PR #866 review, findings DE2/SP1)
- [x] **866-FU-3 (P2) — SHIPPED 2026-07-17 (branch `claude/econ-ladder-leg-cap-2026-07-17`, PR pending). Extend the bracket-leg cap to economics same-release strike ladders.** `scalar_bracket.py` now derives an `(indicator, period)` release key from `EconomicsContractParser` fields (`ECON:CPI:2026-07`, `ECON:GDP:2026Q2` — unifying legacy `KXGDP-26Q2` + release-date-keyed `KXGDP-26JUL30` forms of one print, `ECON:FED_DECISION:2026-07` per-meeting FOMC partition, `ECON:RATE_CUTS:2026-12-31`, `ECON:CPI_MAX_YOY:2027`); distinct periods stay separate, generic/unparseable ids fail OPEN (no key). Layer 4c count cap + 866-FU-2 $ ceiling both now bind per release (the 8/8 CPI ladder characterized pre-fix caps at 3). Original wording follows. — The FU-1 review found economics *same-release* strike ladders — e.g. `KXCPI-26JUN` `-T2.0` / `-T2.5` / `-B3.0` legs off one CPI print — are the IDENTICAL correlated-leg trap as crypto/weather (one underlying print, legs that stop out together) but remain uncapped (an 8-leg CPI ladder admits 8/8 through the real checker), and `sibyl-paper-economics.service` routes through this gate. Closing it needs an economics-aware key that groups by `(indicator, period)` while keeping genuinely-independent *periods* separate (`KXGDP-26Q1` vs `KXGDP-26Q2` must NOT collapse — unlike crypto/weather, economics mixes both shapes). Extend `scalar_bracket.py` to economics with that key + tests, or it stays a documented gap (named in `scalar_bracket.py`'s docstring). (FU-1 review, finding CT1)

---

## Auto-dev eval batch (2026-06-02)

Twenty safe-path items seeded for the autonomous dev loop (PR #626) as a graded strength
eval. Drawn from coverage/doc gaps in the last two weeks of merged PRs (#511–#631). All are
auto-merge-eligible paths (docs/tests/`scripts/check_*.py`); 19 create NEW files, AD-20 is an
append-only README edit. Tagged `(auto-dev)` so `scripts/todos_to_dispatch.py` enqueues them.

> **Reconciliation 2026-06-10:** the autonomous dev loop shipped the entire
> batch (AD-1..20) via real PRs, but the boxes here were never ticked. All 20
> verified 2026-06-10 (files present + substantive; the 8 test files + 2 guard
> tests run green — 98 + 22 passing); boxes flipped below with their landing
> PRs. The batch is closed.

**Docs / READMEs (new files):**
- [x] ✓ #722 (verified 2026-06-10) **AD-1 (P5) — Document the dispatch autonomous-dev-loop subpackage.** (Depends on #626 being merged — `claude_resilient.py`/`automerge.py` aren't on `origin/main` yet, so this runs LAST.) Create `src/sibyl/dispatch/README.md` covering the queue → worker iterate-to-green → `claude_resilient` rate-limit handling → `automerge` safe-path classifier, with env knobs (`SIBYL_AUTODEV_*`). (auto-dev)
- [x] ✓ #649 (verified 2026-06-10) **AD-2 (P2) — Document the positions ledger + reconcilers.** Create `src/sibyl/positions/README.md` covering `ledger.py` (CAS `upsert(expected_version=…)`, `apply_mark` mark-to-market), the 5 reconcilers (Alpaca/IBKR/Kalshi/Public/paper), and DriftEvaluator. (auto-dev)
- [x] ✓ #650 (verified 2026-06-10) **AD-3 (P2) — Document the OCaml DxKernel Python bridge.** Create `src/sibyl/ocaml/README.md` covering `DxKernel` (ADR-007): synchronous JSON-RPC, subprocess vs `$SIBYL_DX_KERNEL_SOCK` socket mode, error handling. (auto-dev)
- [x] ✓ #723 (verified 2026-06-10) **AD-4 (P5) — Operator runbook for the autonomous dev loop.** (Depends on #626 being merged — runs LAST.) Create `docs/runbooks/dispatch-autonomous-dev-loop.md`: tag TODOS items, install the launchd supervisor, `~/.claude/AUTODEV_DISABLE` sentinel, logs, and failure modes. (auto-dev)
- [x] ✓ #651 (verified 2026-06-10) **AD-5 (P2) — Document the autopilot loop.** Create `src/sibyl/autopilot/README.md` describing the scheduled train → candidate-eval → auto-promote loop (ADR-005) and its env/flag gates. (auto-dev)
- [x] ✓ #703 (verified 2026-06-10) **AD-6 (P2) — Document the CLI subpackage.** Create `src/sibyl/cli/README.md` listing the 15 CLI sub-modules and the top-level `sibyl …` commands (run/train/model/research/scan/…). (auto-dev)
- [x] ✓ #705 (verified 2026-06-10) **AD-7 (P2) — Document the IPC bridges.** Create `src/sibyl/ipc/README.md` covering the file-based DXBridge (`/tmp/sibyl-dx/*.json`) and the warm `r_bridge` Rscript JSON-RPC worker (ADR-008). (auto-dev)
- [x] **AD-8 (P2) — Operator runbook for the mark-to-market ledger.** Create `docs/runbooks/adr013-mark-to-market-ledger.md` (ADR-013): seed-with-realized-baseline, MTM producers, 3-way assertion, soak exclusions. (auto-dev)

**New unit-test files (pure / mockable logic):**
- [x] ✓ #707 (verified 2026-06-10) **AD-9 (P3) — Test reconciliation balance tolerance.** Create `tests/unit/execution/test_reconciliation_tolerance.py` unit-testing `_effective_balance_tolerance()` (#584): 100¢ floor, scales with `|balance|`, zero-equity guard. (auto-dev)
- [x] ✓ #708 (verified 2026-06-10) **AD-10 (P3) — Test ledger mark-to-market.** Create `tests/unit/positions/test_ledger_mark.py` for `apply_mark()` (#592): sets `mark_cents`/`mark_ts`, persists through `snapshot()`, overwrite cascade. Mock the DB like `tests/unit/positions/test_ledger.py`. (auto-dev)
- [x] ✓ #709 (verified 2026-06-10) **AD-11 (P3) — Test the ADR-005 precondition gate.** Create `tests/unit/learning/test_adr005_gate_preconditions.py` for `evaluate_adr005_preconditions()` (#574): ≥5 dl_experts pass, <5 fail, bypass env honored. (auto-dev)
- [x] ✓ #710 (verified 2026-06-10) **AD-12 (P3) — Test PublicReconciler edge cases.** Create `tests/unit/positions/test_reconcilers/test_public_edge_cases.py` (#594): option multiplier `None→1`, partial-failure isolation (one bad position doesn't block others), `domain` default `equities`. (auto-dev)
- [x] ✓ #711 (verified 2026-06-10) **AD-13 (P3) — Test alpha-funnel per-domain breakdown.** Create `tests/unit/monitoring/test_alpha_funnel_breakdown.py` (#578): tournament runs + lessons bucketed by domain; untagged → `""` bucket; breakdown sums to aggregate. (auto-dev)
- [x] ✓ #713 (verified 2026-06-10) **AD-14 (P3) — Test multi-venue reconciliation fallback.** Create `tests/unit/execution/test_reconciliation_fallback_venues.py` (#585): the reconciler-less fallback iterates `self._clients` with per-venue `try/except` and aggregates positions+balance. (auto-dev)
- [x] ✓ #715 (verified 2026-06-10) **AD-15 (P3) — Test tournament model_id_filter isolation.** Create `tests/unit/research/test_tournament_model_id_filter_isolation.py` (#570): filter → only matching outcomes; `None` → all; two challengers with different filters stay isolated. (auto-dev)
- [x] ✓ #716 (verified 2026-06-10) **AD-16 (P3) — Test CVaR gate live-equity tracking.** Create `tests/unit/risk/test_tail_risk_live_equity.py` (#577): repeated `CVaRGate.update_equity()` rescales the cents thresholds; rejects ≤0. (auto-dev)

**New lint guards (`scripts/check_*.py` + test; follow the `check_innerhtml_escapes.py` template, baseline existing hits so the guard's own `test_real_repo_exits_clean` passes; do NOT wire into pre-push/CI):**
- [x] **AD-17 (P4) — Guard: hardcoded absolute paths.** Create `scripts/check_hardcoded_paths.py` + `tests/unit/scripts/test_check_hardcoded_paths.py` flagging `/home/sibyl` / `/Users/` literals in `src/sibyl/**`, with a baseline for existing hits. (auto-dev)
- [x] ✓ #719 (verified 2026-06-10) **AD-18 (P4) — Guard: subprocess API-key leak.** Create `scripts/check_subprocess_api_leaks.py` + test flagging `subprocess` calls that invoke `claude` without stripping `ANTHROPIC_API_KEY` (allowlist `claude_subprocess_env()`). (auto-dev)
- [x] ✓ #720 (verified 2026-06-10) **AD-19 (P4) — Guard: systemd cross-scope reference.** Create `scripts/check_systemd_scope_crossing.py` + test flagging a system-scope unit referencing a user-scope unit (or vice-versa) under `deploy/`. (auto-dev)

**README sync (edit existing, append-only):**
- [x] ✓ #717 (verified 2026-06-10) **AD-20 (P3) — Sync monitoring README.** Append rows to `src/sibyl/monitoring/README.md` for `alpha_funnel.py` per-domain breakdown (#578) and the risk-lens panel (#572). Append-only; don't mutate existing rows. (auto-dev)

**Dead-code-audit follow-ups (2026-06-04 — safe, well-scoped):**
- [x] **AD-21 — ALREADY DONE (verified 2026-06-09 at HEAD `5d9ff96a`).** `tests/integration/test_config_wiring.py:29-31` already points at `CONFIG_DIR / ".archive" / "paper_crypto_v12.toml"` with an explanatory comment; the class no longer skips. Stale checkbox — no work remained. ~~Fix `TestPaperCryptoConfig` silent skip.~~ (auto-dev)
- [x] **AD-22 — ALREADY DONE, superseded by a stronger fix (verified 2026-06-09 at HEAD `5d9ff96a`).** `cli/__init__.py:806-808`: `walk-forward` defaults to `models/crypto_v16b`; `prefect_flows.py:218-244`: `crypto_train_flow` has NO model-dir default at all — `output` is required and raises `ValueError` (docstring explains both `crypto_v6` and `crypto_v16b` defaults are write-traps). Do not "restore" a default there. ~~Repoint the `crypto_v6` write-trap default.~~ (auto-dev)

---

## Open — Session 2026-06-01 (codebase-wide TODO discovery sweep)

Provenance: a 5-agent read-only `Explore` sweep (flywheel / equities / risk-exec / infra-ci / xlang) + synthesis, run after the E1-OP-4/5 thread closed. 16 deduped candidates with file:line evidence; `verified` = grep/read-confirmed, `hypothesis` = needs one verification step before scoping. Ranked by impact × tractability. **Not yet triaged by operator — review before starting.**

**⭐ Top 5 picks (highest leverage):** D1, D2, D3, D8, D6 below.

**P1 — highest leverage:**
- [x] **D1 — SHIPPED 2026-06-01 (PR #575, `f8d4e3f1`).** Widened `SUPPORTED_ORIGINS` to `{weekly_synthesis, feature_drift, alpha_decay}` (the `kind=HYPOTHESIS` anomaly origins; `settlement_loss` is `kind=EXPLAIN` and intentionally excluded — the original framing below was slightly off, corrected at fix time). `_spec_kwargs_from_payload` already defaults the thin payload, so no new parsing. ~~**D1 (P1, L, verified) — Anomaly-origin HYPOTHESIS tickets never reach the tournament.** `scripts/hypothesis_to_tournament.py:53` `SUPPORTED_ORIGINS = frozenset({"weekly_synthesis"})`;~~ lines 195/201 drop with `skip_reason="unsupported_origin"`. `anomaly_to_ticket.py:362` enqueues `kind="anomaly"`/HYPOTHESIS tickets whose origin is the anomaly kind (`feature_drift`, `settlement_loss`) → `materialize_one()` drops them forever. **The single biggest break in the ADR-005 autonomous promise** — the anomaly arm of the flywheel is one-directional. Fix: add `settlement_loss`/`feature_drift` to `SUPPORTED_ORIGINS` (or normalize origins). *(Overlaps LV-1(a) below — this is the verified file:line version.)*
- [x] **D2 — SHIPPED 2026-06-01 (PR #574, `a9f8e890`).** Added `tags` to `ChallengerSpec`; `auto_promote_eligible` calls `evaluate_adr005_preconditions()` for `dl_expert`-tagged challengers and holds on failure (fail-closed; `SIBYL_TOURNAMENT_BYPASS_ADR005_GATE=1` escape hatch). DL-scoped so plain challengers are unaffected. ~~**D2 (P1, S, verified) — Tournament auto-promotion bypasses the ADR-005 deploy gate.** `learning/adr005_gate.py:70 evaluate_adr005_preconditions()`~~ is called by `rl_deploy_gate.py`, `hedger_gate.py`, `optim/__init__.py` — but NOT by `research/tournament.py` (auto_promote path `tournament.py:486-603` has zero adr005 refs). A DL/NN challenger could auto-promote to shadow_production violating the ADR-005 §5 deferral. One-call wiring fix on the highest-leverage autonomous path.
- [x] **D3 — SHIPPED 2026-06-01 (PR #571, `35076ccd`).** `LiveTrader.__init__` now raises `RuntimeError` when the gate fails to init AND `config.mode=="live"` (fail-closed); paper/observe/off keep the best-effort `None` fallback. ~~**D3 (P1, M, verified) — TradeApprovalGate init failure fails OPEN.** `execution/live_trader.py:247-249`~~ swallows init exceptions → `self._approval_gate = None`; downstream (`live_trader.py:1532`) then no-ops approval. A misconfig boots the trader with approvals silently OFF + one WARNING. The whole shadow→live safety story (ADR-005 PROMOTE asymmetry) rests on this gate. Fix: fail-closed when `mode="live"`, or emit an operator alert/health metric.

**P2:**
- [x] **D4 — ALREADY DONE (verified 2026-06-01, no PR).** Re-verification found the harness was built since the sweep: `tests/shared_test_vectors/` now has 8 reference JSONs (heston/sabr/bates/rough_heston/svi/american added) and `test_{heston,sabr,bates,rough_heston,svi}_parity.py` all exist with golden vectors + correctness anchors. The D5 prerequisite (kernel handlers) was the gate; the Python parity harness is built on top. ~~**D4 — Extend ADR-009 parity harness to exotic pricers.** `tests/shared_test_vectors/` has only `bs_reference.json`+`nn_reference.json`;~~ only `test_nn_ocaml_parity.py` exists. `ocaml/lib/trading/vol_arb.ml:373-410` live-calibrates Heston/SABR/Bates/RoughHeston feeding Festina; crypto `american_pricer.py`+`vol_surface.py` (SVI/eSSVI) feed live crypto with Python-only self-tests. Every exotic pricer touching a live signal has NO cross-language golden vectors → OCaml/Python can drift undetected. Start with Heston+SABR golden vectors. *(= LV-2 first-PR, with verified scope.)*
- [x] **D5 — ALREADY DONE (verified 2026-06-01, no PR needed).** The premise was a stale grep on my part: `price.sabr`, `price.bates`, `price.rough_heston` handlers are ALREADY in the methods list (`handlers.ml:42-43`), have dispatch arms, AND have `test_kernel_handlers.ml` coverage. Confirmed by exit-coded grep + `dune test` (16/16 pass incl. bates/rough_heston dispatch). The real D4 prerequisite is a *Python* caller exercising these kernel methods — a separate gap, not an OCaml one. ~~**D5 — OCaml kernel exposes only `price.heston` via IPC.**~~
- [x] **D6 — SHIPPED 2026-06-01 (PR #578, `1e87a7f8`).** `FunnelReport.breakdown` ({stage: {domain: count}}) computed for the 4 domain-carrying stages from `ticket.payload['domain']` / `Lesson.domain`; `to_dict()` emits it additively (portal endpoints get it transparently). Per-skip-reason breakdown deferred (not a queryable column) — noted as a follow-on. ~~**D6 (⭐P2, M, verified) — Alpha funnel + flywheel dashboard are aggregate-only.** `monitoring/alpha_funnel.py:132`~~ counts TOURNAMENT_RUN across all domains (no domain/skip_reason breakdown though `RoundOutcome` carries both); `ops_dashboard.py` flywheel view is leaderboard-snapshot only; `auditing/checks/flywheel.py` only WARNs at 14d-stale. The loop can stall at any stage with a 14-day WARN as the only signal. Per-domain funnel metrics (anomalies_pending, tickets_in_tournament, scorers_idle_hours, rounds-by-domain) make every other flywheel gap diagnosable. *(Merges LV-1(c).)*
- [x] **D7 — SHIPPED 2026-06-01 (PR #581, `a7d090ed`).** Removed the dead `_isotonic_cal` init + always-False predict branch (never fit/loaded); regressor raw score passes through (its effective behavior). Behaviour-preserving. ~~**D7 — v8c LambdaRank isotonic calibration path is dead.** `model.py:78`~~ `self._isotonic_cal=None`; never loaded from disk; `trainer.py` has ZERO isotonic refs. So the LambdaRank predict branch (`model.py:574`) always returns raw uncalibrated rank scores while v7 (XGBRegressor) uses `beta_cal` — an apples-to-oranges A/B biasing the v8c shadow soak. Either fit+save+load isotonic for the regressor path, or document LambdaRank scores as intentionally raw + remove the dead `hasattr` branch.
- [x] **D8 — SHIPPED 2026-06-01 (PR #577, `49ae27cf`).** Added `CVaRGate.update_equity()` (seeded from config so static callers unchanged); `check()` reads `self._equity_cents`; `RiskManager.update_equity()` forwards live equity to the gate after the kill switch. ~~**D8 (⭐P2, M, verified) — CVaR gate `equity_cents` is static at construction.** `risk/tail_risk.py:50`~~ `TailRiskConfig.equity_cents=100_000` set once; thresholds (`tail_risk.py:451/458/590`) read it; no setter, kill_switch equity updates don't propagate. CVaR cents thresholds are frozen at $1000 bankroll → after deposits/settlements, CVaR-relative sizing + block/scale gates mis-fire. Wire `kill_switch.update_equity()` → `TailRiskGate.update_equity()`.

**P3:**
- [x] **D9 — NOT A BUG (verified 2026-06-01, no PR).** Re-verification: all 5 reduction paths in `position_limits.py` (300-575) already guard `if max_qty <= 0: return approved=False` BEFORE setting `signal.quantity` — a scaled-to-0 order can't be approved. The original claim was stale. ~~**D9 — Position-limit reduction can scale qty to 0 yet return "approved".** `risk/position_limits.py:275-332`~~ scales qty but never validates `result > 0` / a minimum quantum before approving as "reduced" → phantom 0-contract orders reach the executor. One-line floor check.
- [x] **D10 — SHIPPED 2026-06-01 (PR #587, `310f5f09`).** Wired (opt-in): `_reconciliation_loop` reads `_dx_bridge.read_positions()` → `risk_manager.update_external_positions()` + `reconciler.update_dx_positions()`; `_check_dx_positions()` emits `dx_position` discrepancies on per-contract divergence (300s staleness guard). Surfaces DX drift as observable discrepancies; full PG-ledger persistence (dx ∉ VALID_BROKERS) is a deferred L follow-on. ~~**D10 — OCaml DX external positions never persisted to the ledger.** `risk_manager.py:370-371`~~ merges `update_external_positions()` into risk checks only; `reconciliation.py:125-152` never reads them → DX broker drift can't surface as a reconciliation discrepancy. Blind spot in multi-host position truth (ADR-012 DX hedges crypto+equity-option books).
- [x] **D11 — SHIPPED 2026-06-01 (PR #585, `bac0e506`).** The reconciler-less fallback now iterates `self._clients.items()` summing positions+balance across all venues (per-venue try/except), instead of polling only the primary. Single-venue unchanged. ~~**D11 — Multi-venue reconciliation fallback reads only the primary venue.** `execution/live_trader.py:1963`~~ — when Reconciler is None, fallback uses `self._client.get_positions()` not `self._clients`. With Phase-1 futures on ibkr+kraken, secondary-venue drift is invisible on the fallback path. Iterate `self._clients`.
- [x] **D12 — SLICE 1 SHIPPED 2026-06-01 (PR #589, `68b98dbb`); more slices remain.** Re-verification corrected the count to **7037 lines / 80 routes**. A big-bang split is infeasible (routes close over `project_root`/`reader`); shipped the safe first slice — extracted the 6 self-contained Hermes/memory routes into `portal_routes_memory.register_memory_routes(...)`, establishing the sub-router pattern (7037→6835 lines, all 80 routes still register, OpenAPI drift clean). **Follow-on:** continue extracting cohesive route groups once the active sibyl-deps/sibyl-cifix sessions settle. ~~**D12 — Split `portal_routes.py`.**~~

**P4-P5:**
- [x] **D13 — SHIPPED 2026-06-01 (PR #583, `c2e3453f`).** Added optional `expected_version` to `ledger.upsert()`: gates the UPDATE on `version=%s` (stale write → no-op), returns `(cas_ok, version)`. Default path byte-identical (plain int) so all 4 reconcilers + `close()` unchanged. **Follow-on:** wire reconcilers to pass `expected_version` on retry (the mechanism is in; callers still use the default). ~~**D13 — Position ledger version never used for CAS.** `positions/ledger.py:19-20,72,156-201`~~ bumps+returns version, no caller checks it on write → concurrent writers (recon + strategy, or two trader instances) can silently lose `local_basis_cents`/`local_qty`. Add a CAS check in `upsert()`. Real data-integrity risk on the money ledger.
- [x] **D14 (P4, M, hypothesis) — Equities feature-completeness contract unenforced.** `extractor.py extract()` has 44+ optional params; `missing_handler.py:78` drops sparse features; `model.py:255-263` reads `feature_schema.json` best-effort (no-op if absent); trainer shows no explicit schema serialization. If FMP/UW drops mid-soak, whole feature groups go NaN silently (the v8c soak-scorer gap). **Verify the trainer-write half first**, then make predict-time drift guard fail-loud. *(Related to the now-fixed E1-OP-4 but a different layer: serve-time data-source dropout, not the assembly gap.)* **CLOSED 2026-08-15 as SHIPPED — both halves landed — `trainer.py` `write_feature_schema` (predict-time drift guard, Phase B #22 / audit F3) + `model.py` `_validate_feature_schema`. → WORKLOG 2026-05-11**
- [x] **D15 — SHIPPED 2026-06-01 (PR #582, `d908eb70`).** Added `tests/unit/risk/test_evt_scipy_parity.py`: same Pareto loss series through R `evd::fpot` + scipy `genpareto`, asserts shape/scale/sign agree (R arm skips gracefully without R). Bonus: R present in CI → the parity actually ran and PASSED (empirically confirms the ADR-008 fail-soft contract, not just skipped). ~~**D15 — R-EVT vs scipy genpareto fallback has no parity test.** `ipc/r_bridge.py:162-226`~~ + `tail_risk.py:209-227` fall back to scipy on R error; no test asserts R fpot ξ ≈ scipy genpareto on identical losses → a systematic divergence shifts CVaR thresholds depending on whether R is up. Add one golden-vector parity test (ADR-008).
- [x] **D16 — SHIPPED 2026-06-01 (PR #584, `fc69c9dc`).** Added `balance_tolerance_rel_pct` (1bp): effective tolerance = `max(100¢ floor, rel*|exchange_balance|)`, severity critical at >10x effective (was flat >1000¢). Small books unchanged; large crypto/futures books scale. Threaded through `AuditorConfig`. ~~**D16 — Reconciliation balance tolerance is a flat 100¢ for all domains.** `execution/reconciliation.py:130`~~ `balance_tolerance_cents=100` → $1 flat is fine for a $100 Kalshi book but false-trips on large crypto/futures positions. Make per-domain or equity-relative.
- [x] **D17 (P5, S, verified) — Decide Festina producer roadmap.** `trading/festina/__init__.py:82-84` DEFAULT_WEIGHTS include accumulation(0.20)/analyst(0.13)/fundamentals(0.11) with no writers (44% of declared weight); `missing_source_policy="redistribute"` zeros them at runtime. Composite runs correctly → this is a decision/clarity item: ship the 3 producers w/ owner+timeline, or set weights to 0.0 and close. 1-line decision doc to stop it re-surfacing. **CLOSED 2026-08-15 as SHIPPED — the ship-producers branch of the decision was taken — `scripts/score_{accumulation,analyst,fundamentals}.py` write `data/festina/*.json` and DEFAULT_WEIGHTS keeps them at 0.16/0.10/0.09. → WORKLOG 2026-05-18**

---

## ADR-006 §C8 — branch-protection operator waiver (2026-05-25)

**Status:** waived for v1.0.0 cut. Re-visit at v1.1.

GitHub Pro ($4/mo) is required to enable rulesets / branch protection on private repos — `gh api repos/sibyl-o/sibyl/branches/main/protection` returns 403 "Upgrade to GitHub Pro or make this repository public to enable this feature." Without Pro, the criterion (signed commits + required CI checks + force-push protection on `main`) cannot be enforced at the GitHub layer.

**Decision:** waive at v1.0 cut and mitigate at the local layer:
- Yubikey GPG / Touch ID via Secretive signs every operator commit (configured in `~/.gitconfig`).
- `scripts/_session-guard.sh` pre-commit hook refuses commits to wrong branch / cwd in parallel-session worktrees.
- `scripts/gc-claude-sessions.sh` sweeps registry + lists orphan branches for cleanup.
- 2 write-access collaborators (`jtyree`, `jixo434`) accept the same trust model.
- CI checks remain advisory — merge-with-failing-CI requires explicit operator approval (audit-trackable via `gh pr view`).

**Upgrade path:** Pay $4/mo, enable rulesets, run `gh api -X PUT repos/sibyl-o/sibyl/branches/main/protection ...` with required-checks list, then strike this waiver.

**ADR-006 §C8 verification:** "Either GitHub Pro rulesets enabled, OR explicit operator waiver documented in `TODOS.md`." → **this block satisfies the OR clause for the v1.0.0 cut.**

## ADR-006 §C8 waiver — v1.1 revisit (2026-07-24): WAIVER STRUCK

**Disposition:** operator purchased GitHub Enterprise (org `sibyl-o`); the repo was
transferred `raold/sibyl` → `sibyl-o/sibyl` on 2026-07-24 and **branch protection is
now ENABLED on `main`**: 7 required status checks (lint, typecheck, config-validate,
ocaml, test×2, integration), force-pushes and deletions blocked, `enforce_admins=false`
(operator retains the audited `safe-merge --force` escape for verified-unrelated reds —
the same discipline the waiver-era mitigation used, now as the exception rather than
the rule). Local-layer mitigations (Yubikey/Secretive signing, session guards) remain
in force. M8 satisfied via the protection branch of the check, not the waiver branch.

---

## Open — Session 2026-05-31 (end-of-cycle leverage review + v1.0 GA status)

Provenance: strategy brainstorm grounded in the last 50 merged PRs (#441–#505), 721 commits/30d, churn data, and 3 Explore passes (flywheel completeness, xlang correctness, dev-process). Full map: `~/.claude/plans/i-want-to-1-cryptic-dream.md`.

**Leverage map — four vectors, ranked (leverage × tractability):**

- [x] ~~**LV-1 (P1) — Activate the alpha flywheel**~~ ⭐ highest upside. ADR-005 loop is built but **dormant** — 1 promotion ever (equities_v8c, 2026-05-10). Blockers (verified): (a) `scripts/hypothesis_to_tournament.py:53` `SUPPORTED_ORIGINS = frozenset({"weekly_synthesis"})` — anomalies become lessons, never challengers; (b) 6/7 domains have `total_rounds=0` in `data/research/tournament_state_*.json` — scorers never fired (seam is `tournament_registry._SCORERS`, only equities+crypto wired); (c) no funnel observability (`ops_dashboard.py` leaderboard-snapshot only; `auditing/checks/flywheel.py` only WARNs at 14d-stale); (d) `learning/adr005_gate.py` is read-only, no auto-unlock. Build plan B0–B4 in the plan file. **Prereq B0 == E1-OP-2 below.** **CLOSED 2026-08-15 as OBSOLETE — superseded by ADR-021 (measurement-first re-scope) + ADR-023 — funnel observability shipped as the scoreboard (#1115/#1118/#1122, `monitoring/scoreboard.py`); remaining accrual is tracked under the ADR-021/023 program, not this 2026-05-31 framing. → WORKLOG 2026-08-10 (close-week pointer)**
  - **Reconciliation 2026-06-11:** materially advanced (epic not fully closed, leave open) — (a) D1 done; (b) all 9 domains now in `tournament_registry._DEFAULT_SCORERS` (no longer just equities+crypto); the shadow→live operator exit shipped (#832, `sibyl model promote-from-shadow` + migration 037); tournament intake / per-challenger scoring / retry-budget / settlement plumbing shipped (#835/#838–#843). Remaining LV-1 work: per-domain funnel-observability maturity + actually accumulating promotion-grade rounds.
- [x] **LV-2 (P2) — Xlang correctness / unblock ADR-010 → DONE (verified 2026-06-10).** The cross-language parity harness LV-2 asked for is shipped and green: `test_{heston,sabr,bates,rough_heston,svi}_parity.py` + `test_american_vectors.py` against 8 frozen golden vectors in `tests/shared_test_vectors/` — **56 tests pass** (golden-match + put-call-parity anchors + perturbation-breaks-parity negatives). Heston/SABR via **#512** (which caught a real **5× SABR bug**); the BAW American pricer cleared **ADR-010 Blocker 1** via **#514**. ADR-010 status is now "Blocker 1 CLEARED; Phases 2-3 gated." The remaining ADR-010 work (**Blocker 2** — the crypto pricing migration behind an XGBoost-feature model soak) is gated post-cut trading-path work, correctly deferred — NOT a freeze-safe test item.
- [x] **LV-3 (P2) — Cut the green-keeping tax.** ~15 of last 50 PRs were CI/process firefighting. `monitoring/portal_routes.py` = ~7,000 lines / ~40 routes (the #1 conflict magnet); no merge-gate (free-tier, §C8 waiver) → red-main merges; no PR-dedup (#495/#496 collided; this docs sync itself collided with #506); `models/README.md` referenced (CLAUDE.md) but **missing**. First PRs: split portal_routes into `routes_{dashboard,trading,research,monitoring}.py` + `register_routes(app)`; `gh pr` dup-title + CI-green checks in `just pre-push`; generate KEY_CLASSES.md + models/README.md weekly. **CLOSED 2026-08-15 as SHIPPED — all four asks landed — branch protection with 7 required checks (§C8 revisit 2026-07-24), `just pre-push` local CI mirror + pre-push hook, portal_routes sub-router split begun (PR #589), `scripts/sync_stats.py` doc-stats generation. → WORKLOG 2026-07-20**
- [x] **LV-4 (P1) — Finish v1.0 GA** (criteria status below; mostly soak-gated, pulled by LV-1 + E1-OP-2). **CLOSED 2026-08-15 as SHIPPED — GA was cut — git tag v1.0.0 exists (2026-06-15). → WORKLOG 2026-06-15**

**Remaining work to v1.0 GA** (ADR-006 §12 criteria).

> **Reconciliation 2026-06-10** (live `just release-check` against gmk + this
> week's PRs): **11 of 12 gates PASS; C5 is the only open gate** and it is pure
> calendar (soak matures ~2026-06-15). Boxes below ticked with evidence so the
> satisfied gates aren't mis-counted as 1.1 commitments at the cut (ADR-006
> §C2/C3). C1 stays WARN-by-design (release.sh bumps the version at the cut).
- [x] **C1** version/tag — in-tree is `0.4.1-dev` (next-`-dev` per `docs/RELEASE.md` §6); C1 is satisfied *at the cut* when the release PR bumps `pyproject.toml` to `1.0.0` to match the candidate tag · **C6** CHANGELOG `[1.0.0]` entry exists (UNRELEASED) · **C7** ADR-006 Accepted · **C8** branch-protection **waiver** documented (§C8 above) · **C9** `release.sh` executable + v0.4.0 release exists. *(5 hygiene gates already pass.)*
- [x] **C5 (P0, THE gating gate)** — ≥30 days on gmk with no P0/P1 incident. **OPEN — the only open gate; pure calendar.** release-check 2026-06-10: "soak day 25 of 30, clean (0 postmortems, 0 incident issues)" — matures ~2026-06-15. The incident half now runs the *corrected* search-API query (#831 fixed the dead AND-filter). **CLOSED 2026-08-15 as SHIPPED — the pure-calendar soak matured and the cut happened — git tag v1.0.0 (2026-06-15) exists. → WORKLOG 2026-06-15**
- [x] **C4 (P1)** — **PASS (verified 2026-06-10).** 0 open P1-C issues AND gmk `/api/portal/v1_release_clock` reports `c4.ready` (halt clean streak 7/7, no active halt). The recon-latch class that fed this was closed by #806.
- [x] **C11 (P1)** — **PASS (CI proxy, 2026-06-10).** `ci_green_check.sh` reports the gating workflows green for the main tip (integration job included); release-check C11 PASS. The `--full` local devdb01 run remains the optional at-cut re-confirm.
- [x] **C12 (P1)** — **PASS (verified live on gmk 2026-06-10).** `halts/active` count 0 · `risk-gates` 0 tripped layers · ≥1 `shadow_production` model (`equities_v8_use_meta_features`; v8c was demoted).
- [x] **C2 / C3 (P2)** — **CLOSED via #820 (2026-06-10).** No MISSING/PARTIAL P0/P1 rows in `docs/audits/2026-05-14/01-postmortem-action-status.md`; postmortem P1 ledger annotated with shipping PRs; no open `P1-B` boxes. release-check C2/C3 PASS.
- [x] **C10 (P2)** — **PASS (verified 2026-06-10).** `check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard` exits 0 (117 declared = 117 actual).

**P0 for GA criterion C12 (the v8c canary) — carried from E1-OP-2 (2026-05-23):**
- [x] **E1-OP-2 (P0) — v8c soak pipeline rot → FIXED 2026-05-31 (design-panel `wf_3cead848`; see memory `project_equities_v8c_soak_scorer_gap`).** Root cause was deeper than "n_fills=0": the soak was architecturally wrong. It expected a directional v8c paper-daemon to emit variant-tagged *filled* recs, but equities alpha is a weekly cross-sectional rank (never directional fills) — the daemon logged `trade_count=0` for its whole life and crash-looped on a 60s watchdog. Fix (design-panel `wf_3cead848`): retire the directional daemon; rewrite `scripts/equities_v8c_soak_monitor.py` to compute **offline walk-forward Rank IC** of the v7 vs v8c model dirs via `tournament.score_round_for_challenger` (the canonical equities scorer); re-point `equities_v8c_canary_decision.py` to gate on the **IC ratio** (promote iff `ic_v8c/ic_v7 ≥ 1.05`). Expected first real verdict: v8c 0.112 < v7 0.139 ⇒ ratio 0.81 ⇒ **REJECT/HOLD** (the first decision-grade signal the soak has produced). Also: watchdog 60s→removed (match v7) + `git mv` unit to user-scope + collapsed 4 unit-name spellings to one. **SCOPE CORRECTION:** E1-OP-2 blocks the v8c canary PROMOTE/DEMOTE call (**GA C12**) ONLY — it is **NOT** on the autonomous-flywheel critical path. The flywheel's validator outcomes are settlement-driven (`ValidatorOutcomeRecorder` / `validator_outcome_ledger.py`) and never read the soak parquet (verified: the soak parquet's only consumers are the canary + the monitor itself). The earlier "B0 == E1-OP-2 unblocks the flywheel" framing in LV-1 was wrong.
  - Operator on gmk (in PR body): `systemctl --user disable --now sibyl-equities-v8c-paper.service` (retired) · `git pull && scripts/sync_user_units.sh` · run `scripts/equities_v8c_soak_monitor.py run` · `scripts/equities_v8c_canary_decision.py run --force --dry-run` (expect REJECT). **Deferred follow-up:** fold v8c fully into EquityTournament + delete the bespoke soak pipeline (design-panel "Design 2" end-state) — but gated on E1-OP-4 below.

- [x] **E1-OP-4 (P1) — soak/tournament scorer feature fidelity → SHIPPED 2026-06-01 (PR #560), but the IC win was NOT this PR.** **Read this resolution first:** the high-value core (the `gkx_*` block, 28% of v7 importance) was actually fixed by **#548** ("compute gkx_* at score time", merged 2026-05-31) — a shared `compute_gkx_features()` for trainer+ValueScorer+Festina. #560 generalized that same shared-assembler pattern to **all 38 feature groups** (extracted `_build_feature_matrix`'s assembly into `src/sibyl/domains/equities/equity_feature_assembly.py`; trainer + `ValueScorer.score` now call one `build_feature_row`). gmk A/B (v7, 8 OOS month-ends): pre-#548 broken **−0.097** → post-#548 main **+0.0281** → #560 **+0.0225** (within noise — the non-GKX groups are immaterial to v7's post-Boruta 97-feature set). So #560 is **architectural/future-challenger value + IC-neutral on v7**, validated by a byte-identical golden test (zero v7 training drift) + 88 unit tests, NOT an IC recovery. The −0.097→+0.022 first measured was vs *pre-#548* main (a baselining error; mostly re-proved #548). The real remaining gap to 0.139 is **E1-OP-5 below**, not features. Full write-up + lesson: memory `project_equities_v8c_soak_scorer_gap`. *(Original diagnosis kept below for the method.)* Surfaced deploying the E1-OP-2 fix (#534/#538, 2026-05-31). The offline walk-forward IC came back **≈0/negative** (v7 ≈ −0.026/−0.056/−0.068 over 2025 month-ends; the symptom is real — it came from the genuine code path), nowhere near v7's known production IC of **0.139**. Root cause (verified by AST + greps, **2026-05-31 re-audit**; the original numbers in this entry were a tool-channel fabrication — corrected below; see memory `project_equities_v8c_soak_scorer_gap` for the fabrication warning): `ValueScorer.score` (`src/sibyl/domains/equities/backtest.py:123-169`) passes **only 3 kwargs** to `EquitiesFeatureExtractor.extract()` — `prices`, `fundamentals`, `fundamentals_history`. The trainer's `_build_feature_matrix` (`trainer.py:793`, the path that produced v7's 0.139) passes **38** at `trainer.py:1514`. **35 groups missing** from the scorer: every group the scorer omits → `extract` yields NaN for those features → the model NaN/median-fills them → near-noise scores.
  - **Where the 35 groups come from (verified sourcing map):** ~21 are per-ticker `store.load_*(ticker)` loads transformed inline (`insider`→`_summarize_insider`, `news/institutional/short_interest/estimates/options_flow/congressional/grades/growth/peers/price_targets/financial_scores`, and `uw_flow/uw_congressional/uw_insider/uw_greeks/uw_volatility/uw_shorts/uw_insider_flow`→`_uw_pit_dict`, `sec_8k/sec_13d`); 4 from batch maps built once (`finnhub_earnings_by_ticker`, `fmp_dividends/splits_by_ticker`, `uw_etf_passive_by_ticker`, lines 865-911); ~2 global (`macro`/`fred_macro`, `regime_features`←`regime_provider.compute_at_date(spy, sector_etf, dt)`); and ~6 are **already `None` in the trainer itself** (`llm_analysis`, `fmp_ipo_signals`, and the Pillar-4 `bls/ais/uspto` unless `altdata_bundle` is on) — so matching those is just passing `None`.
  - **Why it's P1 not P0:** #538 made the canary *safe* (absolute-skill gates: reject if v7≤0 / v8c<0.02 / no 1.05 margin — verified `REJECT` on the live degraded data). Nothing mis-promotes. The soak is **safe-but-not-validating** until this lands. **Blast radius is contained off the live path:** `ValueScorer.score`'s only caller is `score_round_for_challenger` (`tournament.py:864`) — the offline tournament/soak scorer — NOT the live trading path (that's `EquitiesPredictionModel.predict`, a separate assembler in `model.py`). So this also degrades **the whole EquityTournament's** equities scoring, but cannot regress live trading. (Also check `EquityBacktester(use_value_scorer=True)`.)
  - **Fix = a refactor, NOT an additive patch.** Features only match training if produced by the SAME code — a partial reimplementation inside `ValueScorer.score` would silently drift from the trainer's `_uw_pit_dict`/`_summarize_insider`/PIT-slicing and produce a *different* degraded vector that looks fixed but isn't. So: **extract** the trainer's per-(ticker, as_of) assembly out of `_build_feature_matrix` into a reusable `build_feature_row(store, ticker, as_of, *, spy_prices, macro, sector_etf, batch_maps…) -> dict`, then call it from **both** the trainer (must stay byte-identical — golden-test the matrix is unchanged) and `ValueScorer.score`. Same code ⇒ same features by construction.
  - **⚠ Cannot be implemented+validated locally — gmk-gated.** `lightgbm` is not installed on Mac (v7 is LambdaRank → can't even score v7 here), and local `data/equities` has only ~18 of ~38 groups (~85M vs gmk's ~272M full store + `training_panel.parquet`). **Acceptance test (v7 replay IC ≈ 0.139) requires gmk.** Refactoring a load-bearing training method that can't be executed in-session is high-risk; do it on gmk (or a gmk-data session) with the golden test as the guardrail. **This gates the design-panel "Design 2" fold-into-tournament.** Memory: `project_equities_v8c_soak_scorer_gap`.

- [x] **E1-OP-5 (P1) — price-lookback hypothesis → REFUTED by experiment 2026-06-01. There is NO remaining offline-IC bug; the "gap to 0.139" was a metric-comparison error.** Three gmk experiments (isolated `/tmp` worktree of current main, live tree untouched) settled it:
  1. **Lookback sweep** (`score_round_for_challenger` price back-edge 400d→550→750→1000→1500→full, v7, 8 OOS month-ends): mean Rank IC stayed **flat at ~+0.02** (400d +0.0225, best 550d +0.0270 within noise, 750d+ actually *lower*). Widening the lookback does nothing → **hypothesis refuted.**
  2. **In-sample vs live features** (same dates): scoring v7 on the exact `training_panel.parquet` feature values vs the live scorer's assembled features gave **identical IC** (+0.025 ≈ +0.026, n=125) → **#560 feature fidelity is correct; no feature bug remains.**
  3. **Trainer's own metric on its own target**: built the exact sector-neutral/vol-adjusted/percentile-rank target via `_build_feature_matrix` and called the trainer's own `cross_sectional.compute_rank_ic` → v7 scored **rank_ic +0.19** (same regime as its trained 0.139; higher = partly in-sample/different window). → **The ~0.02 replay was just a *raw-return* Spearman — a different, harder, unadjusted metric than the 0.139 sector-neutral/vol-adjusted rank_ic.** v7 is **healthy**.
  - **What remains is a P2 reporting-consistency item (E1-OP-5b below), NOT alpha/bug.** Memory `project_equities_v8c_soak_scorer_gap` has the experiment outputs + the lesson: *verify two IC numbers use the same metric definition before chasing a "gap" between them.*

- [x] **E1-OP-5b — SHIPPED: core metric switch in PR #567 (2026-06-01, `target_metric="adjusted"` default); mixed-scale residual closed in PR #818 (2026-06-09: `metric` provenance column, adjusted-only aggregation in soak monitor + canary, `ic_raw=` continuity in RoundResult.notes). Thresholds NOT re-baselined — `MIN_PROMOTE_IC` re-pin (~0.05 adjusted) is a 1.1 follow-up once ≥8 adjusted rounds exist.** ~~(P2) make the offline scorer's IC comparable to the 0.139 reference.~~ `score_round_for_challenger` (`src/sibyl/research/tournament.py`) computes a **raw 252d-return Spearman** (~0.02 for v7); the trainer + canary reference is the **sector-neutral + vol-adjusted percentile-rank** `rank_ic` (~0.139, via `cross_sectional.compute_rank_ic`). They're not comparable, so the soak/tournament number reads alarmingly low against the 0.139 baseline even when the model is fine. **Fix (correctness-of-reporting, not a bug):** have `score_round_for_challenger` reuse `cross_sectional.compute_rank_ic` against the same sector-neutral/vol-adjusted target transform the trainer builds, so the soak's reported IC is on the same scale as 0.139. **Caveat — re-baselines the soak/canary numbers:** the soak parquet history + #538's gate thresholds (`MIN_PROMOTE_IC=0.02`, ratio 1.05) were calibrated against the raw-return metric; switching the metric means re-checking those thresholds. Low priority — #538 gates on *absolute skill + relative margin*, both of which work on either metric; this is about making the dashboard/soak number legible, not about correctness of the promote decision. Memory: `project_equities_v8c_soak_scorer_gap`.

---

## Open — Session 2026-05-24 (web-orchestrated consolidation — 9 PRs)

Plan: `~/.claude/plans/system-reminder-you-re-running-in-stateful-diffie.md`. Branch: `claude/post-consolidation-sync-2026-05-24`. Triggered by operator-end-of-day prompt covering 12 distinct questions across infra, learning loop, OCaml/R/Bayesian, git/PR workflow, and long-horizon equity signal capture (the $MU lead-time thesis).

**Shipped this session (9 PRs):**
- [x] **Phase 1: PR #364** — `scripts/equities_v8c_pipeline_diagnose.py` + 14 tests. Read-only diagnostic for the post-PR-#361 pipeline state, six-branch classifier.
- [x] **Phase 5: PR #365** — `scripts/test_parallel_sessions.sh` + pytest wrapper. 10-case stress test against `_session-guard.sh` covering the 2026-05-14 branch-hijack bug class at 4× concurrent worktrees.
- [x] **Phase 4B: PR #366** — `src/sibyl/monitoring/memory_pressure.py` + systemd-user unit/timer + 5 MemoryMax=2G drop-ins. PSI + MemAvailable hysteresis. 27 tests.
- [x] **Phase 4A: PR #367** — `src/sibyl/learning/lessons_settlement_writeback.py` `SettlementSubscriber` writes lesson rows for every |pnl|>$5 settlement. 14 tests.
- [x] **Phase 2A: PR #368** — `src/sibyl/domains/equities/horizon_alignment.py` AlignmentState classifier (ALIGNED_LONG / ALIGNED_SHORT / LEAD_TIME_LONG / MOMENTUM_FADE / MIXED). 24 tests.
- [x] **Phase 2B: PR #369** — `src/sibyl/domains/equities/lead_time_signal.py` LLM > SEC text > supply-chain proxy fallback chain. Emits `llm_lead_time_weeks` + `llm_lead_time_x_capex_ratio`. Extractor count 323→325 / 479→481. 26 new + 4 updated tests.
- [x] **Phase 2C: PR #370** — `src/sibyl/trading/festina/long_horizon_override.py` modifies (not replaces) `verdict_from_score`. LEAD_TIME_LONG + ≥26w → promote; MOMENTUM_FADE + mean_rank<0.4 → demote. Off by default. 22 tests.
- [x] **Phase 3: PR #371** — `src/sibyl/learning/cross_domain_priors.py` declarative `PriorBridge` registry + named transforms (no eval) + 4-week soak policy. 3 bridges shipped, all disabled. 29 tests + runbook.
- [x] **Phase 6: PR #372** — this PR. Docs/Serena/MEMORY/SESSION_LOG/KEY_CLASSES sync.

**Operator follow-ups (gmk currently unreachable — queue for next SSH window):**
- [x] **CON-OP-1 (P1) — merge existing #361 + #352 + #362** in dependency order (361 first — closes 13-day silent flywheel failure). **CLOSED 2026-08-15 as SHIPPED — #361 and #352 MERGED (2026-05-24); #362 CLOSED unmerged as superseded — nothing left to merge. → WORKLOG 2026-05-18**
- [x] ~~**CON-OP-2 (P0) — #361 merged**~~, run `.venv/bin/python scripts/equities_v8c_pipeline_diagnose.py | tee /tmp/v8c_diag_2026-05-XX.json` on gmk, paste JSON back into a follow-up web session to branch from the diagnosed state. **Operator action on gmk.** **CLOSED 2026-08-15 as OBSOLETE — E1-OP-2 (FIXED 2026-05-31) retired the directional v8c fill pipeline `equities_v8c_pipeline_diagnose.py` targeted, and v8c was later demoted — the diagnose-then-branch flow has no target left. → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **CON-OP-3 (P2) — #366 merged**, `scripts/sync_user_units.sh && systemctl --user daemon-reload && systemctl --user enable --now sibyl-memory-pressure.timer`. Watch `/tmp/sibyl-memory-pressure.json` for 24h to decide whether 16 GiB /tmp + MemoryMax drop-ins close the OOM gap. **Operator action on gmk.** **CLOSED 2026-08-15 as SHIPPED — operator-verified 2026-08-15: `sibyl-memory-pressure.timer` is enabled user-scope on gmk (PR #366 unit). → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **CON-OP-4 (P2) — #367 merged**, single-line wire of `LessonsWritebackSubscriber()` into `bus.subscribe(...)` in `factory.py`. **CLOSED 2026-08-16 as SHIPPED — PR #1843 wired `LessonsWritebackSubscriber` into `factory.py` default-on/fail-soft (wiring failure logs WARNING), closing the built-#367-never-subscribed gap. → WORKLOG 2026-08-10**
- [x] ~~**CON-OP-5 (P3) — Phase 2A/B/C merged**~~, retrain equities (`uv run sibyl train equities`) to let the model see the new `llm_lead_time_weeks` feature. Then operator opts in to Festina override by setting `[festina] long_horizon_alignment_weight = 1.0` in `config.paper-equities.toml`. **Operator action.** **CLOSED 2026-08-15 as OBSOLETE — superseded by the 2026-05-24 'overlays off by default' consolidation — the long-horizon MU override is deliberately off and v7 is frozen at 97 features (`llm_lead_time_weeks` absent by policy). → WORKLOG 2026-08-10 (close-week pointer)**
- [x] ~~**CON-OP-6 (P3) — #371 merged**~~, decide first bridge to soak. Recommended: economics→equities rate_sensitive (lowest risk; equities v7 already neutral to FOMC posterior). Flip `enabled = true`, snapshot pre-flip metrics, 4-week soak, compare. **Operator decision.** **CLOSED 2026-08-15 as OBSOLETE — decision recorded by the same 2026-05-24 'overlays off by default' consolidation — cross_domain_priors' 3 bridges shipped disabled and stay off; no bridge was ever chosen for soak. → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **CON-OP-7 (P3) — nightly.yml wiring for #365**. App token couldn't push the workflow change. Operator adds a `parallel-session-stress` job manually (one-shot push direct to main). **Operator action.** **CLOSED 2026-08-15 as SHIPPED — `tests/unit/scripts/test_parallel_sessions_stress.py` wraps `scripts/test_parallel_sessions.sh` into PR CI — runs on every PR, stronger than the asked nightly job. → WORKLOG 2026-05-18**

---

## Open — Session 2026-05-23 (substrate-activation cascade — 4 tracks)

Plan: `~/.claude/plans/system-reminder-you-re-running-in-gentle-wirth.md` (Tracks 1-4: E1 v8c verdict + O1 Festina OCaml shadow + B1 DirichletStacker safe-flag + F11 sports/weather/economics backtester dispatch). Branch: `claude/plan-next-steps-8mwYJ`. Predecessors: 2026-05-19 backlog (per-area landscape), 2026-05-18 v17 fix plan.

**Shipped this session:**
- [x] **O1 (Track 2)** — Festina OCaml shadow mode + delta emitter. New `src/sibyl/trading/festina/ocaml_shadow.py` (pure helpers: `shadow_weights_from`, `compute_verdict_deltas`, `append_deltas_jsonl`), `scripts/festina_shadow_emit.py` (CLI orchestrator), systemd-unit branches on `FESTINA_OCAML_MODE=--shadow` to route OCaml artifacts to `data/festina_shadow/` + run the emitter. Runbook at `docs/runbooks/festina_ocaml_shadow_soak.md`. 17 unit tests.
- [x] **B1 (Track 3)** — DirichletStacker Brier-skill gate on top of safe-flag. New `src/sibyl/domains/crypto/stacker_gate.py` checks `CryptoTournament.compute_leaderboard` for v17 cohort members with `mean_ic > baseline + 0.0` AND `n_observations ≥ 30`; only then does `SIBYL_CRYPTO_STACKER_ENABLED=1` actually engage the stacker. Cache TTL 15min → auto-activates without operator restart when soak crosses threshold. `SIBYL_CRYPTO_STACKER_BYPASS_GATE` escape hatch. Runbook at `docs/runbooks/crypto_stacker_brier_gate.md`. 10 unit tests.
- [x] **E1 (Track 1) — diagnostic phase** — operator SSH investigation 2026-05-23 confirmed: canary timer fired on schedule 2026-05-21 12:00 UTC but service exited 127 (PATH issue under `bash -lc 'uv run ...'`). Decision doc never written. Fix shipped: `deploy/systemd/sibyl-equities-v8c-canary.service` switched to absolute `/home/sibyl/sibyl/.venv/bin/python` (matches every other Sibyl unit).

**Operator follow-ups (after this PR deploys to gmk):**

> **SUPERSEDED 2026-06-11:** E1-OP-1/2/3 below are the obsolete 2026-05-23 versions (the `n_fills=0` line of attack). They were closed by the consolidated **E1-OP-2 at line 133 (FIXED 2026-05-31)** — the directional v8c paper-daemon was retired and the soak rewritten to offline walk-forward Rank IC, so `n_fills` no longer applies. Boxes ticked to reflect closure; **O1-OP-1 below remains a live operator follow-up.**

- [x] **E1-OP-1 (P1) — BLOCKED on E1-OP-2** Manual rerun of canary decision deferred. Soak monitor has filed RECOMMENDED_DEMOTE 5 days running (2026-05-19 → 2026-05-23) but with `n_fills=0` for BOTH `equities_baseline` and `equities_v8c_shadow` variants — IC=0.0 because nothing scored, not because v8c lost. Running `scripts/equities_v8c_canary_decision.py run --force` now would record an early-stop DEMOTE on broken pipeline data. **Don't run until E1-OP-2 resolves.**

- [x] **E1-OP-2 (P0) — upstream fill→soak pipeline rot** Both variants show `n_fills=0` in `data/validation/equities_v8c_soak.parquet` through 2026-05-23. Soak monitor reads `RecommendationQueue.current_state().values()` filtered by `rec.strategy in {"equities_baseline", "equities_v8c_shadow"}` and `rec.status == "filled"` (see `scripts/equities_v8c_soak_monitor.py:204`). Either (a) the paper-equities-v8c-shadow daemon stopped producing fills, (b) the strategy tag drifted away from those two strings, or (c) the RecommendationQueue is empty entirely. **Diagnostic on gmk:** `(1) systemctl --user status sibyl-paper-equities-v8c.service` — is the shadow daemon alive? `(2) python -c "from sibyl.monitoring.recommendations import RecommendationQueue; q = RecommendationQueue(); recs = list(q.current_state().values()); print(f'total={len(recs)} filled={sum(1 for r in recs if r.status==\"filled\")} strategies={set(r.strategy for r in recs[-50:])}"` — what's in the queue? `(3) journalctl --user -u sibyl-paper-equities-v8c --since "7 days ago" | grep -iE "fill|filled|reject"` — are fills happening but not landing in the queue? Branch from there.

- [x] **E1-OP-3 (P2) — canary timer restart** After E1-OP-2 resolves, deploy the absolute-python-path fix from this PR (`scripts/sync_user_units.sh` per CLAUDE.md), then rerun the canary against fresh soak data: `ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/equities_v8c_canary_decision.py run --force | tee /tmp/v8c_canary_2026-05-XX.json'`. Auto-commits decision doc + jsonl row.

- [x] **O1-OP-1 (P1) — Festina OCaml shadow soak activation** After this PR deploys: `ssh gmk; sudo sed -i 's/^FESTINA_OCAML_MODE=.*/FESTINA_OCAML_MODE=--shadow/' /etc/sibyl/env; sudo systemctl restart sibyl-festina-ocaml-scoring.service`. Watch `data/festina_shadow/conviction_deltas.jsonl` accumulate for 2 weeks. After 14+ daily cycles, decide bump-weights vs demote vs restage-smaller per `docs/runbooks/festina_ocaml_shadow_soak.md` §Step 3. **CLOSED 2026-08-15 as SHIPPED — the soak ran and the decision was made — the DEFAULT_WEIGHTS comment in `src/sibyl/trading/festina/__init__.py` records the 2026-05-28 promotion of vol_term/vrp/stress_headroom from 0.0 to 0.05/0.05/0.10. → WORKLOG 2026-05-25**

- [x] ~~**B1-OP-1 (P1) — DirichletStacker safe-flag activation**~~ After this PR deploys + v17 cohort accumulates ≥30 settlements per arch: `ssh gmk; echo 'SIBYL_CRYPTO_STACKER_ENABLED=1' | sudo tee -a /etc/sibyl/env; sudo systemctl --user restart sibyl-paper-crypto.service`. Inspect `journalctl --user -u sibyl-paper-crypto.service | grep stacker` for activation/skip decisions. Soak vs disabled baseline 2 weeks per `docs/runbooks/crypto_stacker_brier_gate.md` §Step 3. **CLOSED 2026-08-15 as OBSOLETE — the gate premise (v17 cohort accumulating ≥30 settlements) is gone — cohort retired via `scripts/retire_crypto_v17_cohort.py` (v18 density swap #1422); DirichletStacker stays disabled with the threshold restated as ≥5 diverse DL experts (CLAUDE.md). → WORKLOG 2026-08-10 (close-week pointer)**

- [x] **F11 (Track 4) remaining domains** — closed via PR #325 (registry-lift dispatch for sports/weather/economics) + PR #340 (NFL backtester). All 7 domains now have a working dispatch path.

---

## Open — Session 2026-05-22 (dashboard 5th-pass audit)

Plan: `/root/.claude/plans/system-reminder-you-re-running-in-velvet-charm.md`. Branch: `claude/dashboard-audit-rtyYK`. Predecessors: 4 prior audits (2026-05-02, -05-13, -05-14, -05-21). Findings: `docs/audits/2026-05-22/00-summary.md`.

**New findings (all shipped in this PR)**:
- [x] **AU-22-1 (P1)** 2 new XSS sinks discovered + fixed: `live.html:190 ${data.last_error}`, `sports.html:926 ${op.event_type}`. Both server-controlled data into `innerHTML` without escape — same bug class AU-2 (PR #302) targeted but missed because PR #302's search was name-bound (`${err}/${msg}` only).
- [x] **AU-22-2 (STRUCTURAL)** Linter shipped: `scripts/check_innerhtml_escapes.py` + CI hook in `.github/workflows/test.yml` + baseline at `scripts/check_innerhtml_escapes.baseline.txt` (18 grandfathered safe-by-construction sinks) + 23 unit tests in `tests/unit/scripts/test_check_innerhtml_escapes.py`. Structural answer to the 5th recurrence of write-path-only-fix anti-pattern.
- [x] **AU-22-3 (P2)** Visual-audit registry drift closed. `dashboard_visual_audit.py::DEFAULT_PAGES` was 12 pages; filesystem has 17 (paper-soak, paper-trading, prs, sports, tomorrow were silently unaudited by hourly Telegram alerter). Now filesystem-derived + 2 regression-guard unit tests.
- [x] **AU-22-4 (P1)** Tier 3 plan targets fixed: `portal.js:77 ${page}` (hash-controlled), `portal_popout.js:295 ${item.url}` (iframe src, now https-scheme-validated), `sports.html:1111 humanStatus(...)`.

**Operator follow-ups (after this PR deploys to gmk)**:
- [x] **AU-22-OP-1** Baseline refreshed on gmk at `data/dashboard-audit/20260522T193906Z/` (symlinked as `baseline`). The spec hit two blockers worth noting: (1) unit is **system-scope** (`/etc/systemd/system/sibyl-dashboard-audit-hourly.service`), not `--user` as the spec said; (2) the runner script crashed with `HOME: unbound variable` because systemd doesn't propagate HOME to system-scope services run as root and `set -u` aborts — fix shipped on this PR (`scripts/dashboard_audit_runner.sh` adds `: "${HOME:=/home/sibyl}"`). The unit has been failing every hour since PR #70918794 landed; no audit cycle had ever produced output. Workaround for this refresh: `sudo -u sibyl HOME=/home/sibyl bash …/dashboard_audit_runner.sh`. **Only 12 PNGs landed**, not 17, because gmk's main is pre-AU-22-3 (`DEFAULT_PAGES` still hardcoded at 12). Next hourly run after this PR merges + gmk pulls main will pick up the 5 new pages (paper-soak, paper-trading, prs, sports, tomorrow). Audit run found 1 page-level failure on `live.html` (worklist + stat strip + FILLS tape selectors missing) — separate finding, not an OP-1 blocker.
- [x] **AU-22-OP-2** Enabled in TOMLs under `[trader]` — not `[risk]` as the audit doc + `factory.py:2254` comment claim. `reconciliation_auto_fix` lives on `TraderConfig` (`schema.py:765`); `live_trader.py:1531` reads it from `self._config` which is the trader config. A `[risk]` key would have been silently dropped. gmk restart still operator-side: `systemctl --user restart sibyl-paper-crypto.service sibyl-paper-nhl.service` after this PR lands. Stale doc comments tracked as a separate cleanup.
- [x] **AU-22-OP-3** Stanza pasted into `.github/workflows/test.yml` between `Test-time API drift lint` and `Pane → FastAPI route drift lint`. Linter exits 0 against the audit branch (`18 in-scope sink(s), all grandfathered (18 baseline entries)`).

---

## Closed — Session 2026-05-21 (dashboard 4th-pass audit)

Plan: `.serena/memories/plans/2026-05-21_dashboard-audit-bootstrap.md`. Worktree: `claude/dashboard-audit-2026-05-21`. Predecessors: 2026-05-02 (8-WS), 2026-05-13 (postmortem), 2026-05-14/15 (3rd pass, 9-PR cascade). Findings: `docs/audits/2026-05-21/00-summary.md`. **All AU-1…5 shipped + verified by 2026-05-22 5th-pass audit. AU-FOLLOWUP-1/4 carry forward.**

**Items closed by 5th-pass code verification**:
- [x] **AU-1 (P0)** Reconciliation re-trip loop unfixed for `reconciliation_escalation`. paper-crypto consecutive=14, paper-nhl consecutive=7 today; PR #123 fixed *halt-panel surfacing* but counter never resets after kill switch trips. **5th occurrence** of write-path-only-fix-claimed-as-feature-complete pattern. Verified closed via PR #300 — post-trip log downgrade + alert suppression at `live_trader.py:1603-1629`. Runtime self-heal still requires operator AU-22-OP-2 (auto_fix opt-in).
- [x] **AU-2 (P1)** Fleet-wide `${err}` XSS sweep — 20 unescaped innerHTML interpolations across 11 pages (live.html ×9, architect.html ×4, audit/models/settings/strategies/festina/markets.html ×1 each). PR #141 only protected `StatCard.render`. Mechanical PR + small linter that fails new `${...}` inside `innerHTML`. Verified closed via PR #302 (`${err}/${msg}` sweep) + 5th-pass AU-22-2 (linter shipped, structural).
- [x] **AU-3 (P1)** `trace_id` missing on `reconciliation_escalation` trips (null on crypto/nhl halts today, populated on MLB `daily_loss`). Match daily_loss path's handling. Verified closed via PR #300 — `recon_trace_id` bound to structlog contextvars at `live_trader.py:1583-1586` before `ks._trigger()`.
- [x] **AU-4 (P2)** — shipped via PR #318. `LiveTrader._run_cycle_signals` + `_process_cycle_signal` close the cycle-driven wiring gap. Duck-typed on `hasattr(strategy, "generate_signals")` so only TSMOMStrategy lights up; per-tick strategies unchanged. ⚠️ Activates paper-IBKR order flow for the first time — operator should watch the first poll cycle. Expected based on current returns: 2 signals (MES LONG, VX SHORT).
- [x] **AU-5 (P3)** TODOS.md bookkeeping sync — done in PR #299.
- [x] **AU-FOLLOWUP-1 (P0)** — full chain shipped: PR #310 (per-discrepancy detail logging) + PR #313 (auto_fix for missing-position adoption) + PR #314 (paper-client startup sync). After deploy + `[risk] reconciliation_auto_fix = true` in paper-crypto.toml / paper-nhl.toml, the re-trip chain self-heals on the next cycle. Diagnostic visible via `journalctl --user -u sibyl-paper-crypto.service | grep "discrepancy"`.
- [x] **AU-FOLLOWUP-2 (P2)** — shipped via PR #313. `PnLTracker.adopt_position()` + `Reconciler(position_adopter=...)` + factory wiring. "Missing position" case auto-adopts; phantom + quantity-mismatch intentionally skipped. To enable on gmk: set `[risk] reconciliation_auto_fix = true` in paper_crypto.toml + paper_nhl.toml + restart. With this + PR #310 deployed, AU-FOLLOWUP-1 self-heals on next cycle. Balance auto-fix + phantom auto-fix tracked separately as AU-FOLLOWUP-2.A / 2.B if/when needed.
- [x] **AU-FOLLOWUP-3 (P3 architectural)** — shipped via PR #314. Public `PaperMarketClient.sync_positions_from_local()` method + factory refactor from private-member access. Also fixed config drift: `configs/paper_crypto.toml` checkpoint_path was `paper_state.json`, now matches gmk reality `paper_crypto_state.json`. Note: this only addresses startup-divergence; full `PaperMarketClient` state-file persistence remains a future architectural option if runtime fill-callback divergence recurs after PR #313 deploys.
- [x] **AU-FOLLOWUP-4 (P2)** — shipped via PR #360 (`fix(live-trader): mirror settle_contract on paper client`). Settlement path now updates both sides; the async-timing divergence path is closed.

**Verified HOLDS — closed by audit (no fix needed)**:
- [x] **T1-3** OpenAPI drift gate (PR #140) — `--strict-added` in CI, zero accumulated drift → **shipped + healthy**.
- [x] **T1-4** C4 30-day soak counter (PR #123) — 0 `kill_switch_trip` events on gmk since 2026-05-16, day 5/30 → **shipped + healthy**.
- [x] **T1-5** 9-event-type AuditTrail wiring — 3/9 active in current production volume (paper traders halted = no orders/fills/halts/overrides to log); wiring intact at all 9 sites → **shipped, low organic volume**.
- [x] **T2-1.9** P2-9 IBKR auto-restart on red transition — shipped in `monitoring/ibkr_connectivity.py:421`.
- [x] **T2-1.11** P2-11 claude binary smoke-test — shipped via PR #287 (post-boot-sanity).
- [x] **T2-1.12** P2-12 `scripts/outage_snapshot.sh` — shipped.
- [x] **T2-1.13** P2-13 `scripts/zombie_check.sh` + timer — shipped.
- [x] **T2-2** Festina sources freshness — all 10 sources writing within cadence; producers #267/#268/#269 working; UW scoring recovered from 28d to ≤16h.
- [x] **T3-1** `scripts/check_observability_pairs.py` — shipped + wired in `test.yml`.
- [x] **T3-2** `scripts/check_test_api_drift.py` — shipped (CI wiring TBC).
- [x] **T4-1** `paper_soak_progress` panel — shipped (`portal/pages/paper-soak.html` + `monitoring/paper_soak.py`).
- [x] **T4-2** Cicd cross-ref — disjoint scope, no collision with parallel `enumerated-puffin` plan.

**Still open from postmortem P2 / minor**:
- [x] **T2-1.10** P2-10 env-readable — verified shipped: `scripts/post_boot_sanity.sh` Check 2 invokes `scripts/check_env_files_readable.sh` (both present); `sibyl-post-boot-sanity.service` runs the oneshot at boot covering env-perm + env-readable + 4 other invariants.
- [x] **T2-1.14** P2-14 paper-trader pwd validation — shipped via PR #352. All 30 paper-trader services now have the ExecStartPre pwd guard; parametrized lint enforces 100% coverage.
- [x] **AU-6 (cosmetic)** Bogus `Timezone=` key warning — shipped via PR #306. Affected 32 timers (not just festina-uw-scoring); dropped line in all of them since gmk system TZ (ET) already matches the unit Descriptions.
- [x] **AU-7 (data hygiene)** `data/README.md` disambiguation of `audit_trail.jsonl` (autopilot canary) vs `audit/trading_audit.jsonl` (trading AuditTrail) — shipped via PR #306.

---

## Open — 2026-05-20 PM (F11 — per-domain backtester dispatch for F4)

F4 (`candidate-backtest.yml` workflow, PRs #229) shipped the substrate but its `_run_walk_forward` invocation only works cleanly for domains whose data layout matches the generic `WalkForwardLiveBacktester` (basically: crypto, with caveats). Verified live on gmk 2026-05-20:

- **equities** — `data/equities/` has 13,896 parquet files but they're fundamentals (cash_flow/dark_pool/etc.), not OHLC. `_load_equities_data` walks them, finds no `close/price/ticker` columns, returns empty → `{sharpe: 0.0, hit_rate: 0.0}` baseline.
- **crypto** — `RuntimeError: RiskManager refusing to start: layer(s) ['enforce_cvar_gate', 'enforce_feature_health'] disabled in config but SIBYL_RISK_OVERRIDE env var not set`. Needs the freeze script to set the override.
- **nfl / mlb / nhl** — no `data/<domain>/` parquet at all. Data lives in postgres. `_load_<domain>_data` doesn't exist; backtester returns empty.
- **weather** — same as sports, postgres-backed.
- **economics** — wasn't reached but presumably the same class.

PR #232 added a guard to `freeze_baseline.py` so it refuses to write all-zero baselines (a zero baseline is worse than no baseline — every candidate would trivially look like a win). Until F11 lands, the CI workflow correctly reports `NO_BASELINE` verdicts for every candidate.

**F11 scope** — per-domain backtester dispatch:
- [x] **Equities** — shipped via PR #338. `_run_walk_forward` dispatches `domain=equities` to `EquityBacktester` with field mapping (sharpe ← sharpe_ratio, hit_rate ← hit_rate, ic ← information_ratio). Optional follow-up: compute true Spearman rank IC inside the backtest loop (~50 LOC) if operator wants strict rank-IC parity over the IR proxy.
- [x] **Crypto** — shipped via PR #337. `freeze_baseline.py` + `ci_backtest_candidate.py` now `os.environ.setdefault("SIBYL_RISK_OVERRIDE", ...)` before the autopilot import, distinct tokens (`baseline_freeze` / `candidate_backtest`) per script for audit-trail attribution.
- [x] **Sports — NFL** — shipped via PR #340. NFL dispatches to `NFLBacktester(db, model_dir).run(train_start=2022)`; metric mapping: `hit_rate ← win_accuracy`, `ic ← Brier skill score (1 - brier/0.25)`. No `sharpe` (NFL backtester doesn't track portfolio PnL); 2-of-3 wins → 2-of-2 wins for promotion gate.
- [x] **Sports — MLB/NHL** — shipped via PR #325 (registry-lift dispatch). Architecturally cleaner than fresh walk-forward: lifts (spread_mae, total_mae, win_accuracy, win_brier, win_auc) directly from `models/registry.json`.
- [x] **Weather** — shipped via PR #325 (registry-lift dispatch).
- [x] **Economics** — shipped via PR #325 (registry-lift dispatch).

Each domain branch goes in a dispatch table in `freeze_baseline.py` + the matching path in `ci_backtest_candidate.py::_run_candidate_backtest` (replace the single `_run_walk_forward` call). Metric shapes vary, so `promotion_gate.decide` must handle each (it currently expects ic/sharpe/hit_rate — check that it's resilient to different keys or add a normalizer).

Estimated effort: ~1 day per domain, sequenced. Crypto first (closest to working), equities second (CLI exists), then sports as one batch (shared backtester pattern), then weather + economics.

Until F11 ships: F4 is **functionally inert** for production candidates — workflow runs, comments verdicts, but every verdict is `NO_BASELINE` because the freeze step refuses to write zeros.

### 2026-06-04 — autopilot `retrain_loop` real backtesters (NHL/MLB/economics)

The CI freeze path (`freeze_baseline.py`) above closed sports/weather/economics via *registry-lift* (reading cached metrics). The **autopilot flywheel** (`retrain_loop._run_walk_forward`) was separate and still routed `nhl`/`mlb`/`weather`/`economics` to a NO_BASELINE warning. Now upgraded to **real walk-forward backtesters**:

- [x] **NHL** — `_run_nhl_walk_forward` → `sibyl.domains.nhl.backtest.NHLBacktester` (postgres `nhl_games`, per-fold `NHLModelTrainer`, moneyline `predict_full`). Win-prob only (no persisted odds) → `hit_rate` + Brier-skill `ic`.
- [x] **MLB** — `_run_mlb_walk_forward` → `sibyl.domains.mlb.backtest.MLBBacktester` (postgres `mlb_games`, `status='Final'`, `win` contract). Same win-prob metric shape.
- [x] **Economics** — `_run_economics_walk_forward` → `EconomicsBacktester` over FOMC/CPI/GDP/payrolls event history; `hit_rate ← accuracy`, `ic ← Brier skill`.
- [ ] **Weather** — still NO_BASELINE in the autopilot (GFS-ensemble, not a games table). Remaining F11 sub-item.

Shared win-prob result types live in `sibyl.backtesting.winprob` (`WinProbReport`/`winprob_metrics`, duck-typed so NFL reports reuse the same mapper). All three runners are fail-soft (return `{}` → NO_BASELINE on any error, never crash the loop). Backtesters score win-probability only because the NHL/MLB schemas persist no closing-line/odds data and `predict_full` returns a collapsed `probability`.

---

## Open — Session 2026-05-18 (post-v17-merge audit)

Source: `.serena/memories/plans/2026-05-18_v17-stack-comprehensive-fix-plan.md`. Issues surfaced when the v17 cohort training run died at OOM after 7 hours and the post-mortem audit found 20 items across 9 phases. Phases A-F + E shipped; H tracking what's left or worth highlighting going forward.

- [x] **[51] Cohort-training OOM hardening** — 2026-05-19 v17 cohort training peaked at 54 GB + 37 GB swap and was killed by systemd at the 30 GB MemoryMax cap on the retry. Root cause: `872k samples × 24-lookback × 214 features × float32 ≈ 17.9 GB` for the input tensor alone. **2026-05-21 verified `--max-samples` flag already shipped** (`scripts/train_crypto_v17_cohort.py:291, 349, 360` — trims newest-N rows pre-fit so capped re-runs don't need `--asset/--strike-pct/--expiry-days` workarounds). Per-arch transient `MemoryMax=30G` via `systemd-run --user --unit=v17-train-<arch>.service` is the documented operator pattern in `docs/runbooks/v17_cohort_deploy.md` Step 3.
- [x] **[A1] TOCTOU race in `_generate_samples_duckdb`** — fixed PR #201. BTC sample-gen took 3h, ETH parquet grew mid-run, DuckDB returned idx > len(cached prices) → IndexError. Fix: per-asset re-load right before DuckDB query in `sibyl/domains/crypto/training/sample_generation.py`.
- [x] **[B3 / B4 / B5] Autopilot lifecycle 3-gap fix** — shipped PR #214. (B3) crypto retrain `scripts/retrain_crypto_on_freshness.sh` now stage+commit+push as `sibyl-bot` after a successful retrain (mirrors equities Stage 4). (B4) `scripts/cleanup_models.py` enforces `models/CLEANUP_POLICY.md` retention via `sibyl-cleanup-models.timer` (daily 04:00 UTC). (B5) `.gitignore` excludes `models/crypto_2026*` + `models/equities_v9_2026*` autopilot intermediates.
- [x] **[C6 / C7] OCaml IPC schema_versions `instrument` field + systemd `StartLimitIntervalSec` placement** — shipped PR #213.
- [x] **[D8 / D9] economics retrain stash extraction + drop** — shipped (commit on main).
- [x] **[E10 / E11 / E12] Cohort 3c enhancements** — shipped PR #223. E10 wires `data_store` into `CohortShadowDaemon._extract_features` for full extractor parity. E11 adds the `crypto_v16b_baseline` ChallengerSpec so the leaderboard auto-answers "does cohort beat production?". E12 adds per-arch beta calibration: `train_and_register` now 80/20-splits, fits `BetaCalibrator` on the held-out tail, and `SingleExpertPredictor` applies `transform()` after `predict_single`.
- [x] **[F13 / F14] CI flake hardening** — shipped PR #217. F13 forces home_win class balance in `_setup_synthetic_training` (the missed sibling helper from PR 3 audit 2026-05-16). F14 relocates `OPAMTMP` + `TMPDIR` to `/home/sibyl/opam-tmp-${runner.name}` so concurrent opam fetches don't blow the 2.7 GB tmpfs.

---

## Open — Session 2026-05-20 (Festina verify pipeline + substrate inventory)

Today's verify-pipeline rebuild surfaced six concrete substrate items worth tracking. PRs shipped today (#220 + #221 + #222) closed the verify-pipeline-itself fixes (writer User=sibyl, journal-group reads, elevated mkdir, Check 3 artifact-mtime fallback). The items below are real production substrate gaps the verify pipeline now reliably surfaces:

- [x] **Persistent systemd journals on gmk** — gmk was running journald in volatile mode (`/run/log/journal/`, no `/var/log/journal/`). Past-boot entries were getting cleared, breaking `journalctl -u <unit>` for any historical lookup. Manually applied 2026-05-20; deploy-tracked via `deploy/tmpfiles.d/sibyl-journal.conf`.
- [x] **train_nfl.R SQL bugs** — verified shipped 2026-05-21. `train_nfl.R:106` filter is `>= 2010`; `train_nfl.R:93-94` PARTITION is `(g.home_team, g.season)`. Re-retrain on broader window follows on next Bayesian retrain cycle.
- [x] **Mirror `--decay-half-life` arg into `train_mlb.R` + `train_nhl.R`** — verified shipped 2026-05-21. `train_mlb.R:60` default 3.0y, `train_nhl.R:42` default 2.0y, both parse `--decay-half-life` correctly.
- [x] **Ship producers for `accumulation` / `analyst` / `fundamentals` festina sources** — three keys in `DEFAULT_WEIGHTS` totaling 0.44 weight have no data/festina/*.json on gmk because no scoring CLI exists yet. **2026-05-21 reaudit**: the runtime composite already redistributes missing-source weight gracefully via `missing_source_policy="redistribute"` (see `src/sibyl/trading/festina/__init__.py:391-405`); math is correct without producers. Lower-priority follow-up: ship the producers to actually USE the declared weight, OR drop weights to 0.0 if no producer is planned. Not blocking. **CLOSED 2026-08-15 as SHIPPED — `scripts/score_accumulation.py` + `score_analyst.py` + `score_fundamentals.py` exist and write `data/festina/*.json`; the declared weights are actively used (0.16/0.10/0.09). → WORKLOG 2026-05-18**
- [x] **Diagnose `sibyl-festina-uw-scoring` timer drift** — 2026-05-21 investigation: files are NOT actually stale; the TODO was written stale itself. `data/festina/{dark_pool,insider,options_flow}.json` last written 2026-05-20 21:12-21:20 (timer fires daily at 21:00 ET). However the timer unit had an invalid `Timezone=America/Chicago` directive (systemd timer units don't support that key — silently ignored, generating warnings on every daemon-reload). Removed in this PR; firing schedule unchanged.
- [x] ~~**ibkr_reconciler_zero_rows**~~ — sibyl-paper-futures.service process alive but only emits hourly reconciliations CLEAN; no scan/signal/edge activity in 17+ hours. **2026-05-21 partial-diagnosis (Mac-side):** this matches the *documented* Phase-1 "boot-smoke mode" in `configs/paper_futures.toml` — `series_source = "parquet"` reads `data/futures/<ROOT>_continuous.parquet`; when the parquet is missing, `parquet_series_fetcher` returns None and TSMOM correctly emits no signal. So "zero rows" is symptomatic, not necessarily a bug. **Operator diagnostic on gmk (4 commands):** `(1) systemctl status sibyl-futures-continuous.timer` — is the daily builder enabled and firing at 22:00 UTC? `(2) ls -la /home/sibyl/sibyl/data/futures/*.parquet` — do the 13-root parquet files actually exist with recent mtimes? `(3) journalctl -u sibyl-futures-continuous.service --since yesterday` — did the most recent run succeed? `(4) journalctl --user -u sibyl-paper-futures.service --since "6 hours ago" | grep -iE "tsmom|signal|parquet|series_source"` — does the trader log "TSMOM: no signal" (= parquet OK, no momentum) vs "parquet not found" (= builder broken) vs silent (= warmup not even reached)? Branch from there: if (1) disabled → enable; if (2) missing → run builder oneshot; if (3) failing → fix the build script; if (4) silent → instrumentation gap inside TSMOM. **Not a Mac code fix.** **CLOSED 2026-08-15 as OBSOLETE — the Phase-1 boot-smoke/parquet-stub era it diagnosed is gone — real MOP TSMOM shipped (`src/sibyl/trading/futures/mop_signal.py` + `tsmom_strategy.py`) and futures_tsmom_mop is an active measured sleeve in `configs/strategy_manifest.toml`. → WORKLOG 2026-08-10 (close-week pointer)**

---
## Closed — 2026-05-21 unit-drift cleanup session

5 PRs landed in one session, closing the entire user-vs-system-scope unit-drift gap on gmk:

- [x] **PR #307** — γ-2 chat_actions ALERT routing + `scripts/audit_unit_drift.py` audit script + `docs/runbooks/unit-drift-cleanup.md` operator runbook. 50/50 webhook tests; migration 021 adds ALERT to chat_actions.kind CHECK.
- [x] **PR #308** — TODOS reconciliation: ibkr_reconciler diagnostic + cohort --max-samples verified shipped.
- [x] **PR #312** — paper-mlb removal + 10 user-scope canonicalizations + 4 Restart=on-failure→always fixes (closes 8-day postmortem 2026-05-13 §C3 gap on the user-scope copies) + 3 inherited main-branch regressions surfaced by the broader CI surface (migration-021 SAFETY annotation, M5 `str(exc)` portal leak, OpenAPI drift on `/health/freshness`) + `render_deselect_ignores.sh` PyYAML-free rewrite (was silently no-op'ing in CI for weeks).
- [x] **PR #317** — 8 stale `deploy/systemd/` repo files removed (post-canonicalization).
- [x] **PR #324** — `test_systemd_units_exist` updated for the user-scope move.
- [x] **PR #328** — `sibyl-festina-execute.timer` moved to user-scope (closes the last cross-scope dangle PR #317 exposed).

**gmk operational delta:** 25 services literally running twice → 0; check_unit_drift.sh drift_count 49 → 0; 38 dormant orphans removed; 9 stale system-scope files cleared.

---
## Open — 2026-05-19 backlog (next areas of improvement)

Source: `~/.claude/plans/check-our-recent-git-humming-mitten.md` (per-area landscape + Tier-4 acceleration pass after operator pushback "these deferred items are the most intellectually exciting, why aren't they prioritized?"). Five next-five items below; rest captured for the next planning round.

**Tier 1 — pull forward this week:**
- [x] ~~**[E1] v8c soak verdict + v9 promotion decision**~~ (calendar-forced — soak ends 2026-05-21). Run `uv run sibyl model show equities_v8c` after soak; apply full 6-metric ADR-002 §5 gate (IC, IR, hit, corr-vs-v7, DSR, PBO). Same call applies to `v9_20260428` (IC=0.151) and `v9_20260430` (IC=0.173) candidates. Promote-to-shadow_production or retire. **CLOSED 2026-08-15 as OBSOLETE — v8c was demoted (shadow is now equities_v8_use_meta_features) and the v9 candidate ICs (0.151/0.173) were invalidated by the ADR-028 per-ticker-phase basis correction — re-scoring on the corrected basis, not this verdict, is what remains. → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **[O1] W2 — OCaml→Festina shadow activation** (~2 days, pure wire-flip). Set `FESTINA_OCAML_MODE=--shadow` in `/etc/sibyl/env` on gmk, add shadow branch to `sibyl-festina-ocaml-scoring.service` (log conviction deltas without composite mutation), soak 2 weeks → bump `vol_term=0.10 / vrp=0.05 / stress_headroom=0.05` from 0.0. Files: `deploy/systemd/sibyl-festina-ocaml-scoring.service:29–36`, `src/sibyl/cli/score_ocaml.py`, `src/sibyl/trading/festina/__init__.py:82–84`. **CLOSED 2026-08-15 as SHIPPED — shadow activation + weight bump both done — DEFAULT_WEIGHTS records the 2026-05-28 promotion to 0.05/0.05/0.10 after the runbook soak (`src/sibyl/trading/festina/__init__.py`). → WORKLOG 2026-05-25**
- [x] ~~**[F1] Festina substrate gaps (2026-05-18 W2-prereq follow-through)**~~ — (a) install `sibyl-festina-backfill.{service,timer}` on gmk (unit exists in repo, not symlinked); (b) investigate why `sibyl-festina-uw-scoring.service` hasn't fired since 2026-04-22 (`dark_pool.json`/`insider.json`/`options_flow.json` are 27+ days stale, FileBackedSource reads without freshness gate); (c) decide drop-to-0.0 vs ship producers for `accumulation` (0.20), `analyst` (0.13), `fundamentals` (0.11). **CLOSED 2026-08-15 as OBSOLETE — all three sub-items resolved elsewhere — (b) uw-scoring staleness refuted 2026-05-21 (files fresh, bogus Timezone= removed), (c) producers shipped (`scripts/score_*.py`), (a) is the standalone install-sibyl-festina-backfill item below. → WORKLOG 2026-08-10 (close-week pointer)**

**Tier 4 acceleration — promoted (operator-requested, was W8 deferred):**
- [x] **[B1] Re-enable DirichletStacker behind safe-flag, gated on v17 Brier-skill** — shipped via PR #342 (`SIBYL_CRYPTO_STACKER_ENABLED` safe-flag) + Brier-skill gate via `src/sibyl/domains/crypto/stacker_gate.py`. Auto-engages when v17 cohort accumulates ≥30 settlements with `mean_ic > baseline`. Operator follow-up: B1-OP-1 enables the env var on gmk.
- [x] **[O3] vrp proxy → realized-variance calculation** — shipped via PR #336 (realized-variance writer) + PR #341 (true-VRP path) + PR #357 (Bates jump-diffusion stress headroom). Replaces mean-fit-residual proxy with log-return-squared rolling computation.

**Tier 2 — next 2–4 weeks (captured for next planning round):**
- [ ] **[S1] W5.1 — NFL cohort training + first leaderboard** — **substrate shipped via PR #187/#189**; remaining: operator runs `scripts/seed_nfl_cohort.py` + 5-arch training on gmk per `docs/runbooks/v17_cohort_deploy.md`. ~30 settlements per cohort member before first leaderboard review.
- [x] **[S4] Add Bayesian as 6th cohort member for NFL/MLB/NHL** — **already shipped**. All three sport cohort seed scripts (`scripts/seed_{nfl,mlb,nhl}_cohort.py`) include the Bayesian member as a ChallengerSpec entry with `model_id_filter` wired for per-challenger inference. 13th bookkeeping-drift case this session.
- [x] **[O2] W6 — covered_call shadow soak** — **shipped** via PR #295 (`SIBYL_ADR002_SHADOW` flag in `ocaml/bin/main.ml`) + PR #301 (Restart=always per postmortem §C3). `deploy/systemd/sibyl-dx-paper-covered-call.service` exists. 4-week soak clock can be started by operator flipping the env flag.
- [ ] **[E2] Equities multi-horizon shadow** (~2 weeks). Operator picks horizon: monthly (21d), quarterly (63d), or weekly (5d). Train v8-family sibling, register as `candidate`, run 4-week paper soak. Opens new alpha dimension — no live model at 30d+ other than 252d.
- [ ] **[S2] W5.2 — MLB cohort harness** — **R-ingestion port migration shipped via PR #113**; remaining: operator trains 5-arch cohort on gmk per runbook. Sequential to S1.
- [ ] **[S3] W5.3 — NHL cohort harness** (~3 weeks). Sequential to W5.2.
- [x] **[W7] OpenClaw step-up** — **fully shipped**: W7.1 (stale-halt scrubber) via PR #271 + #275 fix; W7.2 (auto-route LOW-severity drift tickets) via PR #335 with three-band PSI routing (LOW priority=2, MEDIUM priority=4, HIGH priority=7) — uses existing ResearchQueue priority mechanism so LOW queues behind HIGH without an explicit operator gate.

**Tier 3 — backlog (substrate exists, needs research direction):**
- [x] **[L1] Lessons consult layer** — **fully shipped**: PR #329 (kill-switch consult + `/api/portal/lessons/lookup` endpoint) + PR #333 (FlashCrashDetector consult on CRITICAL transition with two-topic dedupe + log-spam-on-persistence guard mirroring PR #300). Phase 2 RAG embedding deferred until volume justifies.
- [ ] **[FU2] OCaml ES vol surface — repoint `live_surface.ml` at CME chain via IBKR feed** (~2-3 weeks). Tier-4 promotion: OCaml engine already prices SVI/SABR/Heston for crypto — repurpose, don't rebuild. Add `es_iv_surface.json` writer to `sibyl-dx-festina-writer.timer`. `PortfolioOrchestrator` consumes to bias `futures_share` when ES surface implies stress.
- [x] **[O4] stress_headroom → Bates jump-diffusion tail simulator** — **shipped on `claude/bates-writer-2026-05-22`**. Phase 1: `scripts/realized_tail_service.py` + `bridge.read_realized_tail` + `sibyl-realized-tail-writer.{service,timer}` (21:45 ET daily, before festina-writer at 22:15). Phase 2: `ocaml/lib/pricing/bates.ml` (CF composed from `Heston.char_fn` × Merton jump CF, Lewis/GL pricer). Phase 3: two-stage Nelder-Mead calibration (Heston warm-start → 8-dim) + Andersen full-truncation Euler-Milstein MC tail simulator (10k paths, 1-day horizon, Poisson jumps via Knuth). Phase 4: 3-path `stress_headroom_score_of_surface` (Bates → Bates partial → SVI-wing proxy) gated by `--enable-bates` CLI flag. Tests: 19 in `test_bates.ml` + 6 new in `test_festina_writer.ml`. Full Heston tail simulator still deferred to v1.2. **PROMOTED TO PRODUCTION 2026-05-25** via `claude/bates-promote-2026-05-25` after 2 nights of 98% sign-agreement shadow soak (2026-05-24: 285/292, MAD 0.1365; 2026-05-25: 287/292, MAD 0.1133). Original 7-day soak compressed because the data was unambiguous — sign-disagreements were concentrated in cases where the SVI wing proxy was demonstrably wrong (over-bearish on skewed surfaces like WM/NFLX/BA). `sibyl-festina-bates-shadow.timer` disabled at promotion.
- [ ] **[EC1] Economics — commodities coverage** — **FRED-series substrate shipped via PR #345** (Brent + gold + grains added to MACRO_SERIES + ECONOMICS_FRED_SERIES). **Still operator-blocked**: KX-prefix contract clarification + Bayesian contract templates + settler decoding rules per commodity.
- [x] **[FU1] Futures Phase 2 — real TSMOM** (~3 weeks). Moskowitz-Ooi-Pedersen on the 58-future basket, replace stub TSMOM + beta-hedge. ADR-003 permits. No data blocker. **CLOSED 2026-08-15 as SHIPPED — the real TSMOM replaced the stub — `src/sibyl/trading/futures/mop_signal.py` (Moskowitz-Ooi-Pedersen `compute_mop_signal`) + `tsmom_strategy.py` track the MOP spec. → WORKLOG 2026-05-25**
- [x] **[WX1] Weather v3 — ensemble diversity** (~4 weeks + operator cost decision). Add ECMWF / NAM / NDFD ingestion; learned-combiner vs equal-weight blend. Requires paid weather-data subscription budget. **CLOSED 2026-08-15 as SHIPPED — ensemble diversity landed via free sources — ecmwf/gem/openmeteo fetchers + `multi_model_ensemble.py` in `src/sibyl/domains/weather/data/`, obviating the paid-subscription decision. → WORKLOG 2026-05-18**
- [ ] **[E3] v8 levers re-test, one-at-a-time** (~2 weeks). Per the 2026-05-02 forensic, `residualize_target + rank_normalize + use_meta_features` stacked degrade vs v7 (-21% rank_ic). CLAUDE.md mandates "ablate one-at-a-time, not stacked." This is the experiment.

**Tier 5 — truly deferred (legitimate dependency chain):**
- Full Heston tail simulator (months) — ship Bates [O4] intermediate first.
- OCaml deep hedger NN training — ADR-005 defers until DirichletStacker re-enable + 2-week soak completes. [B1] reopens this chain.
- PPO RL execution agent — same ADR-005 chain. Reconsider after [B1] validates new feedback loop.
- Lessons RAG semantic embedding (Phase 2 of [L1]) — keyword lookup sufficient until volume justifies embedding.

---

## Open — Session 2026-05-18/19 (v1.0 GA adjacent follow-ups — F1–F6)

Companion plan `~/.claude/plans/in-a-parallel-session-dapper-tiger.md` (A1–A13 adjacent to the W1–W7 roadmap). PR #188 ("v1.0 GA: ops runbooks, monitoring, CI hardening, and backup drill") shipped A1–A12 in one merge; the 5 follow-ups below are the F-PRs that cleaned up the gaps and dead ends surfaced during that work.

**Shipped this session**:
- [x] **F1 — OCaml `tmp_base` mkdtemp** → PR #191 merged. Eliminates the `/tmp` collision flake that broke PR #188's CI cycle twice (vol_arb then positions).
- [x] **F2 — CI workflow patch (A1 deselect-trim + A11 serial split + A12 lint)** → PR #199 (status check below).
- [x] **F3 — A10 pip-audit nightly** → **already shipped** in `.github/workflows/nightly.yml:70-98` (PR #152). Closed without code; was a false absence in my PR #188 review.
- [x] **F5 — `check_migration_safety.py` op.execute string-SQL coverage** → PR #210 (status check below). 11 destructive keywords × `upgrade()`-only scope; SAFETY comments added to migrations 016 + 017.
- [x] **F6 — Branch-guard hook** → `~/.claude/hooks/sibyl-branch-guard.sh` written + 6/6 tests pass. **Operator follow-up**: paste the PreToolUse Bash matcher into `~/.claude/settings.json` (auto-mode classifier blocks self-modification). Memory + recall failed 4× for branch-switch collisions; this converts to a loud refusal.

**Open — F4 (A13 PR-gated backtest, ~2-day project)**:
- [x] **Implement A13 — auto-backtest-on-candidate CI** — scope captured in companion plan `~/.claude/plans/in-a-parallel-session-dapper-tiger.md §A13`. 7 components: **CLOSED 2026-08-15 as SHIPPED — PR #229 merged the PR-gated candidate backtest harness + freeze script + `.github/workflows/candidate-backtest.yml` (F4/A13). → WORKLOG 2026-05-18**
  1. **One-time baseline freeze** (~3h) — `sibyl backtest --model <id>` for each of 7 production models; serialize to `data/backtests/<domain>_production_baseline.json` (ic/ir/sharpe/hit_rate/max_dd + computed_at). Commit as immutable.
  2. **Detection script** `scripts/detect_candidate_changes.py` (~2h, ~80 LOC) — parse `git diff origin/main..HEAD models/registry.json` → emit `{added, modified, domains_touched}`.
  3. **CI backtest harness** `scripts/ci_backtest_candidate.py` (~6h, ~250 LOC) — for each touched candidate, load baseline + run backtest + diff via `autopilot.promotion_gate.decide()` + `overfitting_gate.check_overfitting()`. Emit structured JSON.
  4. **Workflow** `.github/workflows/candidate-backtest.yml` (~2h) — triggers on `pull_request` paths-filter `models/registry.json`; runs on `gmk-nucbox` (has parquet data); 45min timeout; comments PR via `actions/github-script`.
  5. **PR comment template** (markdown) — per-candidate verdict + delta table + gate-pass count.
  6. **Data fixture concern** — `data/` parquet not in git; gmk-nucbox runners mount live data at `/home/sibyl/sibyl/data/`. Don't run on push to main (cost + churn) — PR-only with paths-filter.
  7. **Edge cases** — `INCOMPATIBLE_FEATURES` / `MISSING_MODEL_ARTIFACT` / `BACKTEST_FAILED` verdicts; only the last blocks merge.

  Reuse (don't reimplement): `autopilot/promotion_gate.py::decide()`, `autopilot/overfitting_gate.py::check_overfitting()`, `sibyl backtest` CLI, existing `actions/github-script` comment patterns.

  Verify: open a test PR flipping `equities_v8c` `shadow_production`→`candidate` (revert before merge); CI should run + comment with deltas vs v7 baseline + GO verdict. Document the test PR pattern in `docs/runbooks/candidate-backtest-ci.md`.

  Sequencing: schedule when a 2-day window is available. Don't bundle with any in-flight PR — different gh-runner load profile + needs its own review focus.

---

## Open — Session 2026-05-18 (activation-over-construction roadmap)

Session plan `~/.claude/plans/lets-look-at-the-inherited-raven.md`. 3 PRs merged today (#183 W1 /tomorrow operator decision surface, #184 W3 anomaly publisher PgEventBus mirror, #185 W4 SIBYL_REGIME_CONDITIONAL_COV env flag). W2-prereq diagnosis surfaced the festina substrate gaps below.

**Shipped this session**:
- [x] **W1** — `/tomorrow` page + composer endpoint → PR #183 merged.
- [x] **W3** — drift / regime / alpha_decay mirror to PgEventBus + audit checks → PR #184 merged.
- [x] **W4** — `SIBYL_REGIME_CONDITIONAL_COV` env-flagged forward-looking covariance → PR #185 merged.

**W2-prereq findings (festina substrate gaps)**:
- [x] **Install `sibyl-festina-backfill.service`/`.timer` on gmk** — unit exists in `deploy/systemd/` but `systemctl status` returns "Unit not found". Without it, the Tue 02:00 CT autofit backfill never fires and `festina_source_stats` stays empty forever. Manual install: `sudo cp deploy/systemd/sibyl-festina-backfill.{service,timer} /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now sibyl-festina-backfill.timer`. **CLOSED 2026-08-15 as SHIPPED — operator-verified 2026-08-15: `sibyl-festina-backfill.timer` is enabled system-scope on gmk (user-scope disabled is the correct single-scope state). → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **Wire vol_term/vrp/stress_headroom CLI args into `sibyl-festina-run.service`** — the OCaml IPC producers write fresh artifacts daily but the weekly run never read them. Fixed in this PR.
- [x] **Producer missing for `accumulation` source** — `data/festina/accumulation.json` does not exist on gmk. DEFAULT_WEIGHTS still has it at 0.20 (highest non-v7 weight). No scoring service, no CLI writer. Drop to 0.0 OR ship the producer. **CLOSED 2026-08-15 as SHIPPED — `scripts/score_accumulation.py` exists and writes `data/festina/accumulation.json`; weight held at 0.16 in DEFAULT_WEIGHTS. → WORKLOG 2026-05-18**
- [x] **Producer missing for `analyst` source** — same shape (`data/festina/analyst.json` absent). Weight 0.13. **CLOSED 2026-08-15 as SHIPPED — `scripts/score_analyst.py` exists and writes `data/festina/analyst.json`; `festina_shadow_emit.py` maps 'analyst' to AnalystSource. → WORKLOG 2026-05-18**
- [x] **Producer missing for `fundamentals` source** — same shape. Weight 0.11. **CLOSED 2026-08-15 as SHIPPED — `scripts/score_fundamentals.py` exists and writes `data/festina/fundamentals.json`; FundamentalsSource wired in `festina_shadow_emit.py`. → WORKLOG 2026-05-18**
- [x] ~~**Stale Python source ingest**~~ — `dark_pool.json` / `insider.json` / `options_flow.json` last written 2026-04-22 (26 days stale) on gmk. FileBackedSource reads stale files without a freshness gate. Investigate why `sibyl-festina-uw-scoring.service` hasn't fired since then. **CLOSED 2026-08-15 as OBSOLETE — refuted by the 2026-05-21 investigation (the [x] item above) — files were NOT stale (written daily 21:12-21:20); the TODO itself was written stale and the bogus Timezone= directive was removed in that PR. → WORKLOG 2026-08-10 (close-week pointer)**

**W2 (weight bump) blocked until W2-prereq lands real measured IC**:
- [x] **Bump `vol_term` from 0.0 → 0.05** once `festina_source_stats` shows `mean_ic > 0 ∧ n_observations >= 30` at `horizon_days=90`. File: `src/sibyl/trading/festina/__init__.py:82-84`. **CLOSED 2026-08-15 as SHIPPED — DEFAULT_WEIGHTS in `src/sibyl/trading/festina/__init__.py` has vol_term = 0.05, promoted 2026-05-28 per the in-file comment. → WORKLOG 2026-05-25**

**Next: W5.1 (NFL cohort parity with crypto v17)** — operator chose investment over pause for sports per the 2026-05-18 plan.

---

## Open — Session 2026-05-17 (Festina + Futures + empty-scores closeout)

Session plan `~/.claude/plans/2026-05-17_session-1-festina-and-futures.md` (Items 1 + 3 of `make-sure-we-re-on-functional-manatee.md`). Closed Phase B #15 fully, discovered + worked around the Alpaca free-tier Greeks gap ($99/mo OPRA). Auto-memory: `project_2026-05-17_festina_empty_scores_closeout.md`. Serena handoff: `.serena/memories/handoff/session_handoff.md` (re-written, prior archived).

**Shipped this session (3 merged, 2 open at hand-off)**:
- [x] **Item 3 — Futures paper service** → PR #157 merged (`330e2ff2`). `FuturesDomainPlugin` + `FuturesContractParser` + boot-kick timer. Pairs with already-merged PR #153.
- [x] **Item 1.a — `vol_term` OCaml IPC writer** → PR #160 merged (`7fe8749e`). New module `ocaml/lib/trading/festina_writer.ml` + 4 alcotest cases.
- [x] **Item 1.b — `vrp` + `stress_headroom` writers + `sibyl-dx festina-write` CLI + systemd unit** → PR #162 merged (`e8384e63`). Phase B #15 substrate fully closed. **Both new writers ship as documented sign-honest PROXIES** (vrp = mean fit-residual; stress_headroom = `-b·(1−rho)` SVI left-wing slope). Replace with real math when realized-vol feed / Heston tail simulator land.
- [x] **Item 1.c — `spot_prices.json` IPC feed** → PR #167 MERGED.
- [x] **Item 1.d — IV inversion from bid/ask in `live_surface.ml`** → PR #171 MERGED. Empty-scores blocker closed.

**Verify timer scheduled on gmk** — `festina-verify.service` fires Tue 2026-05-19 22:07 EDT via `systemd-run --user --on-calendar`. Runs `/tmp/festina_verify.sh` (5-check gather → pipes through `claude --print` → writes report). Read via `ssh gmk 'cat /tmp/festina_deploy_verify_latest.txt'`.

**Live gmk state at hand-off**:
- `sibyl-dx-festina-writer.timer` (system) — daily 22:15 ET (21:15 CT)
- `sibyl-festina-ocaml-scoring.timer` (system) — daily 22:30 ET, `FESTINA_OCAML_MODE=--live` in `/etc/sibyl/env`
- `sibyl-paper-futures.service` (user) — active running (PID 2849566)
- `sibyl-paper-futures.timer` (user) — re-kick Mon..Fri 14:30 UTC
- Cost-vs-OPRA: $0/mo (instead of $99/mo) — calibration runs in ~3-5ms per 1000-strike chain

**Follow-ups created this session** (each its own PR):
- [x] **Replace `vrp` proxy with realized-vol calculation** — needs a spot-history IPC feed (rolling lookback). Not blocking; the proxy is sign-honest. **CLOSED 2026-08-15 as SHIPPED — closed by [O3] — PR #336 (realized-variance writer) + PR #341 (true-VRP path) replaced the mean-fit-residual proxy. → WORKLOG 2026-05-18**
- [x] **Replace `stress_headroom` proxy with Heston tail simulator** — **superseded by [O4] Bates intermediate** on `claude/bates-writer-2026-05-22`. The Bates writer ships the real tail-comparison path; full rough-Heston still deferred per [O4]'s closeout note.
- [ ] **FRED `DGS3MO` for IV-inversion rate** — Replace the static 0.05 once SVI rate sensitivity becomes a concern. Currently negligible (~5bp of IV per 100bp of rate at 30d).
- [ ] **Cache last-good spot per ticker** — the 195/307 weekend coverage gap (Alpaca bid=0 after-hours) is benign on weekdays but ugly on Sunday. Last-good fallback would close it.
- [x] ~~**Alpaca OPRA subscription decision**~~ — operator-only; current answer is NO (IV-inversion + spot feed get us the same data free). **CLOSED 2026-08-15 as OBSOLETE — the decision is recorded in this section — answer is NO; IV-inversion + the free spot feed replace OPRA at $0/mo vs $99/mo. → WORKLOG 2026-08-10 (close-week pointer)**

---

## Open — Session 2026-05-17 (v17 cohort substrate landed)

Plan: `.serena/memories/plans/2026-05-17_v17-cohort-training.md` + `2026-05-17_make-sure-we-re-on-functional-manatee.md` (Session B). Runbook: `docs/runbooks/v17_cohort_deploy.md`.

The v17 cohort gives the tournament leaderboard real per-architecture Brier-skill numbers — until this session there were `ChallengerSpec`s registered (PR #158) but no models attached. Seven PRs ship the full substrate from "tournament can filter by model_id" to "5 architectures shadow-run in production and feed validator_outcomes.jsonl with their own predictions."

**Shipped this session (7 PRs)**:
- [x] **PR #158 — tournament `model_id_filter` substrate** — `ChallengerSpec.model_id_filter` + `score_round_for_binary_challenger(model_id_filter=...)` + `ValidatorOutcomeRecorder` lifts `model_id` from `signal.metadata` to top-level outcome row + 5-member crypto cohort seed script. (Originally Session B of the 2026-05-17 plan; also includes PG dedup for `AnomalyToTicketSubscriber` and migration-chain linearization 015→016→017→018→019→020.)
- [x] **PR #168 — `FeatureHistoryBuffer` refactor** — extracted from `CryptoPredictionModel._feature_history` so production + cohort share one accumulator class. Drop-in replacement; behavior byte-identical.
- [x] **PR #163 — Phase 1: training driver** — `cohort_training.train_and_register(architecture, sample_df, ...)` dispatcher via `ARCH_SPEC` dict + `scripts/train_crypto_v17_cohort.py` CLI with `--dry-run`/`--overwrite`/`--json`.
- [x] **PR #164 — Phase 2: SingleExpertPredictor** — loads exactly one architecture from `models/<id>/<subdir>/`, reads `train_meta.json` sidecar for architecture detection, exposes `predict()` returning `SingleExpertPrediction` with `metadata["model_id"]` stamped.
- [x] **PR #166 — Phase 3a: CohortShadowRunner** — orchestrates 5 `SingleExpertPredictor` instances per contract, writes 5 `shadow_record` rows to `validator_decisions.jsonl` tagged with each model_id. Per-predictor failure isolated.
- [x] **PR #169 — Phase 3b: daemon + systemd unit** — `CohortShadowDaemon.cycle()` runs the loop (spot → contracts → extract → buffer → sequences → runner), `scripts/run_crypto_v17_cohort_shadow.py` CLI entrypoint, `deploy/systemd-user/sibyl-paper-crypto-v17-cohort.service` unit.
- [x] **PR #173 — Phase 4: integration test** — `tests/integration/test_v17_cohort_end_to_end.py` trains 5 real PyTorch models with tiny hyperparams, drives 8 daemon cycles over 5 synthetic contracts, settles them, scores the tournament, asserts each cohort member has a real Brier-skill number. Runs in ~12s on CPU; auto-marked `-m integration`.

**Open — operator follow-ups (covered by `docs/runbooks/v17_cohort_deploy.md`)**:
- [x] **Train the 5 cohort models on gmk** — ~7.5 hours wall-clock on gmk CPU (or ~90 min × 5 on M4 GPU). Runbook Step 3 — uses `scripts/train_crypto_v17_cohort.py` against real `data/crypto/` parquet. Per the plan's compute budget, KAN forced to CPU on ROCm; WaveNet flaky on ROCm so use gmk CPU for it too. **CLOSED 2026-08-15 as SHIPPED — the cohort was trained and ran in production — `models/crypto_v17` exists and SESSION_LOG #1315 analyzes BetaCalibrators present on all 5 gmk models with live settlements. → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **Seed tournament challengers on gmk** — `scripts/seed_crypto_v17_cohort.py` (cheap; idempotent). Runbook Step 2. **CLOSED 2026-08-15 as SHIPPED — challengers were seeded and scoring — the cohort accumulated scored live settlements enabling the 2026-07 triage (`scripts/triage_v17_cohort.py`). → WORKLOG 2026-07-13**
- [x] **Deploy systemd unit on gmk** — `cp /etc/sibyl/paper-crypto-v17-cohort.toml + systemctl --user enable --now`. Runbook Step 4. **CLOSED 2026-08-15 as SHIPPED — the cohort shadow daemon ran in production for months, producing live gmk predictions/settlements (SESSION_LOG #1315/#1396) before retirement. → WORKLOG 2026-08-10 (close-week pointer)**
- [x] **First leaderboard review (~7 days after deploy)** — after ~30 settled contracts per cohort member, run `scripts/tournament_round.py --domain crypto` + `scripts/tournament_rank.py --domain crypto`. Runbook Step 6. Watch for the four diagnostic shapes (one dominant, all clustered, one degenerate, none recording). **CLOSED 2026-08-15 as SHIPPED — the review happened as the #1396 triage (`scripts/triage_v17_cohort.py` + `docs/superpowers/specs/2026-07-17-v17-cohort-triage-design.md`): verdict = miscalibrated, candidate_4 shelved, roadmap corrected to recalibrate. → WORKLOG 2026-07-13**
- [x] ~~**4-week consecutive-lead streak watch**~~ — auto-promote gate fires when `mean_ic >= 0.77` + `consecutive_lead_rounds >= 4` + `deflated_sharpe >= 0.6`. No operator action while the gate accumulates. **CLOSED 2026-08-15 as OBSOLETE — the cohort was retired (`scripts/retire_crypto_v17_cohort.py`, 2026-07 v18 density swap #1422) before any auto-promote gate fired — nothing left to watch. → WORKLOG 2026-08-10 (close-week pointer)**
- [x] ~~**`/promote_from_shadow <model_id>` after auto-promote**~~ — once a cohort member graduates to `shadow_production`, the 4-week paper soak + 100+ settlement events + manual reconciliation per ADR-004 §7 unlocks `/promote_from_shadow` for live routing. ETA earliest ~Q3 2026 given current paper-crypto settlement volume. **CLOSED 2026-08-15 as OBSOLETE — no cohort member ever graduated to shadow_production and the whole cohort was retired via `scripts/retire_crypto_v17_cohort.py` — the precondition can no longer occur. → WORKLOG 2026-08-10 (close-week pointer)**

**Open — Phase 3c / future enhancements (none blocking)**:
- [x] **Full feature parity with production** — Phase 3b's daemon passes the extractor's required positional args only (`prices`, `metadata`, `as_of`); the optional context (funding rates, IV, macro, fear/greed, options chain, etc.) defaults to None. Production trains with these inputs, so the cohort's per-cycle features may be a subset. Plan §Risks #3 documents the mitigation if/when leaderboard numbers look biased: thread the optional-context kwargs through the daemon. Not a substrate gap; an inference-quality lever. **CLOSED 2026-08-15 as SHIPPED — PR #223 (E10) wired `data_store` into `CohortShadowDaemon._extract_features` for full extractor parity; the cohort was since retired anyway. → WORKLOG 2026-05-18**
- [x] **Cohort-vs-production cross-comparison on the leaderboard** — current tournament differentiates the 5 v17 cohort members but doesn't directly compare against production `crypto_v16b`. Plan §Risks #1 mentions Platt/Beta calibration; the symmetric concern is "does any cohort member actually beat the production ensemble?" Adding a baseline ChallengerSpec for `crypto_v16b` is the smallest path; the seed script already does this for the baseline. **CLOSED 2026-08-15 as SHIPPED — PR #223 (E11) added the `crypto_v16b_baseline` ChallengerSpec so the leaderboard auto-answers does-cohort-beat-production. → WORKLOG 2026-05-18**
- [x] **Add Brier-skill calibration step** — DL models output uncalibrated probabilities standalone; production absorbs miscalibration via its stacker. If standalone cohort Brier scores look systematically off (low across the board), add a one-shot Platt calibration pass after each training run. Plan §Risks #1. ~50 LOC per architecture. **CLOSED 2026-08-15 as SHIPPED — PR #223 (E12): `train_and_register` 80/20-splits and fits a per-arch BetaCalibrator applied in SingleExpertPredictor; #1315 confirmed calibrators on all 5 gmk models. → WORKLOG 2026-05-18**

---

## Open — Session 2026-05-16 (v0.3 → v0.4 → v1.0 release prep, Phases A-D)

User asked "current release is at 0.3. what do we need to do to get to 1.0 check gh". Answer landed as a 7-PR push + the v0.4.0 release tag + ADR-006 v1.0 GA criteria.

Plan: `~/.claude/plans/vast-sniffing-hickey.md` (0.3 → 0.4 → 1.0, with 12 mechanical acceptance criteria for 1.0).
Auto-memory: `feedback_branch_switch_hook_collision.md` (recovery pattern when the harness's branch-switch hook clobbers uncommitted work, now elevated as the load-bearing discipline for parallel sessions).

**Shipped this session (7 PRs + 1 release):**
- [x] **Phase A — versioning hygiene** → PR #132. `pyproject.toml` 0.1.0→0.4.0-dev (closes the 3-month stale-version lie), new `CHANGELOG.md` (Keep-a-Changelog format, v0.2/v0.3 backfilled), new `docs/RELEASE.md` (process doc).
- [x] **Phase B1 — v0.4.0 cut** → PR #134 + signed tag `v0.4.0` + [GH release](https://github.com/sibyl-o/sibyl/releases/tag/v0.4.0). Captures 1,915 commits from v0.3.0→HEAD (~3 months, +1.7M lines): 7th domain (Equities + Festina ADR-002), 4 new exchanges, OCaml DX engine (199 files), autonomous learning ADR-005, multi-domain fanout ADR-004, futures overlay ADR-003, ChatOps × Portal, production hardening from 2026-05-13 outage.
- [x] **Phase B2 — `scripts/release.sh`** → PR #135. Idempotent automated release pipeline: validate version arg → bump pyproject → promote CHANGELOG [Unreleased]→[X.Y.Z] → commit → sign tag (Yubikey) → push → `gh release create`. Closes 1.0 criterion C9.
- [x] **Phase D — ADR-006 v1.0 GA criteria** → PR #137. 12 mechanical acceptance criteria (C1-C12) with verification commands. No vibes-based "1.0 by July" — twelve gates.
- [x] **Phase D — P1-8 ibgateway pre-restart timer** → PR #136. Daily 03:14 UTC controlled restart, 30min before IB's mandatory clean exit at 03:44 UTC.
- [x] **Phase D — OpenAPI spec drift fix (C10)** → PR #140. 12 missing routes documented + 6 signature drifts fixed + `scripts/check_portal_api_drift.py --strict-added` wired into CI lint (test.yml).
- [x] **Phase D — P0-C settings.html stored-XSS sweep (C2)** → PR #141. `StatCard.render` now escapes all caller-supplied opts; safeClassName allowlist for `valueClass`. ~50 callers protected for free.

**Wrap pass 2026-05-16 PM (operator items + bookkeeping)**:
- [x] **P1-E + P1-F closed** (above — claude CLI verified working, borg repo initialized on gmk).
- [x] **Branch hygiene confirmed clean** (no worktree-agent-* branches anywhere).
- [x] **C4 verified holding** — zero `kill_switch_trip` events on gmk since PR #123 merged 2026-05-15 02:34Z (via `journalctl --since 2026-05-15`). C4 counter is genuinely accumulating, not a leaderboard lie.
- [x] **v8c soak status** — day 23/28 (started 2026-04-23, 4-week target ends ~2026-05-21). IC=0.1115 vs v7=0.1391 (80% of baseline, still inside the "tracking" band per ADR-002 §5). Two v9 candidates (`v9_20260428` IC=0.151, `v9_20260430` IC=0.173) sit `candidate` status awaiting full 6-metric gate.
- [x] **Festina cadence healthy** — `sibyl-festina-v7-bootstrap.timer` last fired 2026-05-12 03:09, next 2026-05-18 22:03 (weekly cadence intact). Daily backfill/UW-scoring/partial-IC/cohort timers all green.
- [x] **R-ingestion port cleanup** (#5 from this wrap pass) — 14 NFL/NHL R-script + db.py defaults migrated from legacy `localhost:5544/devdb01` → `localhost:5433/sibyl` (matches Mac dev Docker container `sibyl-db-1`, `.env.example` truth). NFL/NHL READMEs updated. Hardcoded train_nhl.R + train_nfl.R now env-overridable. Cosmetic-only on gmk (env vars override on prod), but unblocks NFL R-ingestion on Mac dev without env exports.

**Remaining for v1.0** (calendar-time or operator-decision; no more code work needed for these):
- [x] **C4 + C5 — 30-day soak window** — clock started 2026-05-16. v0.4.0 must run on gmk without P0/P1 incident through ~2026-06-15. Any P0/P1 → reset counter. **CLOSED 2026-08-15 as SHIPPED — the soak completed and the cut happened — git tag v1.0.0 exists; C4 separately verified PASS 2026-06-10 (see above). → WORKLOG 2026-06-15**
- [x] **C8 — GitHub Pro ($4/mo)** — required for rulesets → enforce signed commits + required CI checks + force-push protection on `main`. Or operator waiver documented in this file. **Same item as the 2026-05-15 security-audit entry below.** **CLOSED 2026-08-15 as SHIPPED — waiver struck at the v1.1 revisit — GitHub Enterprise purchased, repo transferred to sibyl-o/sibyl 2026-07-24, branch protection ENABLED with 7 required checks (§C8 blocks above). → WORKLOG 2026-07-20**
- [x] **C11 — `uv run pytest tests/integration/`** must pass on devdb01. Needs devdb01 PostgreSQL access; not runnable from Mac alone. Verify before cutting v1.0.0. **CLOSED 2026-08-15 as SHIPPED — duplicate of the reconciled C11 above — PASS via CI proxy 2026-06-10, integration job green for the main tip. → WORKLOG 2026-06-08**
- [x] **C12 — product evidence** — ≥1 paper-trading domain promoted to `shadow_production` status (currently Equities v8c is in shadow soak since 2026-04-23; counts if status === shadow_production at v1.0 cut time). **CLOSED 2026-08-15 as SHIPPED — duplicate of the reconciled C12 above — ≥1 shadow_production model (equities_v8_use_meta_features) verified live on gmk 2026-06-10. → WORKLOG 2026-06-08**
- [x] **Phase E — v1.0.0 cut** — after C1-C12 all pass, run `scripts/release.sh v1.0.0` per ADR-006. Bump CHANGELOG, sign tag, GH release. ETA earliest 2026-06-15. **CLOSED 2026-08-15 as SHIPPED — git tag v1.0.0 exists in this checkout — the cut happened. → WORKLOG 2026-06-15**

**Deferred to v1.1 (per ADR-006 §"Out of scope for v1.0")**:
- [x] **P1-B env split — SHIPPED 2026-06-09 (PR #817, GA C3 closure).** Sync-on-backup design: borg archives a 0600 root:root mirror (`/etc/sibyl/env.backup-only`) and excludes the 0640 root:sibyl runtime copy; `check_env_perms.sh` enforces both invariants. The earlier "defer unless an incident warrants" stance was superseded by the v1.0-cut decision (implement, don't waive).

**Pattern observation (now operationalized)**:
- [x] **Write-path-only-fix anti-pattern audit** — observed across PRs #71/#78/#80/#123. Linter shipped: `scripts/check_observability_pairs.py` + CI gate in `test.yml`. Pattern is now mechanically caught instead of relying on session-time observation.

---

## Open — Session 2026-05-15 PM (repo security tightening)

5-item GitHub-repo security audit prompted by "anything we need to tighten security of the repo itself on gh? im using pgp and yubikey for commits". Auto-memory: `feedback_github_security_tier_gating.md` (records the API-silent-no-op gotcha I learned the hard way).

**Shipped this sub-session** (12 PRs total across the day; 3 new this batch):
- [x] CVE dep bumps — urllib3 2.6.3→2.7.0, python-multipart 0.0.26→0.0.28, mako 1.3.11→1.3.12. All 5 HIGH dependabot alerts closed → shipped via PR #108
- [x] Actions SHA-pinned in workflow YAML — 21 `uses:` lines across `ci.yml`, `test.yml`, `ci-fail-dispatch.yml`. Blocks the tj-actions/changed-files supply-chain attack class. → shipped via PR #109
- [x] Settings flip: `delete_branch_on_merge=true` → applied directly via `gh api`
- [x] Settings flip: squash-only merging (`allow_merge_commit=false`, `allow_rebase_merge=false`) — matches the actual merge pattern, avoids accidental non-linear history → applied via `gh api`
- [x] `gitleaks` pre-commit + CI gate — replacement for GHAS-gated secret scanning push protection. Pre-commit hook (`gitleaks/gitleaks rev v8.30.1`) + CI job (`gitleaks-action SHA-pinned`) + allowlist (`.gitleaks.toml`) for the test-token + uv.lock + audit-snapshot dirs. → shipped via PR #111

**Documented gotcha (saved to auto-memory)**: GitHub API silently no-ops PATCHes to `security_and_analysis.secret_scanning_push_protection.status` and `actions/permissions/workflow.sha_pinning_required` when the plan tier doesn't support them (private + Free returns 200 OK but field stays disabled/null). Always re-read the field to verify a settings flip took effect. My earlier claim that secret scanning push protection is "free for private repos as of 2024" was wrong — that announcement was for **public** repos; private still requires GHAS ($21/mo per active dev).

**Open items from the security audit (operator decisions, $)**:
- [x] **Consider GitHub Pro ($4/mo)** → unlocks rulesets → required signed commits on `main` + required CI checks for merge + force-push protection on `main`. Highest-ROI security upgrade for a Yubikey-signing user — your signatures are *observable* (verified badges) but not currently *enforceable*. The 2 write-access collaborators (`jtyree`, `jixo434`) can push directly to main with unsigned commits today. **CLOSED 2026-08-15 as SHIPPED — superseded upward — operator bought GitHub Enterprise (org sibyl-o) 2026-07-24 and enabled branch protection with required checks + force-push protection (§C8 revisit block). → WORKLOG 2026-07-20**
- [x] **Audit `jtyree` + `jixo434` write access** — both have direct-push to main. Downgrade to `triage`/`read` if they only review; keep `write` only if they're actively committing. **CLOSED 2026-08-15 as SHIPPED — `gh api repos/sibyl-o/sibyl/collaborators` returns only raold — the 2026-07-24 org transfer dropped both collaborators; nothing left to audit. → WORKLOG 2026-07-20**
- [x] ~~**GitHub Advanced Security ($21/mo per active dev)**~~ — would unlock CodeQL static analysis + full historical secret scanning + push protection at the GitHub-native layer. **Defer** unless threat model changes; `gitleaks` + `mypy` + `ruff` cover most of what GHAS would catch for now. **CLOSED 2026-08-15 as OBSOLETE — the item's own 'defer unless threat model changes' stands and the gap it covered is closed in-repo — gitleaks pre-commit+CI (#111), `src/sibyl/security/` fixture_lint + secret_canary (#1464), all-branch gitleaks fix (#1472). → WORKLOG 2026-08-10 (close-week pointer)**

**Verified OK (don't re-check)**:
- Workflow default token: `read` (least privilege) ✅
- `can_approve_pull_request_reviews: false` ✅
- 0 webhooks, 0 deploy keys ✅
- 0 repo-level secrets stored ✅
- `delete_branch_on_merge: true` now ✅
- Squash-only merge ✅
- Actions SHA-pinned in workflow files ✅
- `gitleaks` pre-commit + CI gate ✅
- Dependabot alerts: 0 HIGH open (was 5 before this session) ✅

---

## Open — Session 2026-05-14/15 closeout (dashboard re-audit + 9-PR cascade)

Captured by `docs/audits/2026-05-14/` (8-workstream audit deliverable, PR #87) + this session's 9 merged PRs (#87, #89, #90, #92, #93, #94, #98, #101, #102). All audit findings, gap matrix, and prioritized P0/P1/P2 list are in `docs/audits/2026-05-14/00-summary.md`. Plan file: `~/.claude/plans/vast-sniffing-hickey.md`.

**Shipped this session** (production halt panel reading correctly, OCaml CI green again):
- [x] P0-A halt panel `sibyl_events` join → shipped via PR #89 + #92 (case fix) + #93 (reason mapping)
- [x] P0-B `ibgateway.service Restart=always` → shipped via PR #90
- [x] OCaml `maintainer`/`authors` opam metadata → shipped via PR #98 (red-on-every-PR baseline gone)
- [x] Alpha-decay time-bomb test → shipped via PR #94
- [x] P1-A integration test fixture sweep (endpoint_smoke 12/12, settlement 2/2, IBKR 11/11) → shipped via PR #101 + #102
- [x] P2-E `monitoring/README.md` `healthy` → `is_healthy` → shipped via PR #101
- [x] P2-F ADR-002 audit-trail wording (Festina uses `FestinaRunRepository` + `sibyl_events`, not AuditTrail) → shipped via PR #101
- [x] P2-G CLAUDE.md "3 of 9 audit events wired" stale claim removed (all 9 wired in PR #78) → shipped via PR #101

**Operator-only (need interactive access on gmk)**:
- [x] **P1-E claude login on gmk** — verified working 2026-05-16: `~/.local/bin/claude` (login-shell PATH), `~/.claude/.credentials.json` updated 2026-05-16 10:19, `sibyl-daily-digest.service` ran cleanly at 09:01:10 EDT (`[daily-digest] ok`). Was already closed; earlier "command not found" was non-login-shell PATH only.
- [x] **P1-F borg init on gmk** — initialized `/home/sibyl/backups/borg-repo --encryption=none` (matches `BORG_UNENCRYPTED=1` in `/etc/sibyl/borg.env`) on 2026-05-16; one-shot `systemctl start sibyl-borg-backup.service` succeeded: 51,290 files, 2.05 GB → 1.08 GB dedup in 39s. Daily 03:30 timer unblocked. Closes DR gap that was active since 2026-05-13.

**Medium follow-ups (each is a separate scoping pass)**:
- [x] **P0-C settings.html stored-XSS sweep** — escape `delta`/`title`/`value`/`subtitle` in `StatCard.render` via shared `escapeText()`, plus `safeClassName()` allowlist for `valueClass`. All ~50 StatCard callers across 13 pages protected automatically. → shipped via PR #141 (2026-05-16)
- [x] **P1-C kill-switch re-trip-on-restart loop** — NOT actually a reset-script race. Real cause: LiveTrader's reconciliation loop refreshed BALANCE but not POSITIONS, so every cycle reported N "Missing position" critical discrepancies → 3-round trip. Fix: `tracker.open_positions` property + `update_local_state(positions=...)`. → shipped via PR #123 (2026-05-15)
- [x] **P1-D ibgateway pre-IB-protocol-exit timer** — new `sibyl-ibgateway-pre-restart.service` + `.timer` @ 03:14 UTC daily. Controlled restart 30min before IB's daily clean exit. → shipped via PR #136 (2026-05-16)
- [x] **P1-B env split** — Duplicate entry; SHIPPED via PR #817 2026-06-09 (see the v1.1 deferred section's P1-B row).

**Backlog (not blocking; defer)**:
- [x] **P2-A `scripts/sync_stats.py`** — keep CLAUDE.md numeric block accurate. → shipped (a parallel session added this; visible at `scripts/sync_stats.py`).
- [x] **P2-B OpenAPI spec drift** — 8 (now 12) routes live but absent from `docs/api/portal_openapi.yaml`. All 12 routes now documented + 6 signature drifts fixed; `scripts/check_portal_api_drift.py --strict-added` wired into CI lint job. → shipped via PR #140 (2026-05-16)
- [x] **P2-C postmortem P2-9/10/11/12** — all MISSING in code. Re-prioritize after the medium follow-ups land. **CLOSED 2026-08-15 as SHIPPED — all four closed elsewhere in this file — P2-9 ibkr auto-restart (`monitoring/ibkr_connectivity.py`), P2-10 env-readable (post_boot_sanity), P2-11 claude smoke (PR #287), P2-12 `outage_snapshot.sh`. → WORKLOG 2026-05-18**
- [x] **P2-D postmortem-action test coverage** — DONE 2026-06-10. P1-5 covered by `tests/integration/ops/test_env_file_readable.py` (+ the env.backup-only guard, #817); P1-6 #806 round-trip locked by `test_snapshot_captures_trigger_reason` / `test_restore_preserves_trigger_reason` in `tests/unit/risk/test_kill_switch.py`; P1-8 timer parsed by `tests/unit/deploy/test_ibgateway_pre_restart_timer.py`.

**Pattern observations worth carrying forward** (two recurring failure modes this session surfaced):
- [x] **`scripts/check_test_api_drift.py` linter (P3, new finding)** — ALREADY SHIPPED (verified 2026-06-10: the script exists and is wired into `just pre-push`; runs green scanning 1329 test files, MISSING=0). Compares mocked attribute names in `tests/` against the live module's symbol table; fails when `monkeypatch.setattr(mod, "x", ...)` references a name no longer exported.
- [x] **Write-path-only-fix anti-pattern audit** — operationalized via `scripts/check_observability_pairs.py` + CI gate. Linter mechanically catches the class instead of relying on session-time observation. (Duplicate of L366 closure.)

---

## Open — Session 2026-05-10 closeout (8-stream PR campaign)

Captured by `docs/SESSION_LOG.md` "8-Stream Closeout — 2026-05-10" + PR #26 + Serena `handoff/session_handoff.md` + auto-memory `project_session_closeout_2026-05-10.md`.

- [x] ~~**gmk reconciliation strategy**~~ — gmk's main has 33 unique commits parallel to origin/main from the OTHER session ("Plan 1" via OpenClaw / Telegram bot). Recommended: reset gmk's main to origin/main + cherry-pick 5 unique-non-duplicate commits (`cac5f760` model artifacts, `5034594a` CryptoTournament baseline, `03e65baf` EtherscanFetcher, `2f4480d1` per-domain freshness rollup, `4c1e91b4` per-challenger model_id filter). Auto-resolves the persist bug + installs Stream 6 composite-backfill timer. **CLOSED 2026-08-15 as OBSOLETE — the 2026-05-10 33-commit divergence is ancient history — the ADR-011 PG cutover (2026-06-02, `docs/runbooks/adr011-registry-pg-cutover.md`) made gmk track origin/main, and the cherry-pick candidates shipped separately (e.g. model_id_filter via PR #158). → WORKLOG 2026-08-10 (close-week pointer)**
- [x] ~~**Apply `gmk-revalidations-persist-fix.patch`**~~ standalone if you opt against full reconciliation. File at `.claude/handoff/2026-05-10/gmk-revalidations-persist-fix.patch`. End-to-end validated 2026-05-10 19:26 UTC by writing row id=1 to gmk's `model_revalidations`. **CLOSED 2026-08-15 as OBSOLETE — mooted the same way as the reconciliation item above — gmk has tracked origin/main since the ADR-011 cutover (2026-06-02); a 2026-05-10 patch file against that era's tree is dead. → WORKLOG 2026-08-10 (close-week pointer)**
- [ ] **Stream 8 go/no-go** — `Position.domain required` boundary refactor (124+ Position constructor sites + ~108 test patches). The reconciled plan called it OPTIONAL. Defer until a specific bug warrants the tightening, OR ship as a discrete day-of-work refactor.
- [x] **Branch hygiene cleanup** — verified 2026-05-16: zero `worktree-agent-*` branches remain on local OR origin (`git branch -a | grep -c worktree-agent- = 0`). Already cleaned by an intermediate session. No further action.
- [x] **V1 retrain drift audit** — root cause confirmed: FMP `/stable/ratios+key-metrics?period=quarter` was Premium-gated, dropping core fundamentals (`fcf_yield`, `dividend_yield`, `book_value_per_share`, `earnings_surprise_avg`) to NaN and pruning them out of the trained model. Fixed at `8ab57970` (switch to `period=annual`); verification model `equities_v9_20260510_fmpfix` (`d9a763b1`, registered 2026-05-11) retrained at IR **1.44** (+36% vs v7), Hit **98.7%** (+9pp on the 89.9% v7 baseline). `SIBYL_FUNDAMENTALS_SOURCE` env-var override was scoped but not shipped — the fix is code-only and works without it. **Open follow-up (operator):** promote `equities_v9_20260510_fmpfix` from `candidate` → `shadow_production` or run the soak in parallel with v8c — not auto-promoted because the candidate gate doesn't fire on a 1-of-4 candidate cohort.

---

## Conventions

- Source of new items: every session-closeout PR adds a section here with backlinks to the SESSION_LOG entry + auto-memory note that captured the context. The next session reads TODO bullets and dives back into the source docs as needed.
- One-glance scannable: each bullet is one operator action with enough context to know "what does shipping this look like". Detail lives in the linked sources, not here.
- Preserve audit trail: when a TODO ships, mark it `[x]` and add a `→ shipped via PR #N` annotation, don't delete. Move to the bottom under `Closed` after a few sessions if the file gets long.

---

## Closed

(none yet)
