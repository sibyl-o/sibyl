# ADR-021: Measurement-First Flywheel (Honest Re-Labeling + Phase 0 Cleanup)

**Date:** 2026-06-28
**Status:** Proposed
**Builds on:** ADR-005 (Autonomous Multi-Domain Learning Fan-Out, 2026-05-10), ADR-020 (Minimal Defensible Equities Live-Routing Path, 2026-06-20)
**Corrects the framing of:** ADR-005 (the "the learning loop is autonomous / the flywheel actually runs unattended" posture)

## Context

ADR-005 codified a "learning posture" in which a closed event-driven loop — settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow — "runs autonomously" and "actually runs unattended." That framing was aspirational and is now marketed as fact in `CLAUDE.md`, `README.md`, and the dashboard ("autonomous learning flywheel"). A first-hand audit of the loop (2026-06-28) found the framing **overclaims what the code does**.

What the loop actually is today: **a research-generation + challenger-evaluation system with incomplete actuation and measurement.** The generative half is real — research scout, synthesizer, ResearchQueue, per-domain tournaments, walk-forward IC/DSR scoring, and auto-promote-to-`shadow_production` all exist and run on cron. But the two halves that would make it a *closed, value-producing* flywheel are broken or absent:

1. **Actuation is incomplete.** Auto-promotion flips a registry **label** (`shadow_production`), and — per ADR-020's grounded audit — **nothing in the live order path reads that label.** The entire production surface trades **paper**; the binding constraint on realized return is the deployment leg, not the model. Every upstream improvement the loop makes moves **$0** until a real order routes. The system **earns $0 by construction.**

2. **Self-monitoring / measurement is broken or absent.** ADR-005 §4 promised a `shadow_soak_metrics` table and a weekly drift verdict so a degrading shadow model "gets auto-demoted, not allowed to linger." In practice the soak/measurement half is partial: several domains have starved settlement streams (so tournaments score `ic=None n_obs=0` rounds), and the "is this challenger actually better in production?" measurement loop is not closed end-to-end. The loop can *propose* a better model but cannot *prove* it earned anything, because nothing it touches trades real money and the soak measurement is incomplete.

The net effect: Sibyl is described as a system that "gets smarter and trades on it," when it is actually a system that **generates and evaluates research challengers** while its actuation and measurement halves are unfinished. This is not a criticism of the generative machinery — it works. It is a correction of the **claim** about what the machinery accomplishes.

This ADR does **not** re-litigate ADR-005's engineering decisions. It (a) re-labels the system honestly so docs match reality, and (b) opens a **measurement-first** program: before adding more generative capacity, finish the measurement and actuation halves so the loop's output can be *measured* against realized (or at minimum, faithfully-simulated, fills-against-real-prices) outcomes.

## Decision

**1. Honest re-labeling (Phase 0, docs-only — this PR).** Correct the optimistic framing wherever it is asserted as fact:
   - `CLAUDE.md` — the ADR-005 "the learning loop is autonomous … runs without operator intervention" line and the "autonomous paper-trading flywheels" / "autonomous learning" claims become an honest description: a research-generation + challenger-evaluation system whose actuation (live routing) and measurement (shadow soak) halves are incomplete, earning $0 by construction, with a pointer here.
   - `docs/adr/005-*.md` — a status note recording that its optimistic framing is corrected by this ADR (append-only; ADR-005 is not rewritten).
   - `docs/SESSION_LOG.md` — a short honest entry.

   No code changes in Phase 0. The generative machinery and its tests are untouched.

**2. Measurement-first sequencing (later phases, out of scope for this PR).** Subsequent phases — each its own ADR amendment or PR — close the measurement and actuation gaps in priority order: faithful shadow-soak measurement (the ADR-005 §4 `shadow_soak_metrics` promise, actually closed), settlement-stream coverage for the starved domains, and the ADR-020 live-routing interlock that turns a `shadow_production` label into something the order path consumes. Until those land, the loop stays an *evaluation* system and is described as one.

## Consequences

**Positive:**
- Docs match reality. A reader no longer concludes that promoting a challenger earns money, or that the flywheel "runs unattended" producing value.
- The measurement and actuation gaps become *named work items* (this ADR's §2) instead of implicit assumptions buried in ADR-005's optimistic prose.
- Honest framing composes with ADR-020's grounded finding (the binding constraint is the deployment leg; everything is paper; $0 realized) — the two ADRs now tell the same story.

**Negative / Neutral:**
- ADR-005's aspirational language stays in-tree (append-only history) with a correcting banner, so a careless reader could still cite the old framing. Mitigation: the banner is loud and points here.
- "Re-labeling" risks reading as a downgrade of real work. It is not: the generative half is genuinely built and valuable. This ADR re-labels the *claim*, not the *capability*.

## Verification

```bash
# (a) CLAUDE.md no longer asserts the loop "runs without operator intervention" as fact,
#     and points at this ADR:
grep -q "021-measurement-first-flywheel" CLAUDE.md

# (b) ADR-005 carries the correcting status note:
grep -q "ADR-021" docs/adr/005-autonomous-multi-domain-learning.md

# (c) This ADR is indexed:
grep -q "021-measurement-first-flywheel" docs/adr/README.md
```

---

**Audit trail.** ADR-005 (May 2026) wrote down a learning *posture* the cron substrate was assuming. By late June the posture was being marketed as accomplished fact while the actuation and measurement halves remained unfinished and the surface still earned $0 (ADR-020). ADR-021 corrects the framing first (Phase 0, docs-only) and sequences the measurement-first cleanup that would make the original framing true.
