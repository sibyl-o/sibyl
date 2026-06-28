# ADR-005: Autonomous Multi-Domain Learning Fan-Out

**Date:** 2026-05-10
**Status:** Accepted
**Builds on:** ADR-004 (Multi-Domain Fan-Out, 2026-05-09)
**Fully supersedes:** ADR-002 §1, §3, §4, §5 (the "research-only for non-equities" framing)
**Preserves from ADR-002:** §2 (Equities v7 = canonical primary production) and the discipline patterns from §3 (already restated verbatim in ADR-004 §3).

> **Framing correction (2026-06-28, [ADR-021](021-measurement-first-flywheel.md)).** This ADR's optimistic posture — "the learning loop is autonomous," "the flywheel actually runs unattended," the §4 promise that a degrading shadow model "gets auto-demoted, not allowed to linger" — overclaims what the code achieves. A 2026-06-28 audit found the loop is a **research-generation + challenger-evaluation system with incomplete actuation and measurement**: auto-promotion flips a registry *label* that nothing on the live order path reads (so the surface stays 99% paper and the loop earns **$0 by construction**, cf. [ADR-020](020-equities-live-routing-path.md)), and the §4 shadow-soak measurement half is partial (starved per-domain settlement streams, no closed "did this challenger actually earn?" measurement). The generative machinery described below is real and runs; the *claim* that it constitutes a value-producing autonomous flywheel is corrected by ADR-021, which sequences the measurement-first cleanup. ADR-005 is preserved unaltered below as append-only history.

## Context

ADR-002 (2026-04-18) was a focusing decision that retired live production routing for everything except Equities v7 + Festina. ADR-004 (2026-05-09) lifted the equities-only restriction once the per-domain flywheel infrastructure shipped. ADR-003 (2026-05-02) added futures as a parallel overlay. The strategic picture is now intentionally multi-domain.

What hasn't yet been written down is the **learning posture**. Sibyl now has:

- Settlement → anomaly → research_queue → claude-routine → tournament → leaderboard → strict-gate promotion as a closed event-driven loop (`src/sibyl/learning/anomaly_router.py`, `anomaly_to_ticket.py`, `lessons.py`, `research/queue.py`, `research/tournament.py`, `scripts/weekly_lessons_synthesis.py`, the systemd-user timers under `deploy/systemd-user/sibyl-lessons-*`).
- 19 cron-scheduled claude routines invoking `claude --print` on Max-plan subscription auth (no API cost) — `deploy/claude-routines/crontab.txt`. The autonomy substrate.
- 7 per-domain `Tournament` instances registered (`src/sibyl/research/tournament_registry.py`). Auto-promotion is gated by DSR > 0.6, IC ratio ≥ 1.05 vs baseline, ≥4 consecutive walk-forward rounds, PBO < 0.10, AdvVal AUC < 0.65, plus an operator `/promote` Telegram sign-off.
- 15 deep-learning expert *trainers* in-tree (TFT, Mamba, iTransformer, KAN, WaveNet, ChronosLite, PatchTST, Diffusion, Transformer-XL, FinCast, GNN, TabPFN, +3) but **0/15 trained** in production. The DirichletStacker is intentionally disabled at `src/sibyl/domains/crypto/model.py:902-923` until ≥5 diverse experts ship.
- A PPO RL execution agent at `src/sibyl/execution/rl_execution.py` that is never called.

Today the flywheel runs autonomously only for equities and crypto. The other five domains (NFL, MLB, NHL, weather, economics) have wired tournaments but starved settlement streams. The operator `/promote` gate is the only remaining manual link before paper → live, but it gates ALL promotions including paper → shadow — which is over-aggressive for shadow soak, where no capital is at risk.

This ADR codifies the learning posture that the rest of the system has been quietly assuming.

## Decision

**1. All seven domains operate autonomous flywheels in paper.** The settlement → anomaly → ticket → tournament → leaderboard → promotion-eligibility chain runs continuously and independently for each domain. ADR-002's "research-only" framing for non-equities is fully retired. Each domain's promotion to live routing remains gated by ADR-004 §7's per-domain operator decision; ADR-005 changes nothing about how live capital gets allocated.

**2. Equities v7 + Festina remain canonical primary production.** ADR-002 §2 carries forward verbatim. Engineering attention budgets favor v7 features, v8/v9 challengers, the Festina executor, and the futures overlay from ADR-003. Other domains expand opportunistically as their settlement-stream learning identifies real edges.

**3. Discipline patterns from ADR-002 §3 remain mandatory for every domain that promotes to live routing.** Already restated in ADR-004 §3; reaffirmed here for completeness. Weekly cadence (or chosen-cadence) decision gate, conviction composite, shadow portfolio, run-stored artifacts, kill switch + drawdown monitor on PgEventBus, daily reconciliation.

