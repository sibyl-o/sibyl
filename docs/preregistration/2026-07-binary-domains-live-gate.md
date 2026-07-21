# Pre-registration — Binary-domain live-gate bars (mlb / nfl / nhl / economics)

**Filed:** 2026-07-21, in the same PR (WS1 PR-3) that CREATES the challenger
data flow (cohort → alpha-ledger mirror) — i.e. provably **before any pairing
data existed**. No paired challenger-vs-incumbent ledger row for these domains
predates this document.

**Status:** LOCKED at merge (the squash commit of WS1 PR-3). Amendments are
forward-only, appended in §5 before the amended parameter's data is seen.

## §1 What is being pre-registered

The per-domain thresholds of the ADR-021 Layer-1 live-settled confirmation
gate, as consumed by `autopilot/live_confirmation.py` for the binary ledger
domains, and frozen per-trial into `promotion_trial_registry` (migration 044)
at shadow-promotion time.

* **Metric:** per-contract **Brier** on settled binary contracts, paired
  challenger-vs-incumbent from `alpha_event_ledger`
  (`binary_paired_comparison_ledger`). Lower is better; delta = incumbent −
  challenger (positive = challenger better).
* **Unit:** one settled contract per `event_ticker` (event-deduped — the
  Kalshi two-sided listing must not double-count one game), both identities
  pre-game: the incumbent row is game-start-guarded at record time; the pair
  is admissible only when `challenger.predicted_at <= incumbent.predicted_at`
  (equal-or-earlier information set — the lookahead-fairness predicate).
* **OOS window:** `predicted_at >= registered_at AND settled_at >=
  registered_at` — the trial confirms only on evidence that post-dates its own
  registration.

## §2 Per-domain bars (Brier units)

| domain    | mode     | min_n | superiority_n | epsilon_degradation | margin | max_mismatch_frac | cadence rationale |
|-----------|----------|-------|---------------|---------------------|--------|-------------------|-------------------|
| mlb       | advisory | 50    | 150           | 0.02                | 0.01   | 0.5               | ~12-15 games/day in season; floors reachable ~1-2wk |
| nhl       | advisory | 50    | 150           | 0.02                | 0.01   | 0.5               | ≈ MLB cadence in season |
| nfl       | advisory | 50    | 100           | 0.02                | 0.01   | 0.5               | weekly (~16 games/wk, ~285/season); ≈3wk/6-7wk — panel raised from 30/60 (a 2-week sample is dominated by one weather weekend) |
| economics | advisory | 20    | 40            | 0.02                | 0.01   | 0.5               | sparse scheduled releases; higher floors would never decide in-trial |

**CI method (locked with the bars):** the delta CI is a **settle-date cluster
bootstrap** — same-day games are cross-sectionally correlated and an iid
bootstrap would understate the CI (panel consensus). A single-cluster sample
is uncomputable → `low_sample` → INSUFFICIENT. Trials whose registration is
older than 365 days are refused (re-register) — no unbounded evidence windows.

Epsilon/margin are the crypto-lineage conservative placeholders (Brier units),
NOT calibrated claims — calibration happens on the advisory soak (see §4).

## §3 Mode discipline

All four domains start **advisory** — the verdict is computed, logged, and
attached to every canary decision, but never blocks or causes one. This
mirrors the crypto path (advisory soak → operator-reviewed flip to mandatory).
Flipping any of these to `mandatory` is an operator action requiring: (a) ≥1
full trial's advisory verdicts reviewed against realized outcomes, (b) an
amendment in §5. Note the WS1 PR-2 interaction: even in advisory mode, a
PASSING confirm autonomously advances `shadow_production → paper_active`
(Edge A) — that edge keys on the verdict itself, not the mode; these bars
therefore govern paper-tier advancement from day one and deserve the same
pre-registration discipline as a binding gate.

## §4 What would falsify these bars

* Advisory soak shows epsilon=0.02 admits challengers that are materially
  worse on realized Brier over full trials → tighten via amendment.
* n floors prove unreachable inside a typical trial lifetime (off-season,
  starved settlement stream) → per-domain floor amendment, never a silent
  config edit.

## §5 Amendments (forward-only)

*(none)*
