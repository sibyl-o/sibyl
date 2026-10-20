# Architecture Decision Records

Each ADR captures one significant, hard-to-reverse decision and the reasoning behind it. They are append-only history: supersede with a new ADR rather than rewriting an accepted one.

## Index

| # | Title | Date | Status |
|---|-------|------|--------|
| [001](001-exception-discipline.md) | Exception Discipline | 2026-04-16 | Accepted |
| [002](002-festina-operating-discipline.md) | Festina Operating Discipline | 2026-04-18 | Superseded — read ADR-004 and ADR-005 first (§1, §3–§5 superseded by ADR-004) |
| [003](003-futures-overlay-layer.md) | Futures as Overlay Layer (ADR-002 Amendment) | 2026-05-02 | Accepted |
| [004](004-multi-domain-fanout.md) | Multi-Domain Fan-Out (supersedes ADR-002 §1, §3–§5) | 2026-05-09 | Accepted |
| [005](005-autonomous-multi-domain-learning.md) | Autonomous Multi-Domain Learning Fan-Out | 2026-05-10 | Accepted |
| [006](006-v1.0-ga-readiness.md) | v1.0 GA Readiness Criteria | 2026-05-16 | Met — v1.0.0 cut 2026-06-15 |
| [007](007-ocaml-quant-kernel-transport.md) | OCaml Shared Quant Kernel — Transport | 2026-05-29 | Accepted (A0 + A2 shipped) |
| [008](008-r-statistical-service.md) | R as a Statistical Service (warm worker) | 2026-05-29 | Accepted (B1 worker shipped) |
| [009](009-xlang-differential-testing.md) | Cross-Language Differential Testing Discipline | 2026-05-30 | Accepted (NN + BS parity shipped) |
| [010](010-crypto-pricing-migration.md) | Crypto Pricing Migration to the OCaml Kernel (Gated) | 2026-05-30 | Proposed (Blocker 1 cleared; Phases 2–3 gated) |
| [011](011-model-artifact-store-deploy-topology.md) | Model Registry → PostgreSQL + Deploy Topology | 2026-06-01 | Accepted (Phase 1 in progress) |
| [011 addendum](011-model-artifact-store-deploy-topology-addendum.md) | Skip-Worktree for Runtime-Mutated Model Artifacts | 2026-06-16 | Accepted — implementation pending |
| [012](012-deep-hedger-unfreeze.md) | Deep-Hedger NN Cross-Domain Rollout (Gated Unfreeze) | 2026-05-25 | Accepted — *renumbered from ADR-006* |
| [012 addendum](012-deep-hedger-unfreeze-addendum.md) | Hedger position-seeding & autonomous-vs-gated bifurcation | 2026-06-05 | Accepted (2026-06-05) |
| [013](013-canonical-paper-ledger.md) | Canonical Paper-Trading Ledger (Event-Sourced Money) | 2026-05-30 | Proposed — *renumbered from ADR-009* |
| [015](015-continuous-strategy-flywheel.md) | Continuous-Strategy Flywheel Generalization | 2026-06-05 | Accepted (phased; FLY-1 shipped) |
| [016](016-carry-forward-bayesian-tournament.md) | Carry-Forward Bayesian Tournament Posterior | 2026-06-10 | Accepted (dark behind gate, default off) |
| [017](017-options-strategy-taxonomy.md) | Options Strategy Taxonomy (ADR-002 §1 Amendment) | 2026-06-14 | Proposed |
| [018](018-volatility-strategy-suite.md) | Volatility Strategy Suite | 2026-06-14 | Proposed |
| [019](019-v2-ga-readiness.md) | v2 GA Readiness Criteria | 2026-06-15 | Proposed |
| [020](020-equities-live-routing-path.md) | Minimal Defensible Equities Live-Routing Path | 2026-06-20 | Proposed |
| [021](021-measurement-first-flywheel.md) | Measurement-First Flywheel (Honest Re-Labeling + Phase 0) | 2026-06-28 | Accepted |
| [022](022-csp-executor-fold.md) | Fold the OCaml dx-paper CSP loop into a Python executor | 2026-06-29 | Accepted |
| [023](023-flywheel-fast-domain-honesty-layer.md) | Fast-Domain Flywheel — Falsification Bar & Honesty Layer | 2026-07-08 | Accepted |
| [024](024-nfl-gate-rebaseline.md) | NFL Promotion-Gate Rebaseline — LF-v4 Replaces Leakage-Inflated v4 | 2026-07-11 | Accepted (executed, ratified post-hoc) |
| [025](025-mlb-nhl-leakage-rebaseline.md) | MLB + NHL Leakage Removal & Gate Rebaseline | 2026-07-11 | Accepted (executed, ratified post-hoc; §4 codified 2026-07-16) |
| [026](026-v1.1-readiness.md) | v1.1 Readiness Criteria | 2026-07-17 | Accepted (2026-07-24); amended 2026-09-17 (R1–R4 reality-contact preconditions; M1–M9 become consequences), 2026-09-23 (R2 redefined) and 2026-09-26 (v1.1 ships per anchored domain, v1.1.1 = weather; accepted 2026-09-27, #2391) |
| [027](027-satellite-mandate-alpha-over-preservation.md) | Satellite Mandate — Alpha Over Capital Preservation | 2026-07-31 | Accepted |
| [028](028-equities-cross-section-rebaseline.md) | Equities Cross-Section Repair & v7 Gate Rebaseline | 2026-08-04 | Accepted (executed 2026-08-04, ratified post-hoc) |
| [029](029-civil-day-basis.md) | A civil day must name its calendar | 2026-09-07 | Accepted |
| [030](030-claude-md-as-pointer-file.md) | `CLAUDE.md` is a pointer file; facts have one owner; a claim quotes its oracle or carries a tag | 2026-09-10 | Accepted (PR #2168) |
| [031](031-assert-against-reality.md) | Assert against reality, not only against ourselves | 2026-09-17 | Accepted |
| [032](032-hunt-error-budget.md) | The hunt's error budget: one α per domain-window, charged before the read | 2026-10-19 | Accepted (operator, 2026-10-19) |

**Next free number: 033.** (014 was skipped — never assigned to a file.)

## Numbering convention

- Numbers are assigned sequentially and are **permanent once an ADR is committed**. Before opening an ADR, check this table (or `ls docs/adr/`) for the next free number — do not reuse a number that already has a file.
- **Renumbering history (2026-06-02):** two collisions existed where two files shared a number. They were resolved by moving the later / less-referenced file of each pair to the next free number:
  - ADR-006 *deep-hedger unfreeze* → **ADR-012** (006 kept by *v1.0 GA Readiness*; deep-hedger had 1 filename ref vs 7).
  - ADR-009 *canonical paper ledger* → **ADR-013** (009 kept by *xlang differential testing*, which is Accepted and depended on by ADR-007/ADR-010).
  - Both renamed files carry a `**Renumbered:**` header note. Historical prose referring to "ADR-006 deep-hedger" now means ADR-012; "ADR-009 paper ledger" now means ADR-013.

## Cross-cutting threads

- **Operating discipline / production posture:** 002 → 003 → 004 → 005 → **006 (v1.0 GA gate)** → 020 (live-routing path) → **021 (measurement-first; honestly re-labels ADR-005's "autonomous flywheel" framing)** → 023 (falsification bar) → **026 (v1.1 readiness gate)** → 019 (v2 gate) → **027 (satellite mandate: inverts the paper-stage objective from capital preservation to edge-vs-market; relocates 023's statistical bar to the capital gate)**.
- **Honest sports gates:** 024 (NFL rebaseline) → 025 (MLB/NHL rebaseline + the §4 live-secondary/forward gate ADR-026 M4 runs through).
- **Options / volatility posture:** 002 §1 (retire standalone options) → **017 (taxonomy: making/naked-long retired, overlays + relative-value gated)** → 018 (vol-strategy suite roadmap).
- **OCaml/R quant substrate:** 007 (transport) + 008 (R service) + 009 (differential testing) → 010 (crypto pricing migration) + 012 (deep hedger).
- **Money & registry truth:** 011 (registry → PG) + 013 (canonical paper ledger).
- **Research honesty:** 021 (measurement-first) → 023 (falsification bar) → 031 (assert against reality) → **032 (the hunt's error budget: α per domain-window, charged before the read, undecidable specs refused at freeze)**.
