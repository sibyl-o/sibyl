# ADR-021 — Measurement-First Flywheel

**Status:** Accepted · **Date:** 2026-06-28 · **Supersedes the optimistic framing of ADR-005 (autonomous learning)**

## Context

A 19-agent internal code audit (2026-06-27) plus a 4-model external panel (Gemini/OpenAI/Grok/DeepSeek)
reached a unanimous verdict on the autonomous learning flywheel:

> **It is a paper-research wheel disconnected from the axle.** The *research half* genuinely spins
> (synthesizer → computable feature-addition → train a real LightGBM challenger on-demand → walk-forward
> rank-IC + Deflated Sharpe). The *self-monitoring, actuation, and measurement halves are broken or absent.*

**The keystone finding (this is where we focus):**

> There is no longitudinal, settled-outcome, cost-adjusted, regime-aware production-quality series anywhere.
> Every "improvement" number is a point-in-time train score or paper PnL conflated with skill. Anyone
> claiming it's getting smarter is reading a backtest. **Until the scoreboard exists, "smarter" is
> unfalsifiable.**

Supporting evidence: `ModelPerformanceMonitor` (the one component built for rolling settled-outcome
accuracy/Brier) is dead code ("EXPERIMENTAL — NOT WIRED", `monitoring/model_performance.py:57`, zero
`.subscribe()` sites); 6 of 7 domains never write `rolling_ic.jsonl` (portal returns `not_tracked`); the
DSR overfitting gate auto-passes because `n_obs`/`n_trials` are never emitted; IC is pooled across regimes;
99% paper means all PnL is non-adjudicated.

## Decision

**Measurement-first.** Build the production-quality scoreboard as the keystone **before** wiring any
actuation. Two hard sequencing rules from the external panel (independently raised by Gemini + OpenAI):

1. **Measurement before actuation.** Do NOT let the corrected auto-promoter start promoting on top of an
   auto-passing DSR gate and pooled paper IC — that autonomously promotes noise. Fix the dead pipes as
   *hygiene*, but keep the axle disconnected (shadow-gated) until the scoreboard is real.
2. **Deactivate, don't delete.** The self-defeating and cosmetic machinery is silenced behind default-OFF
   flags / unwired construction, not removed — reversible, and the code stays for later revival.

**Sequence:** Phase 0 (stop bleeding + deactivate) → Phase 1 (the scoreboard) → Phase 2 (real eval) →
Phase 3 (learning policy) → *only then* actuation (shadow→live, human-gated).

Full audit + panel transcript archived alongside this ADR rationale (session 2026-06-27/28).

---

## Phase 0 — Stop the bleeding + deactivate cruft (cheap; do first)

Each item is an independent, reversible, default-OFF/unwired change with a test. **Nothing is deleted.**

