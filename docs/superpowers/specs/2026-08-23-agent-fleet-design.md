# Agent Fleet — Phase 1 Design

**Date:** 2026-08-23
**Status:** Design approved; implementation plan pending
**Panel:** fleet round **F1**, 2026-08-23 (`panel_consult`, 7 legs requested / 6 returned —
DeepSeek `HTTP 402`). Numbered in its own **F** series: the unnumbered "round 27" belongs
to the RSI campaign's series (rounds 9–27), and this design is not part of that arc.

---

## 1. Problem

Development throughput has collapsed while output composition held steady.

| Metric | Jun 2026 | Jul 2026 | Aug 2026 |
|---|---|---|---|
| Merged PRs | 508 | 345 | 147 (≈200 run-rate) |
| Commits on `main` | 593 | 346 | 87 |
| Alpha-ish share of merged | — | 175/345 ≈ 51% | 79/147 ≈ 54% |

Composition did not degrade. Absolute throughput halved twice. The cause is not
misdirected effort; it is that **every loop in the system terminates at the operator.**

### 1.1 The stall

Eleven PRs titled `dispatch NNN: Operational ticket …` are open, each reporting
`0 fail / 9 checks` — fully green. Oldest is 6 days. They were produced by the
autonomous dev loop, passed CI, and are parked awaiting one human action.

