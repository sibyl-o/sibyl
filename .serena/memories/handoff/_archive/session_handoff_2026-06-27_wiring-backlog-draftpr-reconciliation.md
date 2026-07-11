# Reconciliation — 63-item wiring backlog × 4 draft PRs × consolidated TODO (2026-06-27)

**Purpose:** durable store of the verified reconciliation so it isn't re-derived. All claims verified
against `origin/main` this session (local `main` was 53 commits behind: HEAD `91365d54` vs origin
`cb78b4c9`). Evidence came from 2 workflows (24-module wiring verify + 12-agent draft-PR analyze→refute)
+ an expert panel (Gemini + Claude; OpenAI was 401 at the time → since fixed + upgraded).

Source docs on origin/main: `docs/wiring_backlog.md` (63 DARK_FORGOTTEN, #1046), `docs/wiring_todo_ranked.md`
(re-ranked, #1057), `configs/wiring_baseline.json` (curated classifications), memory
`reference_wiring_audit_guard.md`.

---

## A. The 63-item backlog, bucketed against recent PRs

| Bucket | Count | Items | Disposition |
|---|---|---|---|
| ✅ Closed by PRs | 2 | `data_quality` (#1058, monitor-only), `earnings_drift` serving-skew (#1070/#1071) | Done — verified live |
| 🔴 Verified REDUNDANT → skip + reclassify | ~11 | `execution_auditor`, `trading_validator`, `shap_monitor`, `vrp_regime`, `adaptive_aggression`, `market_router`, `paper_state_db`, `transaction_cost`, `tca`, `unix_runner`, `kyle_lambda`(exec) | Don't wire — covered by a wired alternative |
| 🟢 Genuine wire — DO | 1 | **`correlation_stress`** | Real risk-gate gap (M) |
| 🔄 Flywheel-feed (don't hand-wire) | ~8 | `alpha_orthogonalizer`, `fundamental_momentum`, `iv_skew_signal`, `technical_fetcher`, `forecast_dispersion`, `calendar_overlay`, `ibs_calculator`, `boltzmann_kelly` | Route to equities tournament |
| ⏸️ Defer — paper-domain $0 | ~18 | crypto/MLB/NHL/weather/shared extractors (`news_sentiment`, `sabermetrics`, `skill_xgoals`, `weather_mm`, …) | Wire only on ADR-004 live promotion |
| ⏸️ Defer — infra-gated | ~19 | cross-exchange arb / options-broker / DL-pipeline / multi-venue / microstructure (`latency_arb`, `option_intent_ports`, `greeks_stress`, `hawkes_mm`, `autonomy_gates`, `explain_downstream`, …) | Blocked until infra lands |
| 🚫 Data-blocked / archive | ~4 | `biomechanics`, `pitch_sequence` (Statcast not persisted), `buy_dip_analysis` (negative-result) | Mark deferred |

**Headline:** the list is ~resolved by **triage, not wiring** — of the 24 highest-value items verified,
only **`correlation_stress`** is a genuine "wire it now."

**★ NEXT-5 refinement:** #1 value_portfolio ✅ done (#1071), #2 festina NAV ✅ done (#1072), #5 `tca` →
**SKIP** (festina net-of-cost TCA #1019 already covers the primary path; `PostTradeTCA` has no live consumer).

---

## B. The 4 draft PRs — verdicts (panel + 8 adversarial verifiers, all CONFIRMED unless noted)

| PR | Verdict | Finding (file:line proven on the branch) | Maps to |
|---|---|---|---|
| **#1078** feature-starvation enforce | 🔴 **REVISE — dead gate** | PR body claims it added `enforce_feature_starvation: bool=True` to config — **it didn't**. `git grep` = 1 hit (the `getattr(...,False)`); no config field exists → gate is **unreachable dead code**. *As-intended* it'd be default-True fail-closed → dormant-book hazard (siblings `enforce_vpin`/`flash_crash` default **False**). **No gate test.** | EXTENDS #1061 / P0 #2 |
| **#1079** DriftGate→retrain | 🔴 **HOLD — guaranteed no-op** | `RETRAIN ∉ ResearchQueue.VALID_KINDS` → `enqueue()` raises `ValueError` on its first line → swallowed by the PR's own try/except → **0 tickets ever**. Test **mocks the queue** → false-green. *Idea sound + NOT redundant* with anomaly_router (that's PSI-drift→HYPOTHESIS; calibration-drift→ticket genuinely unwired). | CLOSES flywheel drift→retrain |
| **#1080** data-quality halt | 🔴 **SPLIT — dormant-book detonator** | `is_halted("data_quality")` in kill-switch Layer-1 is **unscoped** — an **equities-only** scanner @5% hourly writes a halt that blocks **ALL** domains (crypto/nfl/mlb/nhl/weather/econ/futures) paper+live + blocks `sibyl run`/`train`. Persistent equities fault → indefinite cross-domain dormant book. Default-ON, no bypass. 23 files / 8 concerns. **Could not refute.** | EXTENDS #1058 monitor→enforce |
| **#1077** curated playbooks | 🟢 **MERGE (after nit)** | "Unreachable equities entry" claim **REFUTED** — `sibyl-paper-equities` LiveTrader (domain=equities, `enforce_kill_switch`, dd=0.20, PgEventBus) *does* reach KSI. Read-only advisory, fail-soft, ~zero risk. | flywheel hygiene (orthogonal to 63-list) |

**None of the 4 touch `correlation_stress`** — the one genuine wire still open.

### Independent code findings (severity)
| # | Finding | Sev |
|---|---|---|
| #1078 | Fail-closed gate ships with **NO test** (+20/-0); sibling #1080 tests its gate — inconsistent | HIGH |
| #1078 | `getattr(config,…,False)` vs body's claimed default-True — real default depends on whether the field exists; duck-typed/legacy config → fail-OPEN. Pick one | MED |
| #1078 | Process-locality: `get_counter()` is per-process. Likely a non-issue on the live path (LiveTrader scores+risk-checks in one process) but **verify** — cross-process scorer → gate blind | HIGH→verify |
| #1080 | Latching halt's clear path is a single scheduled run → **TTL/auto-clear watchdog + alert-on-halt** required or it hangs the system indefinitely | CRITICAL |
| #1080 | 23 files / 8 concerns — unreviewable; mixes a CRITICAL safety gate with R-strategy alpha, beta-hedge, CI-retry → **split** | HIGH |
| #1080 | `_check_kill_switch` fails **open** on read error (try/except→None→continue). Defensible as Sibyl fail-soft, debatable for a "kill switch" | MED-design |
| #1079 | Redundancy w/ anomaly_router → **not** redundant (different signal); but the enqueue is dead (see verdict) | resolved |

---

## C. Unifying diagnosis

The operator's loss-prevention instinct is **right and on-target** (attacks the #1 damage class: silent
degradation). But execution repeats three avoidable patterns: **(a)** PR body claims ≠ diff reality (dead
gates), **(b)** tests that mock the failing path (false-green), **(c)** fail-closed enforcement defaulting
ON / global-scoped during a soak whose flywheel **starves on a dormant book**. The recurring real damage is
silent failure — and an over-eager fail-closed gate *creates* the dormant book it claims to prevent.

---

## D. Consolidated TODO (how to go from here)

**P0 — make the two "loop-closing" PRs actually close the loop:**
1. **#1079:** add `"RETRAIN"` to `ResearchQueue.VALID_KINDS` **+ wire a consumer** (autopilot retrain
   trigger — no-op without it) + **un-mock the queue in the test** so `VALID_KINDS` is exercised.
2. **#1078:** actually add `enforce_feature_starvation` to `RiskManagerConfig`/`TraderConfig` **default
   False** (match `enforce_vpin_gate`/`enforce_flash_crash`); add the **missing gate test** incl.
   config-absent fail-open + 300s self-heal; keep #1061 observe-only as soak default; add a
   **"would-have-blocked N" shadow counter**; flip to enforce only after the soak shows ~0 FP rate.

**P0 — de-risk #1080 before any merge (split along the seam):**
3. **A. data_quality halt [CRITICAL, rework]:** scope the key **per-domain** (`data_quality:{domain}`),
   default **OFF/observe** during soak, add a **TTL / auto-clear watchdog + alert-on-halt**, scope the
   *writer* per-domain (no equities-only data writing a global halt).
   **B. per-domain strict preflight + routing_health:** the *correct* P0 silent-degradation work
   (per-domain, loud-fail) — promote it.
   **C–G.** Statcast schema-raise · R-strategy promotion wiring · beta-hedge sleeve · playbook recompute ·
   KSI CI-retry loop — independent, merge on own merits.

**P1 — finish the genuine 63-list work:**
4. **Wire `correlation_stress`** → `CorrelationShockTester` into `PositionLimitChecker`/`RiskManager`,
   opt-in `correlation_stress_enabled` (default off), human review (touches the live gate).
5. **Domain silent-degradation triage** (MLB scores 0.5 every contract on empty context) — partially
   delivered by #1080-B; finish via `FeatureHealthChecker` loud-fail.

**P1 — backlog hygiene:**
6. Reclassify the ~11 verified-redundant modules in `configs/wiring_baseline.json` →
   `DARK_DEFERRED`/`WIRED_FP`, each annotated with its superseding module + a one-line docstring note;
   `just audit-wiring --update-baseline`. Converts "63 mysterious gaps" → "1 gap + documented decisions."

**P2/P3 (carry-over):** flywheel-feed the ~8 equities alpha candidates (let the tournament's IC-vs-v7 gate
decide, don't hand-wire); document-defer the paper-domain / infra-gated / data-blocked clusters in the
baseline (explicit "deferred until X," not silent debt). **Real performance lever remains deployment
(ADR-020 live-routing).**

**Cross-cutting — institutionalize the enforce-gate discipline (prevents this whole class):**
7. Pre-merge checklist for any new risk gate: *observe-first + shadow counter → default-OFF opt-in →
   per-domain scoping → TTL/watchdog for any latching halt → alert-on-halt → a test that exercises the
   REAL gate (not a mock) incl. the config-absent fail mode.* Worth a `docs/` note or a `just` lint.

**Merge order:** #1077 (now, after nit) → #1079-fixed → #1078-fixed (default-off/observe) →
#1080-split (B–G mergeable; A reworked).

---

## E. Key insights
- **Adversarial verification > expert opinion for "does it actually work."** The panel debated whether
  default-True was safe during soak — moot, because the refute-biased subagents found #1078's gate and
  #1079's ticket are **unreachable dead code**. Reading the branch with intent-to-refute catches "the
  config field the PR body claims to add was never added."
- Both dead no-ops are the **same failure mode** the system keeps hitting: swallowed exception + a test
  that mocks the failing path (false-green) — the festina-`json` / gkx-tz class.
- Binding constraint = **deployment**, not module-wiring; loss-prevention > speculative paper alpha.

## F. Open / next actions
- **correlation_stress** is the single untouched genuine wire.
- Pending: execute P0/P1 in a worktree off `origin/main`; optionally post per-PR findings as review
  comments on #1077–#1080; re-run the (now 3-provider) expert panel after the MCP reconnect.
- Related memory: `reference_wiring_audit_guard.md`. Expert-panel upgrade: `tools/mcp-expert-panel/server.py`
  now uses gpt-5.5/gpt-5.3-codex/gemini-3.1-pro-preview/grok-4.3/deepseek-v4-pro at max reasoning.

---

## G. Expert-panel review — 4 models (2026-06-27)

Panel: Gemini-3.1-pro + OpenAI gpt-5.5 + Grok-4.3 + DeepSeek-v4-pro, high reasoning, one `panel_consult`.

**Convergence (all 4):** #1078 REVISE (don't merge dead code — the next dev may "complete" the missing
config field as default-True → overnight dormant-book), #1079 fix-before-merge (the **swallowed exception**
is the real sin, not just the bad kind), #1080 needs rework (SPLIT minimum; Gemini+Grok lean REJECT/rewrite),
#1077 MERGE. Merge order roughly right; #1077 first.

**8 sharpenings the panel added (several I underweighted):**
1. **#1080 SPLIT is necessary but NOT sufficient.** The halt must **never block the control plane**
   (`sibyl run`/`train`/settlement ingestion/diagnostics/queue consumers = the recovery tools — blocking
   them disables your own fix path). Scope the **writer AND reader** per-domain **and per-env (paper/live)**;
   **latch-with-cooldown** (not re-trigger every hourly scan) + TTL + auto-clear + alert + an **emergency
   override**. Treat #1080-A as a rewrite, not a tweak.
2. **Ban blanket exception swallowing** (not just fix the kind): alert on swallowed `enqueue` errors; a lint
   against bare-`except` in risk/queue paths. The `try/except` that hid #1079 will hide the next bug too.
3. **ADD a liveness / dormant-book watchdog** (OpenAI — the missing half): alarm when orders/fills/
   settlements/queue-tickets drop to **zero unexpectedly per domain/strategy**. The checklist *prevents* bad
   gates; you also need *detection* when prevention fails. (Generalizes the festina dormancy-check #999/#1000
   cross-domain + to the settlement/queue layer.)
4. **Schema-validate config (Pydantic)** — replace `getattr(config,…,False)` / dict gate lookups so a
   config-absent/typo **fails loud at startup**, killing the #1078 footgun class systemically.
5. **Mandatory observe-soak DURATION + sunset date** (DeepSeek/Grok) — "observe-first" without a mandated N
   weeks + explicit flip criteria either never flips or flips under pressure; the shadow counter becomes
   another ignored metric.
6. **Sequencing fix** (Grok): land the **per-domain scoping infra (#1080-B preflight/routing_health) BEFORE
   #1078's gate**, so the starvation gate is per-domain from the start (else it's global too).
7. **correlation_stress = scope creep right now** (Gemini): don't wire a NEW gate while fixing 3 broken ones
   — sequence it AFTER the PR fixes.
8. **RETRAIN idempotency/dedupe/rate-limit + a real un-mocked consumer-dequeue test** (OpenAI/DeepSeek) — so
   drift can't spam retrains/train on garbage, and the consumer wiring isn't deferred post-merge because a
   mocked test goes green.

**Revised merge order:** #1077 → #1079-fixed (+ban swallow, real consumer, idempotency) → **#1080-B
(per-domain scoping infra)** → #1078-fixed (now per-domain, default-off, soak duration) → **#1080-A
(halt rewrite: control-plane-safe, per-domain+env, cooldown+TTL+alert+override)** → correlation_stress (after).
Plus: Pydantic config validation + a cross-domain liveness watchdog as their own work items.