| # | Change | Type | Audit ref | Acceptance |
|---|---|---|---|---|
| P0-A | **Restore the `alpha_decay` self-monitoring trigger** — add `_ensure_anomaly_subscriber()` to the alpha-decay watcher `main()`, copying its working sibling (`regime_refresh` `_ensure_anomaly_subscriber`). | FIX | flagship ADR-002 "v7 rank-IC < 0.08 for 2 quarters" revisit trigger emits **zero** tickets — oneshot never sets the subscriber singleton | Watcher emits a ticket on a synthetic decay event; unit test asserts subscriber registered. |
| P0-B | **Fix the tournament promotion mis-key** — promote the *trained challenger artifact*, not `spec.parent_model_id` (`tournament.py:790/853`). **Keep shadow-gated** (no live). | FIX | a winning equities variant currently re-promotes the incumbent v7 | Test: challenger wins → challenger artifact promoted; incumbent wins → no-op; missing artifact → hard fail. |
| P0-C | **Make the DSR / overfitting gate fail-closed** — emit `n_observations` + `n_trials` from `_run_equities_walk_forward` (`retrain_loop.py:535`); missing inputs **fail**, not auto-pass; promote PBO to gating when `n_trials>1`. | FIX | gate silently auto-passes → false statistical rigor | Test: missing n_obs/n_trials → gate fails closed; present → real DSR computed. |
| P0-D | **Quarantine the Hermes self-improving machinery** — gate auto-deprecation OFF and make it fail-safe (never deprecate while `MAX(times_succeeded)==0` store-wide); gate skill-export OFF; keep only the two real retrieval→LLM-prompt injections (KSI, architect). Behind a default-OFF flag; **code retained.** | DEACTIVATE | `record_application` only ever writes `'pending'` (no resolver) → `success_score` frozen 0.0 → auto-deprecation garbage-collects *used* playbooks; skill-export exports nothing | Test: an applied-but-unresolved playbook is NOT deprecated; auto-deprecation + skill-export are no-ops unless the flag is on. |
| P0-E | **Demote LLM free-association from "the exploration policy" to one candidate source** — flag-gate it so the (future Phase-3) bandit can subordinate it; disable the alphabetical-next-unused sweep as the driver. Keep the LLM as a *source*. | DEACTIVATE | challenger selection = LLM free-association + alphabetical sweep; no exploit-what-won loop | Flag exists; LLM remains a source; alphabetical-sweep-as-policy off by default. |
| P0-F | **Silence the misleading learning-loop surface** — (a) remove `SENTIMENT_LABEL` + `ADVERSARIAL_VALIDATION` from `VALID_KINDS` (`queue.py:49-50`; zero producers/consumers); (b) stop *constructing* the dark `PCADriftDetector` + `AutoencoderDriftDetector` in prod wiring (no producer writes their inputs) — keep classes + tests; (c) replace the fake hardcoded `psi: 0.31` (`online_feature_selection.py:362`, `drift_detector.py:97`) with a real PSI or a `severity="unknown"` sentinel — stop tricking the router's `>0.3` gate. | DEACTIVATE | cosmetic/dark/lie surface that inflates the "drift stack" + misleads the analyst | Kinds rejected on enqueue; detectors not constructed in the default factory; psi value is real-or-sentinel, never the magic constant. |
| P0-G | **Honest re-labeling** — docs stop calling it a "learning flywheel"; describe current state as "a research-generation + challenger-evaluation system with incomplete actuation and measurement." | DOCS | "the marketing of learning with the mechanics of slow self-destruction" | CLAUDE.md / ADR-005 / SESSION_LOG framing corrected. |