**4. Autonomous shadow promotion replaces the operator gate for paper → shadow only.** A candidate model that passes all existing tournament gates (DSR > 0.6, IC ratio ≥ 1.05 vs baseline, ≥4 consecutive walk-forward rounds, PBO < 0.10, AdvVal AUC < 0.65, plus the ADR-004 §7 floors of 4-week paper soak and 100+ settlement events) is **auto-promoted to `status=shadow_production`** in `models/registry.json` with no operator approval required. The model then runs an additional ≥8-week shadow soak emitting hypothetical fills against the production prediction stream, tracked in a new `shadow_soak_metrics` table. Promotion from `shadow_production` to live routing — i.e., capital allocation — continues to require an explicit operator `/promote_from_shadow` decision. ADR-004 §7's promotion criteria are not relaxed for live; they are *extended* with a shadow tier in front.

**5. PPO RL execution agent and OCaml deep hedger NN training are explicitly deferred** until two preconditions are met:
   - ≥5 diverse DL experts trained and serving in at least one production model's prediction stack (calibrated probabilities, not raw point estimates), AND
   - Per-domain tournaments produce ≥100 settlement-conditioned scoring ticks (a rich reward signal across at least 3 of the 7 domains).
   Until then, the analytical Black-Scholes delta hedge stays as the OCaml execution baseline, and TradeExecutor cost models remain the equity/futures execution path. Revisit conditions are described in §Revisit triggers below.

**6. Cross-domain reasoning is a first-class autonomous routine.** A new `claude --print` routine (the "cross-domain tournament digest") reads each domain's leaderboard weekly and emits HYPOTHESIS tickets that span domains ("MLB drift coincides with weather regime change", "FOMC week distorts equity factor IR by X bp"). This is the seed of agentic reasoning over the lessons store; it is not by itself the agent. Real agentic planning over `lessons` remains a future ADR.

## Consequences

**Positive:**
- The discrepancy between ADR-002's research-only framing and ADR-004's operational reality is closed. Future readers stop colliding with the older framing every time they read `docs/adr/`.
- Paper → shadow becomes autonomous; the operator's per-week intervention budget drops from ~5 (review + `/promote` across multiple domains) to ~0.5 (only live capital decisions). The flywheel actually runs unattended.
- Calibration becomes a measurable, gated property: the DirichletStacker re-enable trigger ("≥5 diverse DL experts trained") is now the explicit precondition for PPO RL and deep hedger NN training. Sequencing is mechanical, not vibey.
- Five starved domains have a clear path to "feeding the flywheel" via ADR-005 §1 — the work item is "publish settlement events," not "rebuild infrastructure."

**Negative:**
- Auto-shadow-promotion means more models in `shadow_production` status drifting against the production stream. Mitigation: the `shadow_soak_metrics` table + weekly `claude --print` verdict routine make drift visible; a candidate that drifts past threshold gets auto-demoted to `experimental`, not allowed to linger.
- The cross-domain reasoning routine costs one `claude --print` call/week from the Max plan budget. Negligible given existing ~5/day cron load.
- ADR-002 is now meaningfully smaller than when it was written — most of its substance has migrated into ADR-004 + ADR-005. Risk: future readers under-weight the focusing decision it represented. Mitigation: ADR-002 is preserved in-tree with a louder banner, not archived.

**Neutral:**
- ADR-003 (futures overlay) is orthogonal to ADR-005 — futures expand the asset surface, ADR-005 expands the learning surface. They compose: futures candidates flow through the same per-domain tournament + shadow-soak pipeline.
- The OCaml DX engine remains a Greeks library AND an edge harvester on equity-option overlays per ADR-004 §5. ADR-005 doesn't touch that.

## Verification

```bash
# (a) ADR-005 referenced from ADR-002 header:
grep -q "ADR-005" docs/adr/002-festina-operating-discipline.md

# (b) CLAUDE.md no longer claims research-only for non-equities:
grep -c "Research-only" CLAUDE.md  # expect 0 in the Strategic Direction section

# (c) All 7 domains emitting settlement events into the flywheel:
docker exec sibyl-db-1 psql -U sibyl -d sibyl -c \
  "SELECT domain, count(*) FROM sibyl_events
   WHERE channel='settlement' AND created_at > now() - interval '14 days'
   GROUP BY 1 ORDER BY 2;"
# Expect 7 rows; any domain with count < 5 is the Stage 2 work item

# (d) Tournament substrate registers per-domain tournaments:
uv run python -c "from sibyl.research.tournament_registry import list_domains; print(sorted(list_domains()))"

# (e) Auto-shadow-promotion path (added in Stage 4 follow-on):
uv run python -c "from sibyl.research.tournament import auto_promote_eligible; \
  import inspect; assert 'target_status' in inspect.signature(auto_promote_eligible).parameters"
# Currently FAILS — added in Stage 4 implementation. Test re-runs green when shipped.

# (f) Deferred-decision precondition tracking — NOW DIVERSITY-ENFORCED (v1.2):
#   the §5 gate requires count>=5 AND the cohort's predictions be DECORRELATED
#   (mean pairwise Spearman < SIBYL_ADR005_DIVERSITY_MAX_CORR, default 0.95), so
#   five copies of one model no longer pass as "diverse". Implemented in
#   sibyl.learning.adr005_gate.evaluate_adr005_preconditions (reason
#   "insufficient_diversity"); the metric is sibyl.research.tournament.
#   cohort_prediction_correlation over data/validator_outcomes.jsonl. Fail-closed:
#   insufficient overlapping predictions → not diverse → gate holds (which also
#   enforces the "serving calibrated probabilities" half — a non-serving expert
#   has no predictions to correlate). Empirically the live v17 cohort is 0.987
#   (near-identical) → the gate correctly HOLDS until the cohort is decorrelated.
uv run python -c "import json; r=json.load(open('models/registry.json')); \
  dl = [k for k,v in r.items() if 'dl_expert' in v.get('tags', [])]; \
  print(f'DL experts trained: {len(dl)} / 5 needed (count); diversity gated separately')"
```