29 PRs are open; ~8 are DRAFT. Drafts are invisible to both `automerge` and
`reconcile` — a documented rot class (OPS #2146→#2160). 55 issues are open.

### 1.2 The alarm flood

One failed unit (`sibyl-a6-collect.service`) produced issues #1934, #1942, #1960,
#1964, #1965, #1966 — **7 issues over 3 days for one root cause**. Issue titles fork
on failed-unit *set membership* (`failed_units=…,sibyl-pa…` vs `…,sibyl-au…`), so each
change in the set mints a fresh signature.

`incident_signature.py` already contains `_canonicalize_service_enumeration`, written
for precisely this "growing-tail" shape, plus a documented canonical liveness set-key
and its inverse `parse_liveness_signature`. **The coalescer exists and is not
coalescing.** Why it fails on this shape is an open diagnosis (§10, B-4) — not an
assumption this design is permitted to build on.

### 1.3 The inverted-sign bug

The operator's own engineering rule (`feedback_a_detection_is_not_a_failure`)
establishes: **0 = ran clean · 2 = ran to completion AND detected · 1 = the script
itself broke.** 19 permanent unit files encode this via `SuccessExitStatus=2`.

Two units read as `failed` on gmk. Both exited **2** — both succeeded:

- `sibyl-a6-collect.service` — verified its freeze tripwire, ran the frozen
  derivation, emitted `TERMINAL: pass_fraction_endpoint_inviable_at_feasible_scale —
  run 4 does not launch`. A power calculation returning a valid negative verdict.
- `sibyl-rsi-canary.service` — ran 1h11m over 200 replicates / 12 shards /
  11,513,899 per-event deltas, emitted `CANARY VERDICT: … PASSED: False; HALT: the
  experiment does NOT proceed to block 1; amendment required`. A pre-registered null
  control correctly firing.

Both units are **transient** (`systemd-run`), so neither inherits `SuccessExitStatus=2`.
systemd rendered two successful scientific detections as crashes; the liveness sweeper
filed criticals; the operator read the resulting inbox as evidence that the research
program had failed. It had not — it returned two rigorous negative results.

Draft PR #1948 already fixes an adjacent instance of this defect class. It cannot merge
because it is a draft, and `_maybe_autoready` requires `classify_diff(...) == SAFE`,
which under the current `docs/`-only allowlist can never match a change to
`src/sibyl/monitoring/`.

### 1.4 The suspended gate

`src/sibyl/dispatch/automerge.py` contains, verbatim:

```python
AUTOMERGE_SUSPENDED = True
```

with the exit criterion in its own comment:

> The autodev loop's first four PRs were reviewed by a 7-model panel and 4 of 4 needed
> substantive fixes. … Clear this ONLY together with an in-loop adversarial review step
> that gates the merge on its verdict (dispatch backlog), plus a stated re-expansion
> criterion — not because the loop feels slow.

The allowlist was calibrated **down** in Aug 2026: `tests/**` and `scripts/check_*.py`
were removed after #1718 — a single test-file change, classified SAFE, that shipped a
wrong hand-rolled parser and an OOM narrative inverting cgroup-v2 victim selection. The
stated hazard is not blast radius but **durable false assurance**, in a system whose
entire safety story is "tests and gates hold."

`automerge.py` justifies its conservatism with "the repo has **no** GitHub-side branch
protection on the free tier … so this classifier + the CI-green check *is* the merge
gate."

**That premise is now stale.** `main` on `sibyl-o/sibyl` carries branch protection with
six required contexts: `lint`, `typecheck`, `config-validate`, `ocaml`,
`test (domains, …)`, `test (non-domains, …)`. The classifier is therefore a *second*
gate, not the only one. This strengthens the safety story rather than weakening it, but
the stale comment should be corrected when the module is next touched (§10, B-5) — a
comment that justifies a policy is load-bearing on review.

### 1.5 Diagnosis

ADR-021 established that the **trading** flywheel earns $0 by construction: generation
is real, but actuation (auto-promotion flips a registry label nothing on the live order
path reads) and measurement (starved settlement streams) are incomplete.

The identical critique applies one level up, to the **development** flywheel:

| Leg | Trading flywheel (ADR-021) | Development flywheel (this document) |
|---|---|---|
| Generation | real | real — the dispatch loop produces green PRs |
| Actuation | label nothing reads | **merge is manual** — 11 green PRs parked |
| Measurement | starved settlement streams | **nothing scores whether a merged PR moved a gate** |

Phase 1 must repair *both* missing legs. A Phase 1 that ships only the merge gate would
reproduce ADR-021's exact structure in a new place.

---

## 2. Non-goals

- **The ADR-005 capital gate is untouched.** Live capital allocation continues to
  require explicit operator `/promote_from_shadow`. That is a safety property, not a
  throughput property, and nothing in this design may weaken it.
- **No new producers in Phase 1.** No quant, current-events scanner, ingestion, or
  scoring agent ships until the §9 gate passes.
- **No bespoke agent runtime.** The metered Messages API is rejected in favour of the
  existing substrate (§4.1).
- **Not a rewrite of the incident pipeline.** The 14 `incident_*.py` modules stay; this
  design changes their *authority model*, not their implementation.

---

## 3. Locked decisions

| # | Decision |
|---|---|
| **D1** | Two-phase. Phase 1 builds only net-attention-negative components. Phase 2 (new producers) is gated behind a pre-registered metric. |
| **D2** | On green CI + a clean adversarial verdict, auto-merge everything **except** the deny-list: `src/sibyl/{trading,risk,execution,markets}/`, deploy units, capital-adjacent paths, and the §8 meta-deny class. |
| **D3** | Phase 1 → Phase 2 gate is pre-registered and conjunctive. Superseded by the repaired form in §9. |
| **D4** | Substrate is the existing one: headless `claude -p` (flat-rate subscription, ~zero marginal token cost), `claude_resilient.py`, the PG `dispatch_tasks` queue (`SELECT … FOR UPDATE SKIP LOCKED` + `pg_notify`), and systemd. |
| **D5** | An agent is a **role profile** — role prompt + tool allowlist + trigger + merge class — i.e. a registry row, not a daemon. |
| **D6** | *(panel)* **Agent count is not free even when registry rows are.** Every agent imports the §8 self-reference machinery. LLM judgment is reserved for genuinely ambiguous decisions; known invariants are deterministic code. |
| **D7** | *(panel)* **Merge authority fails CLOSED. Alarm authority fails OPEN.** Their catastrophic failures are opposite — merging bad code versus hiding a real alarm — so their defaults must be opposite. |

---

## 4. Architecture

Two agents carrying LLM judgment; four deterministic components carrying invariants.

```
                    ┌──────────────────── PR PATH (fails CLOSED) ───────────────────┐
                    │                                                                │
  dispatch loop ───►│  Change Governor  ──emits──►  Attestation                     │
   (existing)       │  · recovers drafts             {pr, base, head_sha,           │
                    │  · runs 7-leg panel             diff_hash, ci_checks[],       │
                    │  · adjudicates vs source        panel_version, prompt_version,│
                    │  · fix-loop (max 3)             findings[] + dispositions}    │
                    │  · read-only token                        │                    │
                    │    CANNOT merge or push                   ▼                    │
                    │                            ┌──────────────────────────┐        │
                    │                            │    Merge Executor        │        │
                    │                            │  deterministic, no LLM   │        │
                    │                            │  ONLY merge credential   │        │
                    │                            │  re-verifies head_sha,   │        │
                    │                            │  diff_hash, CI, paths    │        │
                    │                            └──────────────────────────┘        │
                    └────────────────────────────────────────────────────────────────┘

                    ┌─────────────────── ALARM PATH (fails OPEN) ────────────────────┐
                    │                                                                 │
   raw event ──► append-only event ledger ──► Incident Correlator ──► GitHub          │
                          │                    (groups, NEVER drops)                  │
                          │                                                           │
                          └──► Triage Watchdog ──► bypass credential ──► operator     │
                               · ledger reconciliation                                │
                               · synthetic canary                                     │
                               · separate token the Correlator cannot reach           │
                    └─────────────────────────────────────────────────────────────────┘

   Exit-contract enforcer (deterministic) normalizes events BEFORE the ledger.
   Scoreboard (deterministic) reads immutable GitHub state and computes §9.
```

### 4.0 Component roster

| # | Component | Kind | Section | Holds merge credential |
|---|---|---|---|---|
| 1 | Change Governor | agent | §5 | **no** |
| 2 | Merge Executor | deterministic | §6 | **yes — only this** |
| 3 | Incident Correlator | agent | §7 | n/a |
| 4 | Triage Watchdog | deterministic | §7.3 | n/a |
| 5 | Exit-contract enforcer | deterministic | §10 (B-1) | n/a |
| 6 | Scoreboard | deterministic | §9.3 | n/a |

Two agents. Four deterministic components. Components 2, 4, 5 and 6 contain no LLM call
at all — they enforce invariants that are already exactly specified, and per **D6** an
exactly-specified invariant must never be delegated to a model.

### 4.1 Substrate rationale

The Anthropic tool-use tutorial prescribes a hand-written agentic loop over the Messages
API. We take its *discipline* and reject its *runtime*:

**Adopted:** typed JSON-Schema tool definitions; process every `tool_use` block rather
than assuming block position; explicit termination on `stop_reason`; return all tool
results in one message.

**Rejected:** the metered API runtime. It costs real money per token, duplicates
`claude_resilient.py`'s rate-limit classification (`ok`/`rate_limit`/`overloaded`/
`hard_error`/`no_output`), and adds a subsystem for a solo operator to maintain.

