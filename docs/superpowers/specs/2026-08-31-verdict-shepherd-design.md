# Verdict Shepherd — the agent layer's first loop

**Date:** 2026-08-31
**Status:** DRAFT — panel review pending (round F6).
**Follows:** `docs/superpowers/specs/2026-08-23-rsi-unblocking-bootstrap.md` (the
deterministic bootstrap, SHIPPED: exit contract on 42, verdict collector B-7,
stale-rationale B-5). This is the agent layer that spec's Appendix A deferred,
returning under its recorded constraints.
**Revisit trigger, honestly restated:** Appendix A said the fleet returns "when human
merge is demonstrably rate-limiting a pre-registered experiment." Merge never became
the limiter. **Operator attention did** — twice measured (§2) — and the operator has
now supplied the mandate Appendix A was waiting on: automate health/dev attention so
the RSI flywheel spins without babysitting. The constraint that survives unchanged:
merge, launch, and capital authority remain HUMAN.

---

## 1. Objective

One loop, closed first: **a terminal research verdict becomes a staged, reviewable
decision artifact pushed to the operator, instead of a JSON on a box.** Everything
else the fleet might someday do (health fix-PRs, research-ticket bridging, ingest
diagnosis) is sequenced behind proving this loop on the two verdicts that actually
rotted (§2), or explicitly deferred (§8).

Panel round **F5** (7-leg `panel_consult`, 2026-08-31, raw legs at
`.claude/handoff/2026-08-31/fleet_panel_F5_shapes_raw.md` on the primary checkout)
ranked seven candidate shapes; **7/7 ranked this one first**. Full provenance §10.

---

## 2. Evidence (measured, not argued)

- **The verdict→decision joint is the flywheel's broken link.** `rsi-canary` HALT:
  written Aug 20, read Aug 23 (3 days). `a6-collect` TERMINAL: written Aug 21, read
  Aug 23 (2 days). A7 `terminal_non_powerable`: written ~Aug 26, read ~Aug 29
  (3 days — AFTER the bootstrap shipped; the collector's page carried a headline, not
  a decision surface). Compute for each was hours. Read-latency exceeded compute by
  an order of magnitude, three times.
- **A digest does not fix this.** `incident_digest` (9am Slack) existed throughout;
  the operator has explicitly rejected another pull/brief surface. Both failures were
  PULL failures: an artifact requiring human eyes with no decision staged on it.
- **The collector substrate works** (verified live on gmk 2026-08-31):
  `sibyl-verdict-collect.timer` every 5 min, 81 verdicts recorded, actionable ones
  paged via `verdict_transport` → `send_telegram_text`, delivery-failure leaves the
  verdict `pending` (fail-open). The page is a headline; the decision work — read the
  artifact, re-derive the criterion, weigh amendments — still lands on the operator.
- **The campaign is parked on exactly that decision work.** A8 is VOID on
  identification (sharp bound 44.84x over the bias budget, `B_WORLDS=None`, both
  signatures failed power). The next step is scientific — amend the composition
  criterion or change the instrument — and it has sat since 2026-08-26.
- **The bootstrap left three deterministic residues** (verified 2026-08-31):
  B-3 — PR #1948 still a draft, 9/9 checks green, untouched since 08-24 (the
  draft-rot class, again); B-4 — the coalescer set-key fork is diagnosed, unfixed,
  and the flood is live (6 open liveness/failed_units issues); B-6 — no CPU policy
  on any research unit (`Nice=`/`CPUWeight`/slice absent).

---

## 3. The Verdict Shepherd

### 3.1 Trigger

A **timer-poll** (own unit, `sibyl-verdict-shepherd.{service,timer}`, 15-min
cadence) over the collector's own store: actionable verdicts
(`terminal | HALT | VOID | terminal_non_powerable` classes) that have **no
adjudication row** (§3.5). Deliberately NOT systemd unit state — that is the A7
null-test (§6, N1) — and deliberately not a new scanner: the shepherd reads
`VerdictStore` (`verdicts.log`/`acks.log`), the bootstrap's own artifact.

Dedup identity = the verdict row's key `(run, attempt, artifact, provenance_hash)`.
One shepherd job per identity, ever; a re-derivation is a new verdict row and may
shepherd again. (The B-4 lesson: coalescing keys are design inputs, not afterthoughts.)

### 3.2 Context pack — deterministic, bare, auditable

Assembled by **Python, not agent search**: the verdict row + its full artifact
JSON(s) + the governing pre-registration document + all prior adjudication rows for
the campaign + the relevant freeze/amendment records. Nothing else.