## PROMOTE auto-execution asymmetry

The `chat_actions` substrate supports six kinds — `HALT`, `GATE`,
`TRADE`, `PROMOTE`, `DEPRECATE`, `ALERT`. Five of them (everything
except `PROMOTE`/`DEPRECATE`) write a *pending* row and block the
producer until the operator confirms via Telegram. `PROMOTE` and
`DEPRECATE`, when emitted by `EquityTournament.auto_promote_eligible`,
deliberately do **not** block.

The path is:

1. Tournament's strict gate (IC ratio, deflated Sharpe, lead rounds)
   passes → registry mutation flips the challenger to
   `shadow_production` *immediately*.
2. `LessonsStore.write(kind='auto_promotion', caused_by_ticket_id=…)`
   records the decision (migration 023 closes the loop back to the
   HYPOTHESIS ticket that spawned the challenger).
3. `ChatActions.record_auto_executed(kind='PROMOTE', …)` inserts a
   chat_actions row with `status='consumed'` and `actor='auto:tournament'`
   so operators can scroll the portal's "Recent" pane and see what the
   tournament did overnight.

This asymmetry is intentional and load-bearing:

- **`paper → shadow_production` is autonomous.** The whole point of
  ADR-005 §4 is to lift the per-week operator intervention budget from
  ~5 to ~0.5; blocking on Telegram before flipping a challenger to
  shadow would re-introduce the very latency the ADR removed.
- **`shadow_production → live_routing` remains gated.** That step is
  not done by `auto_promote_eligible`; it requires the operator's
  `/promote_from_shadow` slash command plus the §7 criteria (4-week
  paper soak, 100+ settlement events, manual reconciliation). The two
  steps share a ticket-kind name (`PROMOTE`) but live at different
  trust levels.

**Implication for operators reading the dashboard:** rows with
`auto_executed=true` (chat_actions where `actor='auto:tournament'` and
`status='consumed'`) are *post-hoc audit trail*, not pending approvals.
The portal's chat_actions pane renders these with a distinct badge —
do not treat them as work-to-do. The auto-demote / 24h rollback path
inside `auto_promote_eligible` is the safety net if the shadow soak
turns up bad.

**Revert criterion.** If more than one `shadow_production` model in a
quarter ends up auto-demoted because the soak tracker missed obvious
degradation, the auto-promote-to-shadow gate is broken — revert §4 and
re-require operator approval at paper → shadow. (Tracked in §Revisit
triggers below.)

## Revisit triggers

- **Unfreeze PPO RL execution + deep hedger NN training:** once §5's two preconditions are both met. At that point write a focused ADR describing the rollout of the deferred pieces. *(This was done: the deep-hedger unfreeze was filed as ADR-006, since renumbered to [ADR-012](012-deep-hedger-unfreeze.md) — 006 now belongs to the v1.0 GA-readiness ADR.)*
- **Pull auto-shadow-promotion if drift detection fails its job:** if more than one `shadow_production` model in a quarter ends up auto-demoted because the soak tracker missed obvious degradation, the auto-promote-to-shadow gate is broken — revert §4 and re-require operator approval at paper → shadow.
- **Per-domain auto-demotion runaway:** if a domain produces ≥3 auto-demotions in a quarter, the tournament gates for that domain are mis-calibrated; pause auto-promotion for that domain pending a recalibration ADR.
- **ADR-002's own revisit triggers (Equities v7 Rank IC < 0.08 for 2 quarters, or new retail venue with inside-quote options fills) continue to apply independently.** Degradation of v7 alpha is grounds to reopen the broader strategic frame, not just §1.

---

**Audit trail.** ADR-002 was the right focusing decision in April. ADR-004 lifted its blanket restrictions once the infrastructure caught up. ADR-005 codifies the learning posture that the cron routines, settlement bus, and tournament substrate have been quietly assuming since the flywheel closed end-to-end on 2026-05-09. Future ADRs about agentic planning, RL execution, and deep hedger NN training reference this ADR's §5 deferral.