The tutorial's actual lesson for this system is not the `while` loop — it is that **the
loop terminates on `stop_reason`, not on a human.** Every current Sibyl loop terminates
on the operator.

### 4.2 Known substrate constraint

`.mcp.json` is gitignored (`.gitignore:10`) and **absent on gmk**. The headless
`claude -p` that the dispatch worker runs there has no expert-panel MCP. The Change
Governor therefore must **not** depend on MCP.

Mitigation: the panel logic is already separable. `tools/mcp-expert-panel/server.py`
exposes `_gather_panel(system, prompt, selected, models, effort)` and seven
`_*_respond` coroutines that are plain `httpx`; only `FastMCP` and the `@mcp.tool()`
decorators are transport. Expose the panel as a library (and a thin CLI) so the Governor
calls it in-process. It gains unit-testability from the existing 782-line
`test_server.py`.

---

## 5. Component 1 — Change Governor (agent)

Owns the whole non-deny-list PR lifecycle: `draft → ready → reviewed → fix/re-review →
attested`. Merging Draft Sweeper into this role was unanimous across all six panel legs;
splitting them creates a handoff seam exactly where the system already has one.

**MAY:** detect stale and scope-overlapping drafts; promote a draft when objective
readiness predicates pass; escalate ambiguous incompleteness; invoke the adversarial
panel on the exact diff that will merge; adjudicate each finding against source; return
substantive findings to the implementing loop; emit an attestation.