**Bare-mode is mandatory and mechanically audited.** The runner invokes headless
claude via `sibyl.learning.claude_print_invoker.call_llm` (Max-plan auth, Ollama
fallback) with `claude_cli`'s isolation flags (`--setting-sources ""`,
`--strict-mcp-config`, the #1914 lesson set — auto-memory leaks independently of
setting-sources, so the runner asserts the pack's byte-content). A post-assembly
check greps the pack for trading-context markers (schema names, exchange modules)
and refuses to launch on a hit: the A1-12 contamination class (an agent loading the
trading system's context into a market-blind campaign) is a protocol violation, not
a style problem.

### 3.3 The artifact: an adjudication PR, redline-first

The agent drafts one **draft PR** (never auto-ready, never SAFE-classifiable,
under `docs/adjudications/<campaign>/<verdict-id>.md` + optional prereg redlines):

1. **The fired criterion, restated from the prereg** — quoted, with the measured
   value beside the registered bar (A8: 44.84x vs the bias budget; `B_WORLDS=None`).
2. **Failure analysis as math, not prose** — what the numbers exclude, what they
   leave open.
3. **2–4 options, each as a REDLINE against the pre-registration** (a diff the
   operator can review like any diff) **plus a consequence table**: power impact,
   bias-budget impact, precedent (A6/A7 history), cost.
4. **A non-binding recommendation.**
5. **Prohibited-by-construction:** "restart unchanged" may never be an option; the
   memo must preserve the verdict's own terms (a VOID stays VOID; no invented passes).
6. **An operator decision block** the merge fills in.

The PR is the decision surface; review-a-diff is the operator's strongest habit.

### 3.4 Delivery — push, bounded

On PR creation: **one Telegram page** through the existing chat_ops substrate
(PR link + option labels). If unadjudicated at 24h: **exactly one re-page**,
coalesced on the verdict identity. Never a third. No new surface, no digest, no
dashboard.

**Fail-open, layered:** the collector's own headline page is untouched and fires
regardless of the shepherd; a shepherd/GitHub/claude failure leaves the verdict
`pending` and logs at ERROR (the unit's OnFailure pages) — enrichment failure can
delay the memo, never suppress the alarm.

### 3.5 The adjudication ledger

A third append-only log in the collector's store, sibling to `verdicts.log` and
`acks.log`: **`adjudications.log`** — one row per operator decision
(`verdict identity, decided_at, decision, chosen_option, pr_url, operator note`),
written by the merge of the adjudication PR (a tiny parser on the decision block),
never by the agent. Same idiom as the store it extends; no new database surface.
(NOT `research_verdicts`: that table's identity is a tournament hypothesis
fingerprint and its containment posture — decision-support only, DB-role-fenced —
must not acquire an operator-decision write path. Two stores, one discipline.)

The ledger is what makes the campaign's "why we amended" reconstructible, and what
future shepherd runs read as precedent (§3.2).

### 3.6 Authority — unchanged, testable

| Action | Who |
|---|---|
| Draft memo/redlines, open draft PR, page | agent |
| Mark PR ready, merge, choose option | **operator** |
| Amend the pre-registration | **operator** (the merge IS the record; forward-only per protocol §9) |
| Launch any experiment | **operator** (existing checkpoint, untouched) |
| Create research tickets | **nobody in this phase** (§8, gated A→B) |
| Merge routes / capital | untouched; the 4 ambient-`gh` route hazard remains OPEN and documented |

---

## 4. Phase 0 — the deterministic residue ships first

Pre-adjudicated by the sealed bootstrap spec; no new design, ~1-2 days:

- **B-3:** land #1948 (operator marks ready; `just safe-merge 1948`).
- **B-4:** fix the coalescer set-key fork in
  `incident_signature._canonicalize_service_enumeration`'s caller path so the live
  6-issue flood coalesces; null-test = replay the a6-collect flood signatures and
  assert ONE canonical key. (Grok's sequencing rule, adopted: no agent ships on top
  of an unfixed coalescer.)
- **B-6:** `sibyl-research.slice` with `CPUWeight` above CI's, referenced by the
  research units (collector, shepherd, future sweeps); the A7 `nice 15` inversion
  never recurs.

## 5. Milestone 1 — replay-first pilot (the F fold-in)

Build the harness, then **backfill A7 and A8 through the live-shaped path before
any future verdict needs it** (5/7 legs independently):

- **A7 replay = the null-test**: must fire from the collector row alone (its
  systemd status was "clean" — the exact mechanism that hid it), and the memo must
  restate `terminal_non_powerable` / the composition split-half criterion correctly.
- **A8 live run = the campaign unblock**: the identification memo (44.84x,
  `B_WORLDS=None`, both signatures underpowered) with amendment-vs-instrument-change
  redlines. This PR is not a demo — it is the decision surface for the parked
  campaign.

Deliverable: two draft PRs + two pages + zero ledger rows (they await the operator).

## 6. Pre-registered success evidence (2 weeks) — and the falsifier

- **N1 (null-test):** A7 replay fires from the row despite clean unit state.
- **Coverage:** 100% of eligible verdicts (replayed + any live) produce PR + page;
  one PR and ≤2 pages per identity under restart/re-scan (dedup proof).
- **Latency:** PR staged < 4h from ingestion (p95); verdict→operator-decision
  median < 24h (baseline 72h); no eligible verdict unadjudicated > 1 working day.
- **Fidelity:** memo conclusions match the sealed verdicts (A7 terminal, A8 VOID
  preserved); zero invented passes; zero "restart unchanged" options; ≤1 material
  factual correction per memo across the window.
- **Isolation:** zero trading-context markers in any context pack (mechanical scan).
- **Authority:** zero autonomous adoptions/launches/merges/tickets.
- **Attention:** operator adjudicates from the PR alone — no SSH, no raw-JSON read;
  ≤ ~15 min per decision.
- **Falsifier (Kimi):** if PRs are staged and paged but adjudication still takes
  > 48h, pull-friction was not the binding constraint — decision-friction is — and
  the next iteration narrows option sets and pre-commits decision schedules instead
  of staging harder. The two weeks decide which failure mode is real.

## 7. Cheap adjacencies shipped with Milestone 1

- **Touchpoint annotation** (Kimi): the launch tooling (`rsi` launch scripts) prints
  pending unadjudicated verdicts inline before launching anything — an invariant
  ("never compute ahead of adjudication"), not a surface.
- **TODOS entry** for the weekly pull-failure audit agent (grep for verdict-like
  artifacts with no push subscriber; file fix-PRs) — deferred, recorded.

## 8. Deferred, with entry conditions

- **Gated A→B bridge** (approved adjudication → staged `research_queue` tickets):
  only after ≥1 human adjudication row exists. Raw-verdict→ticket is prohibited —
  five legs independently called it laundering a VOID into a legitimate-looking next
  experiment.
- **C — health detections as fix-PRs** (the investigator generalized): same harness,
  new trigger config; entry conditions = B-4 fixed AND Milestone 1's fidelity bar
  met; expands one coalesced incident family at a time (never "all events" — a
  flood of PRs is still a flood).
- **E — ingest-health diagnosis depth**: additional trigger sources on C's harness.
- **G (unattended dev teams) and D (auto-merge): stay cut.** Same evidence as F1b;
  dev capacity upstream of a non-bottleneck is inventory, not throughput.

## 9. Non-goals

- No new pull surfaces (no digest, no dashboard, no queue-to-check).
- The RSI pre-registration and its §9 forward-only amendment procedure are
  untouched; **launch remains an operator checkpoint**; nothing here may launch,
  amend, or adopt.
- The ADR-005 capital gate is untouched.
- Not a rewrite of the incident pipeline, the collector, or chat_ops — the shepherd
  composes them.
- The 4 ambient-`gh` merge routes are out of scope here (the shepherd only creates
  draft PRs) but remain an open hazard on the fleet roadmap; credential separation
  is a precondition for any future merge-capable agent, per Appendix A.

## 10. Panel provenance (F5) and adjudication

7-leg `panel_consult`, `reasoning_effort=high`, 2026-08-31. Raw legs persisted
before adjudication. **Unanimous:** shape A first; G and D stay cut; B must be
gated behind human adjudication; F folds in as A's pilot workload.

Adopted: redline-not-summary artifact + adjudication ledger + timer-poll dedup
(Kimi) · backfill-first + trigger-on-row null-test + no-agent-atop-unfixed-coalescer
(Grok) · fail-open enrichment + dedup keys + gated A→B + "restart unchanged"
prohibition (OpenAI) · A8-as-first-payload (DeepSeek/GLM/Gemini) · 24h single
re-page (GLM) · touchpoint annotation + pull-failure audit + the >48h falsifier
(Kimi). Calibration rejected: Gemini's 48-hour full-pipeline milestone (replay-first
vertical slice instead, per OpenAI/Kimi); Mistral's extra auto-page (already covered
by chat_ops delivery).