Also (small, optional this phase): **P0-H** — per-ticket-kind backlog/staleness alarm so a dead consumer
(alpha_decay, a 401'd claude cron) surfaces instead of piling `queued` silently; **P0-I** — stop the daily
HYPOTHESIS materializer terminal-FAILing non-equities/arxiv tickets before the Tue/Thu cron reads them.

---

## Phase 1 — THE SCOREBOARD (the keystone)

Build the thing whose absence makes "getting smarter" unfalsifiable.

- **P1-1 — Alpha Event Ledger** (OpenAI's framing). An immutable, event-sourced record: every
  prediction/recommendation logs `prediction_id, ts, domain, market_id, contract_id, horizon,
  model_version, challenger_id, feature_set_id, regime_id, signal_score, predicted_prob,
  recommended_action, size, price_at_decision, spread/liquidity, fee/slippage assumption` — and every
  settlement **joins back** (`settled_outcome, settlement_ts, realized_return_after_costs, brier,
  log_loss, ic, calibration_error`). Provenance/identity is the spine — the P0-B mis-key was a *symptom*
  of sloppy artifact identity. **No prediction without an ID; no outcome without a join.**
- **P1-2 — Wire `ModelPerformanceMonitor` (or successor) as a SettlementBus subscriber** persisting
  per-deployed-model **rolling rank-IC + Brier + calibration with bootstrap CIs for ALL 7 domains**
  (`rolling_ic.jsonl` written everywhere; portal stops returning `not_tracked`).
- **P1-3 — Execution-faithful outcomes** (DeepSeek/Grok). The series must be grounded in realistic fills:
  a real-fill replay (next-bar/slippage/spread/fees/liquidity) or a tiny live sleeve — *not* idealized
  paper. Paper PnL is diagnostic, never a skill claim.
- **P1-4 — Prediction-market-appropriate metrics** (OpenAI). Rank-IC alone is insufficient — a model can
  have good rank-IC and be untradeable. Track calibration / Brier / log-loss / **edge-vs-market-price** /
  realized-return-after-costs, by `time-to-resolution` bucket.
- **P1-5 — The ADR-002 decay gate reads the new series** (rolling settled IC < 0.08 for 2 quarters), not a
  wall-clock-aged training-time `metrics.json`. Closes the loop opened by P0-A/P0-C.

**Falsification test once P1 exists:** "rolling production IC, regime-adjusted, with CI, trending up over
2 quarters across domains" = getting smarter; flat-within-CI or down = not. Today that sentence is
unanswerable because the series does not exist.

---

## Phase 2 — Real evaluation harness

- **P2-1 — Purged walk-forward CV + embargo** around event windows; a never-touched **lockbox holdout**
  the research loop cannot see.
- **P2-2 — Multiple-testing control** — real DSR (`n_obs`/`n_trials` from P0-C), PBO gating, and a **trial
  registry** (pre-register each hypothesis: feature family, mechanism, window, success/failure metric,
  min sample). The LLM generates endless hypotheses → without MTC the tournament selects noise.
- **P2-3 — Regime stratification** — no `regime` appears anywhere in tournament/retrain/overfitting code
  today. Label regimes (HMM / rolling vol) and evaluate IC significance **per regime**, with hierarchical
  shrinkage so small samples don't fake certainty.
- **P2-4 — Opportunity-set logging** — log *skipped* opportunities + propensities, not just taken trades,
  so we can distinguish good abstention from missed edge from cherry-picking (and enable later off-policy
  evaluation). Re-examine whether the frozen **v7 anchor** is itself overfit, and whether the 4-week
  streak gate (selects lucky runs) should become a longer risk-adjusted holdout.

---

## Phase 3 — The mechanism that actually *learns*

This is what makes hypotheses improve over time — the real "agentic learning," replacing LLM free-association.

- **P3-1 — Exploration policy: a multi-armed bandit** (Thompson sampling / UCB) over **feature families**,
  rewarded by OOS regime-adjusted IC from the Phase-1 series. Conservative posterior, high promotion bar
  (operator prefers slower/higher-conviction). LLM stays as *one* arm/candidate source.
- **P3-2 — Credit assignment** — connect a specific feature-choice/change to a *measured* downstream
  outcome: OOS SHAP / permutation importance over time, or diff-in-diff / synthetic-control per change,
  aggregated by feature family → feeds the bandit's posterior. This is the root fix beneath both the
  Hermes write-only loop and "thin selection learning."

**Hermes / procedural memory verdict (unanimous):** wrong paradigm for this domain (quarter-latency,
unsolved credit assignment, paper outcomes). It is *deactivated* in Phase 0, not deleted. Revival, if ever,
is **after** Phase 1-3 and only as *research-process SOP memory* (leakage/promotion checklists), never
alpha memory. The real learning loop here is **measurement-grounded bandit + credit assignment.**

---

## Only then — actuation

Shadow→live with a human gate, a canary allocation contract (small notional, pre-declared kill criteria),
and shadow-vs-live reconciliation. The flywheel terminates in observability today and earns $0 by
construction; connecting the axle is the *last* step, after the speedometer is trustworthy.

## Consequences

- Slower to autonomous action, by design — we buy falsifiability and stop promoting noise.
- The framing of ADR-005 (autonomous learning) is corrected to "measurement-first"; ADR-005's revisit
  triggers now have a real series to read (P1-5).
- A large amount of advertised-but-inert surface (procedural memory self-improvement, dark detectors,
  cosmetic kinds) goes quiet — the system becomes smaller and more honest before it gets smarter.