**MAY NOT:** modify the implementation itself; dismiss a substantive finding without
recording the evidence; change merge policy or protected paths; invoke the merge API;
push.

### 5.1 Review discipline

- **"Adjudicate against source" means reproduce, not read.** The operator's own #1594
  receipt: his `EXPLAIN` reported 0.067 ms because he probed a `(model_id,
  model_version)` pair with zero rows; the real plan was a 64.6 ms parallel seq scan per
  settlement leg — 61×. The trusted artifact lied.
- **Findings are a prior, not a verdict.** Severity from an external panel is calibrated
  on ignorance of the codebase. That is what makes it useful and what makes "panel said
  CRITICAL" not evidence.
- **Re-review a moved diff.** On #1600 the operator sent v1, pushed v2 while it ran, and
  shipped v3 — two thirds of the merged code was never seen. The attestation binds to
  `head_sha` so this is structurally impossible, not merely discouraged.
- **Elevated profile for `tests/**` and `scripts/check_*.py`.** #1718's hazard was a
  SAFE-classified test file shipping a wrong parser and an inverted OOM narrative.
  Assurance code carries durable-false-assurance risk regardless of blast radius.
- **Fix-loop capped at 3 iterations, then escalate.** Uncapped, two LLMs converge on
  cosmetic mutual satisfaction indefinitely.

### 5.2 Expectation setting

The only measured sample is **4 of 4 autodev PRs requiring substantive fixes**. The
Governor makes the 11 stale green PRs *reviewable*; it does not make them merge-ready.
Most should be expected to bounce into fix loops. Any plan predicting a clean sweep is
repeating the error that set `AUTOMERGE_SUSPENDED = True`.

---

## 6. Component 2 — Merge Executor (deterministic)

Holds the **only** merge-capable credential. No LLM.

`automerge.py` already exposes `GhRunner = Callable[[list[str]], tuple[int, str, str]]`,
so this split follows the module's existing seam rather than fighting it.

On each attestation the Executor independently recomputes and re-verifies:

1. `head_sha` still matches the attestation.
2. `diff_hash` over the complete paginated file list still matches. (Use the paginated
   REST endpoint, per the 2026-07-09 panel finding — `gh pr list --json files`
   truncates at ~100 files and could hide an unsafe path past the window.)
3. Every CI check named in the attestation is still green.
4. Path classification is unchanged and matches neither the deny-list nor the §8
   meta-deny class.

Any mismatch **invalidates the attestation** and returns the PR for re-review.

### 6.1 `AUTOMERGE_SUSPENDED` stays `True` — permanently

Three panel legs independently identified the original proposal's fatal flaw: the
Change Governor clearing the global latch.

> **Grok:** "The worst line in the proposal is Merge Warden clearing
> `AUTOMERGE_SUSPENDED`. … A global latch flipped by the component it restrains is one
> confused verdict away from the #1718 failure mode."

> **OpenAI:** "Do not let Merge Warden dynamically clear `AUTOMERGE_SUSPENDED` per PR.
> Install the new attested merge path, manually approve that governance change once."

> **Kimi:** "The Warden must never write its own authorization."

Merge authority becomes a **per-SHA capability** derived from an attestation, never a
global boolean an agent can flip. The latch is retired in place: it remains `True` and
the Executor's attested path becomes the only route to merge. Introducing that path is
itself a human-merged governance PR that lands **together with** the Governor going
live — the coupling the source comment already demands.

This is the operator's own principle applied to a credential: *"guidance = I should; a
hook = the harness guarantees it."* A token that cannot merge is a guarantee; a prompt
saying "do not merge yourself" is prose.

### 6.2 Fail-closed regression

Any Executor-merged PR later reverted or incident-linked **auto-re-suspends** the
attested path for that path class until the operator explicitly resets it.