Constraints carried forward verbatim from the bootstrap spec's Appendix A: merge
fails closed / alarms fail open · coalescing groups, never drops · gates null-tested
against their motivating incident · capability separation blocked on closing the
four merge routes · delete, don't retire in place.

## References

- `docs/superpowers/specs/2026-08-23-rsi-unblocking-bootstrap.md` — the bootstrap + Appendix A
- `src/sibyl/monitoring/verdict_collector.py` / `verdict_scan.py` / `verdict_ledger.py` / `verdict_transport.py` — the store, scanner, page (B-7)
- `src/sibyl/learning/kill_switch_investigator.py` + `claude_print_invoker.py` — the working single-agent loop + headless runtime
- `src/sibyl/claude_cli.py` — bare-mode isolation flags (#1914 lesson)
- `src/sibyl/chat_ops/` — Telegram approve/deny substrate
- `src/sibyl/monitoring/incident_signature.py` — B-4's set-key fork
- `docs/preregistration/2026-08-07-rsi-kernel-v1.1.md` §9 — forward-only amendments; launch checkpoint
- Anthropic: [multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system) · [when to use multi-agent systems](https://claude.com/blog/building-multi-agent-systems-when-and-how-to-use-them) — parallel attention ≠ authority; don't multi-agent what one agent + tools can do