---

## 7. Component 3 — Incident Correlator (agent) + Component 4 — Triage Watchdog

Per **D7**, the alarm path's default is the inverse of the merge path's.

### 7.1 Group, never drop

- Coalescing may only **comment on an existing issue**. It may never prevent first-seen
  issue creation and may never close an issue.
- The `a6-collect` flood becomes **one issue with `occurrences=7`**, not seven issues and
  not silence.
- Suppression requires a human-minted rule **with an expiry**.
- On Correlator error or timeout, the raw alarm **passes through unmodified**.

If the Correlator dies you get seven issues again — loud, not silent. **The silencer must
fail loud.**

### 7.2 Append-only ledger

`raw event → ledger → Correlator → projection/GitHub`

- Every raw event gets a monotonically increasing id and is retained.
- Every event eventually carries a triage-decision row: `escalated`, `attached to
  incident X`, `suppressed for recorded reason Y`, or `pending`.
- Coalescing never deletes events.

### 7.3 Watchdog (deterministic, no LLM)

- Reconciles raw versus decided high-water marks, oldest-undecided age, queue depth,
  heartbeat.
- **Injects a synthetic canary alarm** with a known expected disposition and verifies it
  surfaces correctly. A heartbeat alone is insufficient — a zombie Correlator can stay
  alive while suppressing everything. This repo already runs null-control canaries for
  research (`sibyl-rsi-canary`); this runs one for the silencer.
- Heartbeat write grant is **INSERT-only**, enforced by DB grants and tool allowlist —
  a hook, not prose.
- Alerts through a **separate credential and channel** the Correlator's token cannot
  reach.
- Pinned `do_not_coalesce` signatures, hardcoded and not promptable: the Correlator unit,
  the liveness sweeper, the Governor lease, and this watchdog.
- No `systemctl` in the Correlator's allowlist; restarts belong to systemd `Restart=`.
- Runs as a **permanent** unit with correct `SuccessExitStatus`, never a transient.

---

## 8. Self-reference: the meta-deny class

Detect self-modification by **blast radius, not authorship**. Authorship is launderable —
an agent could route a self-change through the dispatch loop.

The following join the D2 deny-list. Deny wins, checked first:

- `src/sibyl/dispatch/automerge.py` — the classifier, the allow/deny lists, the latch
- The Merge Executor and the attestation verifier
- The agent role registry: role rows, prompts, tool allowlists, triggers
- Incident Correlator suppression and coalescing policy
- The Triage Watchdog
- The Scoreboard
- CI workflow definitions capable of weakening the six required checks (`lint`,
  `typecheck`, `config-validate`, `ocaml`, `test (domains, …)`, `test (non-domains, …)`)
- Deploy units
- The already-locked capital-adjacent paths

**Invariant: no agent merges a change to the rules that govern merging.** For these
paths the panel runs **advisory only**; the merge is always human.

The running Executor loads **pinned, installed policy** — never policy read from the
candidate PR branch. Updating installed policy requires an explicit human bootstrap
action. That is the irreducible human root of trust in a solo-operated system.

Attestations are written to an **append-only ledger by the harness, not by the agent.**

---

## 9. Phase 1 → Phase 2 gate (repaired D3)

### 9.1 Why the original D3 fails

Original: (a) green PRs awaiting operator ≤ 2 sustained 14 days, **AND** (b) merged
PRs/month ≥ 250.

All six legs found the same degenerate strategy:

> Flood `docs/` — the only allowlisted class — with 250 trivial merges, satisfying (b).
> Never open deny-list PRs, so the operator queue stays ≤ 2, satisfying (a). Hide
> overflow in drafts, which are invisible to both sweepers. **Both conjuncts pass and no
> hard work ships.**

The signal that actually *held* through the entire collapse — alpha composition at ~54% —
is precisely what the original D3 does not measure. And 11 parked PRs cannot explain
778 → 87 commits; production itself collapsed. A gate rewarding "empty queue + 250
merges" would certify a clean, idle, docs-generating repo and then authorize more
generators.

### 9.2 Repaired gate

Conjunctive. All clauses must hold simultaneously for 14 consecutive days.

| # | Clause | Degenerate strategy it kills |
|---|---|---|
| G1 | No PR older than 7 days in **any** state — draft, red, green, or fix-loop | draft-hiding; fix-loop parking |
| G2 | Alpha-class ≥ 40% of merged, by the existing 79/21/35 classifier | the docs treadmill |
| G3 | ≥ 10 deny-list PRs/month **submitted and human-decided** | unlocking Phase 2 by abandoning the money path |
| G4 | Median operator time-to-**decision** (merge *or* close-with-reason) ≤ 7 days | rubber-stamping — measures decisions, not approvals |
| G5 | Revert / incident-linked rate on Executor-merged PRs below a frozen pre-launch baseline | quality decay; feeds §6.2 |

The 250/month target is **dropped**. It is a restoration fantasy of the era that forced
the latch.

### 9.3 Who computes it

**Component 6 — the Scoreboard.** Deterministic: a systemd timer plus SQL over the
immutable GitHub event stream. Not an agent, and its own code sits in the §8 meta-deny
class.

This closes the measurement leg from §1.5. Without it D3 is literally uncomputable —
either the operator counts it, spending the attention Phase 1 exists to free, or the
fleet self-reports its own grade. **The fleet must be unable to write its own grade.**

Existing precedent to follow, not duplicate: `monitoring/scoreboard.py` +
`scoreboard_metrics.py` already implement this shape for *model* quality against
`model_performance_series`. The dev-flywheel Scoreboard is the same pattern on a
different event source.

---

## 10. Bootstrap sequence

**The highest-value Phase-1 items require no agents and must land first, manually,
under the current regime.**

There is a bootstrap recursion: *the fleet cannot perform its first act — promoting
#1948 — until the drafts-visibility fix lands.*

| # | Item | Kind |
|---|---|---|
| B-1 | `sibyl-systemd-run` wrapper forcing `--property=SuccessExitStatus=2`; CI lint on direct `systemd-run` use | deterministic |
| B-2 | Drafts-visibility: make non-WIP drafts visible to `automerge` and `reconcile` | deterministic |
| B-3 | Land #1948 (`disabled+failed units report exit code, not disabled`) | existing PR |
| B-4 | **Diagnose** why `_canonicalize_service_enumeration` did not collapse the `a6-collect` set-key fork | investigation |
| B-5 | Correct `automerge.py`'s stale "no branch protection" rationale (§1.4) | docs-in-code |

B-4 is deliberately scoped as a diagnosis, not a fix. "The coalescer is not coalescing"
is a bug report, not a specification for an agent. Diagnose before wrapping.

Once B-1..B-4 land, #1948 becomes the fleet's **first attested merge** — the dogfood
case.

---

## 11. Phase 2 (gated, not designed here)

Deferred until §9 passes: quant, current-events scanner, data ingestion/preprocessing,
model-prediction scoring.

### 11.1 The correct axis

The producer/consumer framing is imprecise. The right axis is **net operator minutes**.
A producer is admissible when:

```
expected operator labor displaced  >  expected escalation rate × mean handling time
```

and its outputs already have a machine consumer, an actuator, and a measurement loop.

The proof already exists on this box: **`a6-collect` and `rsi-canary` are producers of
exactly the admissible kind.** They ran, burned CPU, emitted verdicts, and required zero
human input. They became attention-*positive* only because exit-2 rendered as a crash —
a defect B-1 removes.

### 11.2 Reclassification

**Data ingestion/preprocessing** and **model-prediction scoring** may be *measurement*
rather than production. If either restores ADR-021's starved settlement streams, it is
measurement infrastructure and belongs **earlier**, not behind the gate. This must be
decided on evidence at Phase-2 planning, not assumed here.

### 11.3 Dark construction — permitted, with a caution

Phase-2 specialists may be built as registry rows with **disabled triggers**; the
anti-producer rule forbids feeding the queue, not preparing the feed. The hazard is real
and named: prebuilt producers tempt early enabling, and *"the loop feels slow"* is
verbatim the rationalization the `AUTOMERGE_SUSPENDED` comment forbids. §9 holds their
triggers.

---

## 12. Risks

| Risk | Mitigation |
|---|---|
| Same-model review is theatre — `claude -p` reviewing `claude -p` | The gate is the 6-provider external panel, not a second Claude role prompt |
| Fix-loop converges on cosmetic mutual satisfaction | Hard cap of 3 iterations, then escalate (§5.1) |
| Panel cost per PR at ~200 PRs/month | Deny-list PRs are human-reviewed anyway; economize via `reasoning_effort`, never by dropping legs |
| A panel leg silently dark (DeepSeek `HTTP 402` this round) | Executor records which legs returned in the attestation; a degraded panel is a recorded fact, not an invisible one |
| Scoreboard drifts from reality | Computed from immutable GitHub state only; never from fleet self-report |
| Governor's PR volume overwhelms panel throughput | Constraint moves from operator attention to panel throughput — this is the expected and acceptable Phase-1 outcome |

---

## 13. Panel provenance

Fleet round **F1** (2026-08-23), `panel_consult`, `reasoning_effort=high`. Six of seven
legs returned; DeepSeek
failed with `HTTP 402: Insufficient Balance` (since topped up).

Payload arrival was verified against fabrication by grepping leg responses for
identifiers present only in the payload: `#1718`, the `0.067 ms` / `64.6 ms` EXPLAIN
pair, `#1603`, `778`, `11,513,899`. All confirmed.

Raw legs preserved before adjudication per
`feedback_persist_panel_results_before_adjudicating`.

**Findings adopted:**

| Finding | Legs | Effect |
|---|---|---|
| Two agents, not three — cut Draft Sweeper | 6/6 | §5 |
| Exit-code semantics is an invariant, not an agent | 5/6 (GLM dissent, resolved by upstream normalization) | B-1, §4 |
| Governor must not clear `AUTOMERGE_SUSPENDED` | 3 independent | §6.1 |
| Capability separation; attestation bound to `head_sha` | OpenAI, Grok | §6 |
| Meta-deny by blast radius, not authorship | 6/6 | §8 |
| Merge fails closed / alarm fails open | Kimi | D7, §7 |
| Group-never-drop; synthetic canary | OpenAI, Kimi, Grok | §7 |
| **Phase 1 has no measurement leg; D3 is uncomputable without one** | GLM, Kimi, OpenAI | §9.3 |
| D3 gameable via docs-flood + deny-list starvation + draft-hiding | 6/6 | §9.2 |
| Bootstrap items need no agents and must land first | Kimi, Grok | §10 |
| "Immediately unblocks the 11 green PRs" is too strong | OpenAI | §5.2 |
| Net operator minutes is the correct axis | 6/6 | §11.1 |

**Findings rejected:**

- *Mistral:* "the panel must include a model not used in the Warden's implementation."
  Already true — all six legs are non-Claude. Not a new constraint.
- *Mistral:* redefine throughput as "≥ 1 substantive finding resolved per PR." Gameable
  in the opposite direction: it incentivizes manufacturing findings. The §9.2 clauses
  are preferred.

---

## 14. References

- `docs/adr/021-measurement-first-flywheel.md` — the generation/actuation/measurement
  critique this design applies one level up
- `docs/adr/005-autonomous-multi-domain-learning.md` §7 — the capital gate left intact
- `src/sibyl/dispatch/README.md` — existing dispatch loop and worker pipeline
- `src/sibyl/dispatch/automerge.py` — `AUTOMERGE_SUSPENDED`, `classify_diff`, `GhRunner`
- `src/sibyl/dispatch/draft_sweep.py` — `_maybe_autoready`, `_ci_fully_green`
- `src/sibyl/monitoring/incident_signature.py` — `_canonicalize_service_enumeration`
- `src/sibyl/monitoring/scoreboard.py` — the scoreboard pattern to follow
- `tools/mcp-expert-panel/server.py` — `_gather_panel`, the seven `_*_respond` coroutines
