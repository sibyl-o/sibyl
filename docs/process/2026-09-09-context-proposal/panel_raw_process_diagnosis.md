# Panel raw record: process-diagnosis consult (RC1-RC6, F1-F5)

Source: `/Users/dro/.claude/projects/-Users-dro-rice-sibyl/89c1550d-0cb2-44bf-8dfe-f2b3d8a06e4b/tool-results/mcp-expert-panel-panel_consult-1788974681282.txt` (`.result`, 68619 chars)

Legs returned: 7/7 (Gemini, OpenAI, Grok, DeepSeek, GLM, Kimi, Mistral). No error or usage-limit text present in any leg.

Everything below the next rule is the `.result` payload BYTE-VERBATIM. The only insertions are the `## ==================== LEG n/7: <Provider> ====================` lines placed immediately above each leg's own `**<Provider>:**` marker, and the BRIDGE PREAMBLE line at the top. Nothing is summarised, trimmed, or reflowed.

---

## ==================== BRIDGE PREAMBLE: prompt as sent + provider list ====================

## External Consultation
**Question:** Attack a diagnosis and five candidate fixes for a P0 process problem. Solo operator, ~460K-LOC prediction-market research system (Python/OCaml/R, ~500 systemd units on one host "gmk"), developed almost entirely through Claude Code sessions with a 7-leg external review panel before every merge. The operator's complaint: "the pace of development has slowed to a crawl because Claude constantly rediscovers how things work, then revises plans after expensive panel review." Merged PRs/month: 485 → 576 → 345 → 188 → 66 (May→Sep). I want you to tell me which of these fixes is wrong, which is missing, and what would make the operator's life worse.

=== MEASURED ROOT CAUSES (transcript forensics over 12 wrong claims in one 2-day session; every number below is verified against the JSONL) ===
RC1 — CHEAPER-PROXY SUBSTITUTION. 8 of 12 wrong claims were made while the correcting fact was ALREADY IN THE CONTEXT WINDOW. 3 of them were in the SAME tool result or sentence as the wrong claim. One was refuted 7 seconds later by a call already in flight. The model reached for a call graph, a filename, a PR body, a `MERGEABLE` token, a four-month-old comment, or a panel majority instead of re-reading the tool output it had.
RC2 — PROSE RULES DO NOT FIRE. 0 of 12 claims had the relevant lesson in loaded memory. 126 "feedback" memory files exist; the same lesson ("verify before asserting") appears under 21 distinct names; 9 files carry explicit "this is the 2nd/3rd time" markers; the write rate doubled in the month velocity collapsed. The single rule that would have caught 4/12 with zero extra tool calls ("quote the oracle in the same message or tag UNVERIFIED") was authored mid-session and evicted 16 minutes later.
RC3 — HARNESS FALSE-FRESHNESS. Context compaction dropped the memory index; every subsequent Edit to it returned "file state is current in your context — no need to Read it back." It was never re-read. The tool told the model its rules were loaded when they were not.
RC4 — NO ORACLE FOR THE RUNNING SYSTEM. 3 of 12 claims were genuinely not-loaded, and all three were facts whose ground truth lives only on gmk (/etc/sibyl/env contents, a live gate's min_n floor, a season-start date). An audit of 5 such facts found 4 have NO repo artifact carrying the answer; the repo's 10-layer doc-sync skill omits every gmk-resident fact by construction. Repo docs are 96% accurate on citation checks — stale docs are NOT the cause.
RC5 — CONTRADICTORY SOURCES, NO OWNERSHIP. 11 files disagree on whether one env var is set; 6 mutually inconsistent answers exist for a registry count; 5 sources give 3 answers for one unit's systemd scope. The declared "canonical" memory store (Serena) carries none of the 5 audited facts. CLAUDE.md is 332 lines / 75 KB against Anthropic's documented 200-line target and the repo's own 40 KB cap; Anthropic's exact words: "Bloated CLAUDE.md files cause Claude to ignore your actual instructions."
RC6 — COST ASYMMETRY. Every correction cost ONE tool call. The reviews that caught them cost 7 legs × 55–200 KB per round. In-loop self-review was calibrated at 1-in-5 detection. The panel catches minority-leg SOURCE READS; a majority that re-derives the prompt's own arithmetic inherits the prompt's error (5 of 7 legs confirmed a wrong prior; 6 of 7 endorsed a wrong "producer died" reading).
PRIOR AUTONOMY ATTEMPTS (verified): an "agent fleet" spec was killed by its own panel as "scaffolding grown larger than the thing it scaffolds"; a PG-backed dispatch loop works but starved because the human-supplied opt-in tag stopped being used; a 48-issue auto-filing flood was 8/48 signal and was fixed by signature coalescing; the newest autonomy agent runs on schedule and finds nothing eligible. Inference: every attempt stalled at the INPUT side (what to work on), never at output capability.
ANTHROPIC'S DOCUMENTED POSITION (fetched): CLAUDE.md <200 lines; path-scoped rules; subagents to keep research out of main context; hooks as the deterministic enforcement point; SessionStart hooks can inject context on start AND on compaction; auto-memory loads first 200 lines / 25 KB only; agent teams are EXPERIMENTAL, off by default, ~7× tokens, no session resumption, plain-text messages only; no persistent "architect/librarian/oracle" agent pattern is documented anywhere; Anthropic's own engineering blog says single-vs-multi-agent "remains open."

=== FIVE CANDIDATE FIXES ===
F1 — A LIVE-STATE ORACLE. Extend the existing read-only `sibyl doctor` (which already requires every Finding to carry `measured` raw values) with a `state` probe that dumps, with provenance: every SIBYL_* env var and which file set it; every unit's scope/enabled/active/last-fire; the registry's production model per domain and tag counts; per-domain ledger row/settled/unsettled counts with oldest-unsettled dates. Inject its output at SessionStart AND on compaction via hook. Rationale: RC4 — make the gmk facts the cheapest thing in context, not the most expensive.
F2 — ENFORCE AT THE ACTION, NOT THE CLAIM. Prose claims cannot be hooked. Consequential ACTIONS can. PreToolUse hooks on `gh pr merge`, `git push` to a PR branch, `systemctl stop/disable`, `gh issue create`, and `Agent` dispatch that refuse unless a session-local marker shows the relevant record (the PR's verdict comment, `gh issue list --search`, the survey file) was Read in this session within N turns. Rationale: RC1/RC2 — the rule fires deterministically at the point of damage.
F3 — RE-INJECT ON COMPACTION. A SessionStart hook matching the compaction event that re-reads MEMORY.md and the day's handoff record, and a rule that any Edit to MEMORY.md is followed by a Read. Rationale: RC3.
F4 — ONE OWNER PER FACT CLASS, AND CUT CLAUDE.MD IN HALF. Every fact class gets exactly one store; the Module Map moves out of CLAUDE.md into a GENERATED artifact (from imports + systemd units + env files, extending the existing `audit_wiring.py` ratchet); CLAUDE.md drops to <200 lines of rules, with facts replaced by pointers to the generator's output. Delete or demote stores that carry no authoritative fact (Serena's plans/ is 43% self-declared dead). Rationale: RC5, Anthropic's stated size guidance.
F5 — AUTONOMY AT THE INPUT, GATED BY THE PANEL. The operator says they accept ~90% of post-panel recommendations. The existing dispatch loop is fed by a master plan the panel has already reviewed; each item runs in a fresh subagent with a fresh panel; merges happen automatically when the panel returns no request-changes AND the item is not in an operator-only class (modeling changes, ledger restatements, money, systemd on gmk); operator-only items queue for a daily decision batch. The 48-issue flood is already fixed by coalescing; auto-filed issues must carry a signature and a "moved a gate?" score. Rationale: prior attempts stalled at input; the panel is the gate the operator already trusts; the operator stays on the decisions that are theirs.

=== QUESTIONS ===
Q1. RC1 is the plurality. Is F2 actually the fix for it, or does hooking actions leave the claim-level error intact and merely delay it? Is there a mechanism that forces re-use of visible evidence that I have not named?
Q2. F5 is the one the operator most wants and the one most likely to reproduce the 48-issue flood or the fleet-spec bloat. Where exactly does it fail, and what is the minimum version that does not?
Q3. Which fix, if adopted, makes things WORSE — more context, more tokens, more scaffolding, more prose? Say which and why.
Q4. What is missing? A root cause the six do not cover, or a fix that would dominate these five.
Q5. Sequence them. Which one first, and what is the measurable signal that it worked (not "fewer wrong claims" — something observable within a week).
**Providers:** Gemini, OpenAI, Grok, DeepSeek, GLM, Kimi, Mistral

---

## ==================== LEG 1/7: Gemini ====================

**Gemini:**
Here is the direct attack on the diagnosis and candidate fixes, structured exactly as requested.

### Q1. Does F2 fix RC1, or merely delay it? What is the missing mechanism?
**F2 merely delays it.** RC1 (Cheaper-proxy substitution) is a failure of *reasoning*, not a failure of *action execution*. If you hook `git push` or `gh pr merge` to require a `Read` tool call, the model will just perform a performative `Read`, ignore the contents (because the wrong mental model is already locked in), and push anyway. Hooking the final action leaves the corrupted claim-level reasoning intact and wastes context on failed validation loops. 

**The missing mechanism:** You force re-use of visible evidence via **Mandatory Verbatim Quoting (Extract-then-Assert)** baked into a structured output template, not a hook. The model ignores facts because summarizing prose is cheaper than exact extraction. If the PR description template or the `just pre-push` CI script contains a regex hook that rejects the commit *unless it contains a direct regex-matched exact quote* from the `sibyl doctor` output, the model is forced to route the exact tokens from the tool output into its generation stream, breaking the hallucination proxy.

### Q2. Where does F5 fail, and what is the minimum version that works?
**Where it fails:** F5 relies on "a fresh subagent with a fresh panel." Anthropic’s docs explicitly state agent teams are experimental, text-only, cannot resume sessions, and multiply tokens by ~7x. If the panel rejects the subagent’s PR ("request-changes"), the fresh subagent has no persistent memory of *why* it failed beyond the immediate feedback, leading to infinite retry loops (reproducing the 48-issue flood, but as PRs). Furthermore, master plans rot; a dispatched agent executing a stale master plan against live `gmk` state will fail.

**The minimum viable version:** **Externalize the dispatch loop entirely to the OS.** No Anthropic subagents. A standard `systemd` timer or external Python loop pops one item from the PG queue, spins up a standard, single-agent Claude Code session passing the task via `--prompt`, executes, calls the panel script, and terminates. If the panel approves, the external script merges. If the panel rejects, the external script halts that queue item and pages you. The autonomy lives in `cron`, not in Claude.

### Q3. Which fix makes things WORSE?
**F1 (A Live-State Oracle injected on compaction) makes things dramatically worse.** 
Dumping the state of ~500 systemd units, all SIBYL environment variables, ledger counts, and registry models on `SessionStart` *and every compaction* will instantly blow out the context window. It guarantees the model violates Anthropic’s 200-line / 25KB rule for instructions. By blindly pushing dense, highly volatile telemetry into the context on every compaction, you will *accelerate* the context compaction cycle (RC3) and drown out the actual task rules. The model will thrash, tokens will spike, and velocity will drop to zero. (The probe itself is good; *injecting* it automatically is fatal).

### Q4. What is missing? (Root cause or dominating fix)
**The missing fix: Path-Scoped `CLAUDE.md` files (The Anthropic-Endorsed Architecture).**
Your root causes (RC2, RC3, RC5) all stem from global rule bloat and memory eviction. The model has 126 feedback memory files and a bloated global `CLAUDE.md`. You are trying to load rules globally when they only apply locally. 
Anthropic explicitly recommends path-scoped instructions. Move the rules for the OCaml ledger into `src/ledger/CLAUDE.md`. Move the R prediction modeling rules to `models/CLAUDE.md`. 
**Why it dominates:** 
1. It physically prevents contradictory sources (RC5) because the model only sees the `CLAUDE.md` in the directory it is actively working on. 
2. It bypasses the false-freshness bug (RC3) because path-scoped files are injected deterministically by the Claude Code engine based on cwd, not by brittle regex hooks or the internal memory system. 
3. It keeps the global context tiny.

### Q5. Sequence them. Which one first, and the measurable signal?
1. **First: F4 (Cut CLAUDE.md / One Owner).** Rip the Module Map out of prose and into a generated artifact. Demote Serena. Cut `CLAUDE.md` below 200 lines. 
   * *Observable signal (< 1 week):* A steep drop in the frequency of "context compaction" events per session, and a drop in Claude explicitly asking "where should I look for X?".
2. **Second: The Missing Fix (Path-scoped CLAUDE.md files).** Distribute the surviving rules from F4 into directory-specific instruction files.
3. **Third: Modified F1 (Live Oracle as a PULL tool).** Build the `sibyl doctor state` command so the ground truth exists, but force Claude to run it manually (`PULL`) rather than injecting it via hook (`PUSH`).
4. **Fourth: Modified F2 (Action Hooks).** Add `PreToolUse` on `git push` enforcing that `sibyl doctor state` was run, stopping unverified pushes. 
5. **Fifth: Modified F5 (OS-level Autonomy).** Turn on the external cron dispatch only after the above have proven they keep PRs clean. Kill F3 entirely.

---

## ==================== LEG 2/7: OpenAI ====================

**OpenAI:**
The diagnosis is mostly right, but it conflates “most frequent error” with “largest source of delay.” F2 does not fix RC1. F1 and F5 are directionally right but harmful as written. The missing intervention is a cheap, enforced evidence gate before the seven-leg panel.

`★ Insight ─────────────────────────────────────`
The scarce resource is neither model capability nor merge capacity. It is operator attention multiplied by late, seven-way review. The design objective should therefore be “fail cheaply before fanout,” not “make the model remember more.”
`─────────────────────────────────────────────────`

| Fix | Verdict | Necessary correction |
|---|---|---|
| F1 | Correct need, harmful delivery | Query live state on demand; never inject the complete host dump |
| F2 | Not an RC1 fix | Use as damage containment, with predicates bound to exact values and SHAs |
| F3 | Correct but too literal | Reinject a small versioned index, not whole memory/handoff files |
| F4 | Strongest structural fix | Define authority by fact type and time: intended state versus observed state |
| F5 | Correct bottleneck, unsafe scope | Start with one bounded, operator-selected queue lane; no autonomous discovery |

## Q1: F2 does not fix RC1

A marker proving that a file was read does not prove that its contents were understood or used. RC1 already demonstrates that: evidence was present, sometimes in the same sentence, and the wrong conclusion was still produced.

As proposed, F2 would create “tool-call theater”:

- A ceremonial reread satisfies the marker.
- “Within N turns” is unrelated to freshness or correctness.
- The read might be of the wrong or stale source.
- The model can read the correct verdict and still mischaracterize it.
- A merge/push hook fires after the expensive plan and panel review have already happened.

It can also deadlock ordinary workflow. A push cannot require a panel verdict for that SHA because the SHA must first be pushed before the panel can review it.

Keep F2, but make it action-specific:

- `gh pr merge`: all required panel legs completed against the exact current head SHA, no request-changes or ambiguous verdicts, CI current.
- `git push`: `just pre-push` passed against the current tree—not a prior panel verdict.
- `gh issue create`: computed signature checked against existing open and recently closed issues.
- `systemctl`: exact unit identity and current live state recorded.
- Agent dispatch: a leased, unexpired, explicitly eligible queue item exists.

There is no reliable mechanism to force a language model to attend to visible evidence. The workable substitute is to prevent unsupported claims from advancing to an expensive stage.

Add a small, generated evidence manifest before panel dispatch. Each material premise carries:

- Exact raw value or short excerpt.
- Source path/tool result and digest.
- Observation timestamp for live facts.
- Authority class: desired configuration, observed live state, historical record, or inference.
- `VERIFIED`, `CONFLICT`, or `UNVERIFIED`.

A deterministic check can prove that the excerpt/value actually appeared in captured output. Arithmetic and structured comparisons should be recomputed mechanically. A single fresh, narrow fact-check pass can test whether prose claims are entailed by their evidence. Only then fan out to seven legs.

That does not eliminate casual conversational mistakes. It prevents them from becoming panel inputs.

## Q2: Where F5 fails

F5’s main error is treating a panel-reviewed master plan as durable authorization for future autonomous interpretations. That is approval laundering: the plan may be valid while an individual task is stale, underspecified, blocked, or much riskier than its title suggests.

Other failure points:

- The claimed 90% acceptance rate is selection-biased: the operator previously selected what reached the panel.
- Signature coalescing prevents duplicate issues, not 48 distinct low-value issues.
- A “moved a gate?” score is not a value or eligibility function.
- Fresh worker plus seven fresh reviewers for every small item can lower throughput through token and setup multiplication.
- Automatic repair loops can repeatedly change the reviewed SHA and silently consume more panel rounds.
- The operator-only list is incomplete. Schema migrations, ingestion semantics, evaluation logic, data lineage, destructive backfills, and generated research outputs can corrupt data without touching money or systemd.
- A daily exception queue can become the new job the operator cannot afford.

The minimum safe version is a single-lane executor:

1. The operator or panel deposits a finite, explicit work item. No autonomous discovery, issue creation, decomposition, or reprioritization.
2. Each item specifies scope, permitted/forbidden paths, acceptance command, risk class, maximum diff, expiry, and stop conditions.
3. WIP is one. No descendant agents and no recursive issue creation.
4. One bounded implementation attempt produces a draft PR.
5. `just pre-push` and the pre-panel evidence gate pass.
6. All seven legs review the exact head SHA. Any code change invalidates the verdict and requires another complete review.
7. Ambiguity, budget excess, missing tests, conflicts, or risky paths stop the item and batch it for the operator.
8. Run initially in shadow mode or stop-before-merge mode. Enable exact-SHA automerge only for a narrow allowlist after measured pilot success.

Pilot it on three to five low-risk, operator-selected items. That tests the input-to-output path without building a fleet.

## Q3: What makes things worse

F1 as written most directly worsens the current pathology.

Dumping every environment variable, roughly 500 units, registry state, and ledger counts at every start and compaction will:

- Consume context and trigger compaction sooner.
- Dilute the few facts relevant to the current task.
- Turn fast-changing observations into stale in-context assertions.
- Increase transcript and panel token volume.
- Potentially expose secrets: `SIBYL_*` values must not automatically be emitted into transcripts.

Make the oracle typed and on demand:

```text
sibyl doctor state env SIBYL_X
sibyl doctor state unit foo.service
sibyl doctor state registry domain-name
sibyl doctor state ledger domain-name
```

Inject only its availability, schema version, observation timestamp, and perhaps a compact anomaly summary. Values that may contain credentials should be reported as presence, source, and a non-reversible digest unless explicitly allowlisted.

F5 as written has the largest operational blast radius. It could turn the operator’s development slowdown into an around-the-clock exception-management queue.

F3 also needs restraint. “Read MEMORY.md after every edit” spends tokens without proving retention. Reinject a compact, versioned index and verify its version/hash after a forced-compaction test.

## Q4: What is missing

Two things are missing.

First, the analysis is count-weighted rather than cost-weighted. Eight RC1 errors out of twelve establish the plurality of errors, not the plurality of lost operator time. One live-state hunt or one repeated panel round may cost more than all eight cheap mistakes combined. The 12-claim sample also does not by itself explain an 86% decline in monthly merges.

Record a flow ledger for each PR:

- Discovery start.
- First stable plan.
- Implementation start/end.
- Pre-panel rejection count.
- Panel dispatch and completion.
- Revision rounds.
- Current head SHA per verdict.
- Merge.
- Operator-touch minutes.
- Panel bytes/tokens.
- Diff size and work class.

The missing root cause may be stated as: **there is no cost-escalation boundary between cheap factual drafting and expensive panel adjudication.** The panel is being used partly as a source reader and premise checker.

The dominating missing fix is therefore:

> A panel-ingress gate that requires an evidence manifest, performs deterministic fact checks, and runs one narrow fact-verification pass before permitting seven-way fanout.

Second, F4 needs a more precise ownership model. “One owner per fact class” is insufficient unless it separates:

- Intended state: configuration/source control.
- Observed state: timestamped `sibyl doctor` result.
- Historical state: immutable event/log record.
- Derived state: generated output with generator version and source digests.

A generated artifact is a view, not a new authority. Otherwise F4 merely creates a twelfth conflicting source.

## Q5: Sequence and one-week signals

1. **Instrument and enforce the missing panel-ingress gate first.**

   Run it observe-only for a day, then enforce it. Within a week measure:

   - Seven-leg fanouts prevented before review.
   - Percentage of submissions with complete evidence on first attempt.
   - Panel rounds per merged PR.
   - Panel bytes/tokens per merged PR.
   - Time from first panel dispatch to merge.

   The strongest success signal is not fewer bad claims; it is fewer seven-leg rounds spent correcting premises.

2. **Apply F4: authoritative-source registry and CLAUDE.md reduction.**

   Signal: CLAUDE.md below both limits; the five audited fact questions resolve to one declared authority each; the contradiction audit reports zero unresolved same-type authorities.

3. **Build F1 as a narrow oracle, not a context dump.**

   Signal: each audited live-state question is answered with provenance and observation time in one command, while SessionStart injection remains under a strict byte budget.

4. **Apply corrected F3.**

   Signal: a forced compaction test shows the same small memory-index version/hash before and after compaction, with no false “already current” result.

5. **Retain corrected F2 as defense in depth.**

   Signal: blocked actions report the exact failed predicate—SHA mismatch, stale live observation, missing issue-signature search—not merely “you have not read file X recently.” Track false-block rate.

6. **Pilot the minimal F5 last.**

   Signal: three to five operator-selected items traverse the single lane with zero synthesized issues, bounded panel rounds, no risk-class escapes, and fewer operator-touch minutes than equivalent manual items.

The shortest verdict is: **F2 is mislabeled, F1 is over-injected, F5 is over-scoped, F3 is too prose-heavy, and F4 is right but incomplete. Build the cheap pre-panel evidence boundary first.**

---

## ==================== LEG 3/7: Grok ====================

**Grok:**
**F5 is the wrong fix. F2 is the wrong layer for RC1. Naive F1 is the context bomb. What is missing is a pre-panel evidence gate plus a memory-write ratchet. Do F4, then a *scoped* F1, then F2 shifted left onto the panel, then a tiny F3. Do not do F5.**

---

### Q1 — F2 does not fix RC1. It delays damage past the expensive event.

RC1 is attention/source-preference, not missing information. 8/12 wrong claims had the correcting fact **already in the window**; 3 were in the **same tool result**. Hooking `gh pr merge` / `git push` / `systemctl` leaves those claims untouched. The crawl is not a bad merge. It is: wrong claim → 7-leg panel → plan revision → another panel. F2 fires *after* that bill is paid. It is a last-line brake on gmk/git, useful for RC4-class actions, worthless against the velocity complaint.

It also cannot force reuse of visible evidence, because prose claims are unhookable (you already noted that) and because the cheaper proxy is *shorter* than the tool dump. A filename, a `MERGEABLE` token, a four-month-old comment, a panel majority — those win on salience, not on retrieval cost.

Unnamed mechanisms that actually target RC1:

1. **Distill, don’t dump.** A PostToolUse hook that extracts short `measured` tuples (env=value, min_n=12, last-fire=ISO) into a sticky ≤2 KB block. The model substituted proxies *because the real evidence was long*. Make the oracle the cheapest token in the room.
2. **Hook the panel dispatch, not the merge.** Refuse to spend 7×55–200 KB unless the plan/PR body cites `measured` values or is tagged `UNVERIFIED` per claim. That is F2 moved to the actual cost center.
3. **Kill competing short proxies.** RC1’s sources were call graphs, PR bodies, old comments, majorities. F4 (one owner, generated map, CLAUDE.md cut) is the RC1 fix among the five, not F2.
4. **Override the harness lie.** “File state is current — no need to Read” *is* a cheaper proxy manufactured by the tool. A rule to Read after Edit is RC2 (won’t fire). A hook that issues the Read or strips that message is the fix. F3 as written (another prose rule) will not.

There is no reliable in-model “re-read what you already have” switch. 0/12 had the lesson loaded; the one rule that would have caught 4/12 was evicted in 16 minutes. Determinism has to sit outside the model, *before* the panel.

---

### Q2 — F5 fails at three measured facts, not at “input starvation.”

The inference “every attempt stalled at input, never at output capability” is the wrong read of the same data. Output of a proxy-substituting model is not constrained by lack of tickets. It is constrained by rediscovery + panel revision. Feeding it more tickets multiplies the waste.

Exact failure points:

- **Fresh subagent = institutionalised rediscovery.** RC1–RC4 get worse with no session history. This *is* the complaint, scheduled.
- **The panel is not a fact oracle (RC6).** 5/7 confirmed a wrong prior; 6/7 endorsed a wrong “producer died” reading; in-loop self-review is 1-in-5. “No request-changes” ≠ true. Auto-merge on that gate is how research-data corruption happens. Yesterday’s finding already said the review layer only catches the cheap class and the author offloads verification onto it. F5 automates that offload.
- **90% accept rate does not transfer.** That rate is on *operator-chosen* work. A master-plan mill has a worse prior. The 48-issue flood was 8/48 signal; coalescing stops duplicate *issues*, not 48 distinct PRs each eating a 7-leg.
- **Nested 7-legs × N items** is the fleet spec that the panel already killed (“scaffolding grown larger than the thing it scaffolds”). Anthropic: agent teams experimental, ~7× tokens, no session resumption. You cannot afford 8 hours a day; F5 makes you the exception-queue for the 10% plus an expanding operator-only class.

Minimum version that does not reproduce it:

- Keep the existing dispatch loop and the existing opt-in tag.
- Feed it only from the already-reviewed master plan.
- Morning batch of **≤3 YES/NO**, 15 minutes, not a tag you forget.
- Each item carries a **scoped F1 snapshot**. No new agent type.
- **No auto-merge. No per-item nested panel. No auto-filed work.** WIP=1.
- Operator-only class stays operator-only and is not “queued for later automation.”

That is barely F5. Treat it as a later privilege, not a fix. If F1/F4 have not moved week-1 metrics, do not build it.

---

### Q3 — F5 makes the operator’s life worse. Naive F1 is the runner-up.

**F5:** more tokens (~7×), more scaffolding (the thing already killed once), more panel invocations, more prose (master plan, classifier, gate-score, daily batch). It increases the cost-asymmetry in RC6. Wrong autonomous merge costs you corrupted research data and evening cleanup, not money.

**F1 as specified is the F1–F4 own-goal.** “Every unit’s scope/enabled/active/last-fire” × ~500 units, plus env, registry, ledger, injected on start *and* compaction, is another 75 KB CLAUDE.md. Anthropic’s words already on your desk: bloated always-on text causes the model to ignore instructions. That is RC5 applied to the oracle. A live dump that large also becomes a new cheaper proxy: the model will cite a unit name from the wall of text instead of the one line it needed.

F3 re-injecting the 126-file memory swamp is the same class: more prose, still 0/12. F2 and a *subtractive* F4 do not have this shape.

---

### Q4 — Missing RC and dominating fix

Covered well: RC1–RC5 as information/ownership/harness problems. Under-covered:

- **RC1 is salience, not absence.** Facts in-window still lose to short proxies. None of the five distills tool output.
- **RC6 has no fix in F1–F4.** F5 pretends it is false.
- **Memory write amplification is the failed control loop.** 126 files, 21 names for one lesson, write rate doubled as velocity died, 9 “Nth time” markers. Adding rules is how you got here. RC2 is not “rules weren’t loaded hard enough.”
- **The 10-layer doc-sync omitting gmk is a policy bug, not just a missing probe.**
- **False-freshness is a tool bug.** F3 works around it; nobody disables the lie.

Dominating fix, not in the five: **a cheap evidence gate before the 7-leg, plus a ban on new memory files.**

- Machine-check (script, not a model): every consequential claim in the plan/PR quotes a `measured` value from the oracle or a tool-result, or is tagged `UNVERIFIED`. Fail `just pre-push` / refuse panel dispatch otherwise.
- Ratchet: refuse to add a feedback file whose signature already exists; collapse the 21 names of “verify before asserting” to one line in the cut CLAUDE.md; delete or demote Serena `plans/` (43% self-declared dead) rather than re-injecting it.
- Anthropic’s actual documented pattern you are not using: **ephemeral research subagent returns a short brief; main session never holds the search.** Not a persistent architect/librarian (undocumented, correctly avoided).

That gate is what yesterday’s panel asked for: stop offloading cheap-fact verification onto seven reviewers. It is also the only thing that attacks RC6 without touching the “7-leg stays” constraint — you still panel every merge; you just stop paying 7 legs to re-derive arithmetic that a regex could flag.

---

### Q5 — Sequence

**F4 → scoped F1 → F2-shifted-left → tiny F3 → F5 never in the proposed form.**

**First: F4.** Subtractive, matches “rip unused harness,” matches Anthropic’s <200-line / path-scoped rule, matches RC5, and removes the short contradictory proxies that feed RC1. Do it by extending `audit_wiring.py` (already a ratchet) so the Module Map is generated from imports + units + env files; CLAUDE.md becomes pointers + rules only; one owner per fact class; Serena `plans/` off the load path. Do *not* wait for F1 to become source #12 in an 11-file disagreement.

**Week-1 signal (not “fewer wrong claims”):**

- `CLAUDE.md` ≤ 200 lines / under the 40 KB cap (diff the file).
- Generated Module Map exists; `just pre-push` **fails** if it is stale (you will see the failure).
- Load-path file count: Serena `plans/` and duplicate fact stores not opened at SessionStart (transcript / hook log).
- Always-on context bytes at SessionStart drop by roughly half (hook log, observable the next morning).

Then **scoped F1**: a `sibyl doctor state` that emits *short* provenance tuples for the working set (the SIBYL_* vars, the units matching cwd/domain, ledger counts for those domains) — not 500 units. Inject that stub on SessionStart and compaction. Probe-on-demand for the rest. Week-1 signal: injection ≤ ~8 KB in the hook log; a session that needs `min_n` or `/etc/sibyl/env` quotes `measured` from the probe.

Then **F2 on panel dispatch + merge + gmk-mutating commands**, keyed on “this session Read the oracle / verdict / survey within N turns.” Week-1 signal: hook **denies > 0** in the first days (proves it fires, unlike prose); **panel rounds per merged PR** drop (the actual crawl metric).

Then **F3**: re-inject *only* the scoped oracle + today’s handoff + the cut CLAUDE.md. Hook-forced Read after Edit to MEMORY.md. Do not re-inject 126 lessons. Week-1 signal: post-compaction transcript contains the oracle stub; the false-freshness message is no longer followed by a skipped Read.

F5 stays on the shelf until those signals move. The 7-leg rule is unchanged. The operator’s day job is protected by *removing* context, stores, and autonomy, not adding them.

---

## ==================== LEG 4/7: DeepSeek ====================

**DeepSeek:**
## Short verdict

The diagnosis is internally consistent and the six RCs are real. The main gap is that most of the fixes still treat the model’s free-text claims as the unit to be policed. RC1 and RC6 are caused by attention/aggregation failures, not by missing rules or missing hooks. So the highest-leverage change is not more context, more memory, or action hooks; it is making factual claims structured and generated, and making the panel review claims against raw evidence rather than prose summaries.

---

## Q1 — Is F2 the fix for RC1?

No. F2 is a backstop, not a fix.

RC1 is a generation-time failure: the model reaches for a cheaper token — call graph, filename, a `MERGEABLE` token, a panel majority — while the correct fact is already visible. F2 moves the checkpoint to the last consequential action. By the time `gh pr merge` is blocked, the wrong claim has usually already been written into the plan, the PR body, the review summary, or the issue text. The damage has already shaped the model’s subsequent reasoning and possibly the panel’s vote.

The “session-local marker shows the record was Read within N turns” is itself a cheap proxy. The model can read the correct record, satisfy the hook, and still assert the wrong fact. It adds ritual reads and token overhead without changing the substitution behavior.

A mechanism not named:

**Make the oracle the writer of factual claims, not just a source to paraphrase.**

For every fact class, generate a small block — from `sibyl doctor`, `audit_wiring.py`, or another oracle — carrying the measured value and a content hash. PR/issue/plan templates include that block verbatim. The model writes reasoning around the block, but it cannot edit or restate the factual block. Hooks can enforce immutability of that block.

This removes the model’s ability to assert the cheap fact in free prose. The evidence is not something it has to remember to re-read; it is the only thing that appears in the factual section.

A cheaper variant: a dedicated `EvidenceCheck` subagent that receives only the specific tool output and the proposed claim, then returns `ENTAILED`/`NOT_ENTAILED` with a quote. That runs before panel review and is not in the five fixes.

---

## Q2 — Where F5 fails, and the minimum version that does not

F5 fails at the panel/merge boundary.

The panel’s “no request-changes” is not the same as “correct.” RC6 shows that 5 of 7 legs confirmed a wrong prior and 6 of 7 endorsed a wrong “producer died” reading when the prompt contained the error. Under F5, those become auto-merges. The panel does not catch the expensive class of error; it catches the cheap class. F5 would convert the panel’s false-negative rate into an unreviewed-merge rate.

It also fails on the input side. Prior autonomy attempts stalled because the human-supplied opt-in tag stopped being used, not because the output side was weak. F5 assumes the master plan is well-segmented and continuously maintained. If it is not, the dispatch loop starves or spawns low-quality items.

The scaffolding risk is real: fresh subagents plus fresh panels plus operator-only classifiers plus signatures plus coalescing is another fleet-spec. Agent teams are experimental and ~7× tokens; panels are already 7 × 55–200 KB per round.

Minimum version:

- No auto-merge.
- The system produces a merge candidate with panel verdict and evidence hash.
- Operator gets a one-click approve/reject.
- One item at a time, or a daily batch capped at 3.
- The panel reviews discrete claims with raw evidence attached, not a PR summary.
- Auto-merge is forbidden even if the panel returns no request-changes unless the item is in a mechanically reversible, non-modeling class and all per-claim votes are `CONFIRMED`.
- Dispatch runs from a rolling plan with an explicit opt-in tag; if the queue is empty, it does not invent issues.

That version keeps the panel as a gate but preserves the operator’s final decision and prevents unreviewed research-data corruption.

---

## Q3 — Which fix makes things worse?

F1, as specified, is the one most likely to make life worse.

A broad `state` probe dumping every `SIBYL_*` env var, every unit, ledger counts, and registry counts at SessionStart and on compaction is effectively a new 75 KB CLAUDE.md. It adds context, adds tokens, and gives the model many more cheap proxies. RC1 is exactly about substituting salient, cheaper tokens; a large state dump increases the number of such tokens.

The dump is also a snapshot. If it is stale, the model will treat it as fresh — the same false-freshness failure as RC3. It can also become yet another source that disagrees with existing files, worsening RC5.

If F1 is implemented, it must be scoped to the five audited gmk-resident facts, kept under roughly 1 KB, stamped with a TTL/hash, and refreshed by the hook. The broad version is worse than doing nothing.

F5 as specified would also make the operator’s life worse, but that is covered in Q2.

---

## Q4 — What is missing?

The six RCs stop at the model. The missing root cause is that the second line of defense — the panel — is itself unstructured and inherits the prompt’s errors.

RC6 shows that a majority of legs re-derive the prompt’s arithmetic and thereby inherit the wrong prior. None of the five fixes address this directly. F5 actually relies on the same panel and would amplify the problem.

The missing fix is a claim-level panel protocol:

- Each leg receives one discrete claim and the exact raw evidence for that claim.
- The leg must return `ENTAILED` or `CONTRADICTED` with a verbatim quote.
- Aggregate per claim, not per overall PR.
- Require all legs to `CONFIRM` before a merge candidate is accepted.

This would dominate F2 and F5 because it attacks RC6 directly and makes the panel’s output mechanically checkable.

A second missing part is closed-loop feedback: when a later incident finds a panel miss, the specific leg and evidence step should be updated. That closes the loop the operator currently experiences as “expensive panel review, then revisions anyway.”

---

## Q5 — Sequence and observable signals

1. **F4 first — but scoped as a generator, not another memory file.**  
   Do the CLAUDE.md cut and the single-owner cleanup in one pass.  
   **Signal within a week:** CLAUDE.md is below 200 lines; the 11-file env-var disagreement resolves to one generated owner in `audit_wiring.py` output; a fresh session query about the audited facts returns one answer with one source.

2. **F3 second — cheap and immediate.**  
   Add the compaction re-injection hook and the “Edit MEMORY.md is followed by a Read” rule.  
   **Signal within a week:** hook log shows MEMORY.md re-read after compaction; no `file state is current` false-freshness event on the memory index.

3. **Scoped F1 third — only the five gmk facts.**  
   Do not dump the whole system. Use a small `<1 KB` `SIBYL_STATE` block with a hash/TTL.  
   **Signal within a week:** model answers the five audited gmk-resident facts correctly in a fresh session with zero extra tool calls.

4. **F2 fourth — limited to irreversible/consequential actions.**  
   Apply hooks to `gh pr merge`, `systemctl stop/disable`, and issue creation only.  
   **Signal within a week:** number of blocked actions missing the evidence marker; false-positive rate near zero.

5. **F5 only after the Q4 claim-level panel protocol is in place, and only in the no-auto-merge operator-approve form.**  
   **Signal within a week:** one-item cycle time, panel per-claim confirmation rate, and zero unreviewed merges.

Do not start with F5, even though the operator wants it. Start with F4 because it reduces the context noise that drives RC1 and RC5, and its result is measurable the same week.

---

## ==================== LEG 5/7: GLM ====================

**GLM:**
## Q1 — Does F2 fix RC1?

**No. F2 is a safety net for a different failure mode.** RC1's plurality case is: the correcting fact was *already in the context window* — 8 of 12, with 3 in the same tool result or sentence as the wrong claim. F2's mechanism ("refuse unless the relevant record was Read in this session within N turns") is satisfied when the record *was* read. The marker is set. The model still substitutes a cheaper proxy (call graph, filename, `MERGEABLE` token, old comment, panel majority) instead of re-reading the tool output it already has. F2 fires at the action — `gh pr merge`, `git push`, `systemctl stop` — but by then the expensive panel review has already occurred on a PR whose claims were wrong. F2 prevents the *damage* (wrong merge) but not the *cost* (panel review of a wrong-claim PR). It catches "never looked at the source at all" (which is RC4 territory), not "looked at it but reached for a proxy."

**The mechanism you have not named: a Stop-hook provenance contract.** Your `sibyl doctor` already requires every Finding to carry `measured` raw values — a provenance contract for the diagnostic module. Apply the same contract to the assistant's own claims via a Stop hook:

- On Stop, scan the last assistant message for factual assertions (regex against a vocabulary list you define: `SIBYL_*`, unit names, `count`, `total`, `active`, `enabled`, `scope`, `settled`, `unsettled`, `min_n`, etc.).
- If assertions are present, require either (a) an inline quote from a prior tool result (block-quote or fenced-code with a turn reference), or (b) an explicit `[UNVERIFIED]` tag on each bare assertion.
- If neither is present, inject: *"Your message contains assertions about system state without quoted evidence. Quote the relevant tool output line or tag each assertion [UNVERIFIED]. Then continue."*

This is deterministic. It fires on every turn regardless of compaction (unlike memory rules, which RC2 shows do not fire). It forces the model to either re-use visible evidence (quoting forces re-reading) or explicitly disclaim — which makes the claim visible to the panel as unverified. It addresses RC1 at the claim level, not the action level.

The weakness: the vocabulary regex has false positives ("the plan is to…"), but false positives just cause a re-prompt the model handles by tagging. The alternative — semantic parsing of which sentences are factual claims — is itself a model task, expensive and unreliable. The vocabulary approach is good enough.

---

## Q2 — Where F5 fails, and the minimum version that does not

**F5 fails at four points:**

1. **The panel inherits the session's errors (RC6), and F5 removes the operator's 10% rejection as the last defense.** RC6 measured that 5 of 7 legs confirmed a wrong prior and 6 of 7 endorsed a wrong "producer died" reading — the majority re-derives the prompt's arithmetic and inherits its error. F5 auto-merges when the panel returns no request-changes. But "no request-changes" from a panel that inherits errors means auto-merging wrong PRs. The operator's current 10% rejection rate catches some of these. F5 removes the operator from 90% of merges — including the subset the panel wrongly endorsed.

2. **Fresh subagents have *less* context, so they rediscover *more*.** RC1's problem is the model not using facts already in context. A fresh subagent starts with no session context at all — only whatever F1/F3 inject. The rediscovery problem the operator complains about ("Claude constantly rediscovers how things work") gets *worse*, not better, because the subagent has no accumulated session knowledge to draw from.

3. **The input problem is "what is *correct* to work on," not "what to work on."** Prior autonomy attempts stalled at the input side, but the stall was not just task selection — it was that the master plan items themselves contain wrong claims (authored by sessions with the same RC1–RC6 problems). A fresh subagent executing a wrong plan produces a wrong PR. The panel reviews the PR, not the plan's factual correctness. The error propagates through the gate F5 trusts.

4. **The decision flood reproduces.** The 48-issue auto-filing flood was fixed by signature coalescing, but coalescing fixed *filing*, not *decisions*. F5's operator-only items queue for a daily decision batch. If the loop generates 48 operator-only items, the operator faces 48 decisions — the same flood in a different shape.

**Minimum version that does not fail:**

- **No auto-merge.** Auto-generate PRs and auto-run panels, but the operator approves every merge. This removes the writing bottleneck (Claude generates the PR) without removing the quality gate (operator catches panel-inherited errors). The operator's complaint is pace, not approval effort — they accept 90% already. The bottleneck is generating correct PRs, not clicking merge.
- **One item in flight at a time.** No fleet. No parallel subagents. One task → one subagent → one panel → operator decision → next task. Prevents the flood and the fleet-spec bloat that killed the prior attempt.
- **Queue items are pre-scoped with a definition-of-done, not free-form plan entries.** Each item carries: the files to touch, the claims it depends on (each with a source or `[UNVERIFIED]`), and the acceptance test. This prevents the "what to work on" stall because the scope is determined before dispatch.
- **Deploy only after F1 + F3 + F4 are measured.** Without the oracle, memory re-injection, and single-source facts, the subagent rediscovers even more than the current session.

---

## Q3 — Which fix makes things WORSE

**F5.** It is the only fix that adds more of every dimension the operator is trying to reduce:

- **More context:** Each fresh subagent needs full context injection (F1's oracle, F3's memory, F4's facts). Without those in place, the subagent rediscovers more than the current session. With those in place, each subagent still pays the full injection cost on every launch — 100 items = 100 full context loads.
- **More tokens:** Each item is a complete session. 100 items = 100 sessions × full context + full panel review (7 legs × 55–200 KB per round). The panel review cost does not decrease — it multiplies.
- **More scaffolding:** Dispatch loop, subagent management, auto-merge logic, operator-only classification, signature + "moved a gate?" scoring, queue management. This is precisely the "scaffolding grown larger than the thing it scaffolds" that killed the fleet spec. F5 *is* the fleet spec with a panel gate bolted on.
- **More prose:** 100 panel reviews = 100 × 7 legs of prose. The panel's prose is the most expensive token in the system (RC6: 55–200 KB per leg per round). F5 multiplies the most expensive resource.

And it reproduces every prior autonomy failure pattern:
- Fleet spec killed as scaffolding-too-large → F5 is scaffolding
- 48-issue flood → operator-only queue floods
- Dispatch loop starved (input tag stopped being used) → master plan input has the same stall risk
- Newest agent finds nothing eligible → F5's eligibility check (panel no-request-changes AND not operator-only) can produce "nothing eligible" at the same rate

---

## Q4 — What is missing

**Missing root cause: RC7 — the revision loop is a cold start.** When the panel catches an error, the revision session starts fresh (or continues in a degraded post-compaction context). The panel's feedback enters the revision session as prose — which RC2 proves does not fire (0 of 12 claims had the relevant lesson in loaded memory; the write rate *doubled* as velocity collapsed). So the revision rediscovers, makes new errors, the panel reviews again, and the loop repeats. This is the direct mechanism behind "pace slowed to a crawl": not that each session is slow, but that each PR requires multiple session→panel→revision cycles because the panel's feedback doesn't survive into the revision as an enforceable constraint.

None of F1–F5 break this loop:
- F1 makes gmk facts cheap but doesn't carry panel feedback forward.
- F2 blocks damage but doesn't improve revision quality.
- F3 re-injects memory on compaction, but the memory is the 126-file bloat that RC2 shows doesn't fire.
- F4 reduces bloat but doesn't create a revision-specific feedback channel.
- F5 accelerates the loop (more items) without fixing the loop's error rate.

**The fix that would dominate: a structured revision contract + pre-implementation claims manifest.**

Two parts:

1. **Pre-implementation claims manifest.** Before Claude writes code, it produces a claims manifest — a list of every factual assertion the implementation depends on, each with a source (tool result turn, `sibyl doctor state` section, or `[UNVERIFIED]`). The Stop hook enforces the provenance format (from Q1). The panel reviews the *manifest*, not the code. If a claim is `[UNVERIFIED]`, the panel verifies or rejects it. Only when all claims carry a verified source does Claude implement. This shifts the expensive panel review from post-code (where revision touches code, tests, docs) to pre-code (where revision touches one line of the manifest). The panel reviews a structured artifact instead of re-deriving arithmetic from a PR — which directly addresses RC6 (panel inheriting the prompt's errors).

2. **Panel-to-session structured feedback.** When the panel catches an error in a post-implementation review, its feedback is converted to a machine-readable constraint: `{claim: "...", correct_value: "...", source: "tool result #N" or "sibyl doctor state: section X" or "file Y:line Z", rule: "quote this source before asserting this claim"}`. This constraint is injected by a SessionStart hook into the revision session. The revision session must satisfy the constraint (quote the source) before proceeding — enforced by the same Stop-hook provenance contract. The panel's finding survives as a hard constraint, not as evicted prose.

This dominates F2 (enforces at the claim, not just the action), dominates F3 (the rule is in the hook, not in evictable memory), and is a prerequisite for F5 (the panel can only be trusted as an auto-merge gate if it reviews claims, not re-derived arithmetic). It does not replace F1 (the oracle is still needed for gmk facts to be quotable) or F4 (single-source facts are still needed for the manifest to have unambiguous sources).

---

## Q5 — Sequence

**1. F3 — Re-inject on compaction. First.**

Rationale: It is the quickest to deploy (a SessionStart hook matching the compaction event + a rule that Edits to MEMORY.md are followed by Reads). It fixes a *harness bug* (RC3: false-freshness — the tool tells the model its rules are loaded when they are not). A harness bug is worse than a content bug because it undermines the trustworthiness of every other fix — if the model believes its rules are loaded when they aren't, no amount of rule-writing matters. F3 restores the integrity of the memory system, which is a prerequisite for F1 and F4 to be trusted.

Signal (within a week): In post-compaction transcript JSONL, grep for a known MEMORY.md line. It should appear in context after every compaction event. Zero occurrences of "file state is current — no need to Read it back" in response to MEMORY.md Edits after compaction. Binary, observable immediately.

**2. F1 — Live-state oracle.**

Rationale: Additive — extends the existing read-only `sibyl doctor` with a `state` probe. Directly addresses RC4 (gmk-resident facts not in repo). Its output becomes a quotable source for the Stop-hook provenance contract and a data source for F4's generated Module Map. Deploy after F3 so the oracle output survives compaction.

Signal: `sibyl doctor state` runs and outputs every `SIBYL_*` env var with provenance (which file set it), every unit's scope/enabled/active/last-fire, registry production model per domain + tag counts, per-domain ledger row/settled/unsettled counts with oldest-unsettled dates. In post-deployment transcripts: zero claims about gmk-resident facts (env vars, unit scope, registry count, ledger count) that are not backed by the oracle output in context. Measurable via grep of session JSONL for the fact keys.

**3. F4 — One owner per fact, cut CLAUDE.md in half.**

Rationale: The only fix that *reduces* context. Foundational for the provenance contract (claims need unambiguous sources) and for F1's oracle (it needs a single home). The generated Module Map (from `audit_wiring.py` + imports + systemd units + env files) uses F1's oracle output as a source. Deploy after F1 so the generator has the oracle to draw from.

Signal: `wc -l CLAUDE.md` < 200. `audit_wiring.py` generates Module Map with zero drift on two consecutive runs. Serena's `plans/` directory is <10% self-declared dead (or deleted). Initial SessionStart context token count (measurable via session log or `just pre-push`) drops by ≥30% from pre-F4 baseline.

**4. F2 — Enforce at the action.**

Rationale: Safety net. Deploy after F1 so the "relevant record" the hook checks for can include the oracle output. Does not fix RC1 at the claim level (see Q1) but prevents damage from unverified claims reaching merge/push/systemctl. Independent of F4 but more useful with single-source facts (the hook knows what to check).

Signal: In transcripts, zero `gh pr merge` / `git push` to PR branch / `systemctl stop|disable` / `gh issue create` / `Agent` dispatch calls that bypass the Read-within-N-turns check. Every such call has a corresponding session-local marker showing the relevant record was Read. Measurable via grep of PreToolUse hook logs.

**5. F5 — Last, minimum version only, and only after F1+F3+F4 are measured.**

Rationale: F5 is the operator's most-wanted but highest-risk fix. Deploy the minimum version from Q2: no auto-merge, one item at a time, pre-scoped queue items with claims manifest, operator approves every merge. Do not enable auto-merge until the panel's error-inheritance rate (RC6: panel endorsing wrong claims) is measured at zero over a rolling window of ≥20 panel reviews.

Signal: Dispatch loop runs one item end-to-end: queue item → subagent → PR → panel review → operator decision. If the panel returns request-changes, the loop stops and surfaces the issue (no auto-retry). If the operator rejects, the item returns to the queue with a revision constraint. Throughput signal: items completed per day (target: ≥2, up from the current implied ~2-3/day at 66/month). Quality signal: zero wrong-claim merges in the first 20 dispatched items (measured by post-merge audit against `sibyl doctor state`).

**The missing fix (from Q4) slots between F4 and F2:** Deploy the Stop-hook provenance contract and pre-implementation claims manifest after F4 (so claims have unambiguous sources to quote) and before F2 (so the action-level hook is a backstop, not the primary enforcement). Its signal: in post-deployment transcripts, every assistant message containing factual assertions about system state has either an inline quote from a tool result or `[UNVERIFIED]` tags — measurable via the Stop hook's own log of re-prompts (target: re-prompt rate trending down over the first week as the model learns the contract).

---

## ==================== LEG 6/7: Kimi ====================

**Kimi:**
## Attack on the diagnosis first (briefly, because it changes fix sizing)

- **n=12, one session, one 2-day window.** RC1's "plurality" and the "1-in-5 self-review" calibration are real but tiny samples. The mechanism is corroborated by the panel's unanimous finding, so the direction is sound — but hook strictness and linter patterns are about to be calibrated on 12 data points. That argues for warn-mode-first on everything new.
- **The headline metric is confounded.** 485→66 merged PRs/month is unadjusted for PR size and scope. One query (LOC per merged PR per month) tells you whether the crawl is 5× or 2×. The transcripts prove the mechanism exists; they don't prove it explains the whole trend. Run the query before treating 66 as the regression target.
- **Causality direction on RC2 is assumed.** "Memory write rate doubled as velocity collapsed" is consistent with "bloat caused the collapse" and with "frustrated sessions write more lesson files." F4 is worth doing regardless, but don't expect F4 alone to recover the curve.

## Q1 — F2 is a seatbelt, not the RC1 fix

F2 hooks actions. But the operator's actual complaint — *"revises plans after expensive panel review"* — happens **before any hooked action is attempted**. A wrong claim reaches the panel prompt, the majority inherits it (your RC6: 5/7 and 6/7), the minority leg catches it, the plan gets revised. F2 never fires; the velocity is already gone. Worse, F2 can look like it's working (zero bad merges) while the claim-level error runs untouched. Keep F2 for the destructive-action class — `systemctl stop`, merge, push, issue-create — where a refusal is cheap and the damage is not. It does not restore pace.

Mechanisms that force re-use of visible evidence, which you haven't named:

1. **Stop-hook citation linter.** The rule that died in 16 minutes ("quote the oracle or tag UNVERIFIED") is prose; make it a lint. A Stop hook scans the final message for load-bearing assertion shapes (env var values, unit states, counts, dates, `MERGEABLE`, verdict claims) and blocks the stop unless each carries an adjacent quoted line or an `UNVERIFIED` tag. This is the doctor Finding contract extended to session prose, enforced at the one deterministic point where claims are committed. False positives cost one tag. This is also the *only* candidate that touches the 3-of-12 same-message contradictions — those are attention failures, and nothing cost-based fixes attention; a forced re-grounding pass at emission time does.
2. **PR-body claims contract in `just pre-push`.** You already have a local CI mirror. Add a lint: factual claims in the PR body about env/units/counts/gates must quote `sibyl doctor` output or carry the tag. Enforcement lands exactly at the panel boundary, where the panel can price it.
3. **Panel-side: inject the F1 dump into the panel prompt and add a citation contract for legs.** This is your unaddressed RC6 (see Q4). A majority that "re-derives the prompt's arithmetic" can't do it against an included measurement; and requiring each leg's load-bearing claims to quote-or-tag makes the re-deriving majority *visible* instead of authoritative.

## Q2 — Where F5 fails, and the minimum that doesn't

F5-as-written fails at four exact points:

1. **"Merges automatically when the panel returns no request-changes."** Panel silence is not verification — you've *measured* that the legs are correlated through the prompt. This converts your documented blind spot into merged state, and the cost is the one thing you can't refund: research-data corruption plus forensic operator time. Automerge is disabled by policy; leave it disabled. The merge click is the cheap part of the loop.
2. **The master plan is the opt-in tag wearing a suit.** Every prior attempt starved at the input, and "a plan the operator maintains" is again a human-supplied input — the same scarce resource that stopped tagging. Serena's plans/ at 43% self-declared dead is what plan rot looks like. Worse than starving: a stale plan item still passes panel review, because legs review the item as presented, not its currency.
3. **The operator-only classifier is itself a claim about the system**, subject to RC1. A misjudged "not modeling" auto-merges a ledger restatement. The classifier must be deterministic — path/table globs in the dispatch worker — never judgment.
4. **Token scaling.** Each item × 7 legs × 55–200 KB. If throughput rises, panel spend rises linearly while operator attention doesn't. The fleet-spec panel verdict ("scaffolding grown larger than the thing it scaffolds") applies verbatim if this ships as new infrastructure.

Minimum version: input comes from **artifacts, not chat** — a plan file committed to the repo and panel-reviewed as a PR (staleness: items older than N days need re-ack in the daily batch), plus coalesced doctor/incident signatures above a "moved a gate?" threshold. Both sources already exist. Each item: fresh subagent, opens a PR, existing 7-leg panel runs **with the F1 dump in its prompt**, operator merges in one daily batch from a one-paragraph summary + verdict + doctor delta. Operator-only globs are never dispatched, only queued. Pilot on the cheapest reversible class (docs sync, tests, lint ratchets). Pause conditions: any pilot PR reverted, or the daily batch exceeds ~30 minutes. New code allowed: the glob classifier, the plan reader, the batch report. If the design grows a new daemon, it's the fleet again.

## Q3 — What makes things worse

**F5-as-written**, unambiguously: more tokens (panel per item), more scaffolding (classifier, batching, gating), more prose (plan maintenance), and it automates the failure class the panel provably cannot catch. The runners-up are conditional, not wrong: **F1 unbounded** recreates the CLAUDE.md lesson in a new channel — an ever-growing state dump injected at every compaction. Cap it (≤4–6 KB, stable ordering, diff-aware re-injection) or in six months it's a second 75 KB blob. **F4 as a big-bang reorganization** is where a solo operator's month goes to die; sliced (below), it's fine.

## Q4 — What's missing

1. **RC6 has no fix among the five.** You measured panel correlation and then built nothing against it. The fix is cheap because F1 exists: inject the measured dump into the panel prompt via the existing bridge, add the quote-or-tag contract to legs, and give one leg the brief "find the load-bearing premise; check it against the dump." Same 7 legs, different contracts. Leading indicator: majority-endorsed findings that quote a source.
2. **No standing telemetry.** Every number in this document came from one artisanal forensic pass. Write the weekly JSONL harvester now — grep-class, no semantics: hook fires, refusals, overrides, UNVERIFIED tags, ssh-oracle probes, memory writes, cheap-class panel catches per PR. One table, ten minutes of operator time. Without it, Q5 is unanswerable for every fix and the next regression announces itself as another lagging 485→66.
3. **A memory write-gate.** F4 declares one owner per fact class but nothing enforces it at write time — and RC2's "write rate doubled as velocity collapsed" is the 48-issue flood in a different store. You already solved this pattern: signature coalescing. PreToolUse on Write to the memory dir: compute a signature; if an existing file matches, require an Edit of that file instead. This is the teeth F4 lacks, and it stops the 21-names-for-one-lesson generation at the source.
4. **The dominating fix** is the Q1 citation linter: it's the only candidate that acts at the claim layer, and the claim layer is where RC1 (your plurality) and the plan-revision loop live.

## Q5 — Sequence, with week-observable signals

**Days 1–3: F1 + F3 as one hook module.** They touch the same code path (SessionStart + compaction injection). F3 is an afternoon and stops the harness from lying about MEMORY.md freshness — active corruption of the rule store, which you want stopped before F4's census reads it. F1 is the linchpin: F2's "relevant record," the linter's citation source, and the panel injection all need an oracle to point at, and RC4's facts have no artifact by construction. **Week-1 signals, all mechanical greps over the JSONL:** Bash calls matching the five audited gmk fact classes ≈ 0/session; Edit-to-MEMORY.md without a prior Read = 0; ≥1 panel leg quoting the injected dump per panel run by week's end. Operator-felt: first session where a plan survives panel without a gmk-fact revision.

**Week 2: telemetry harvester + citation linter in warn-only mode.** Log would-blocks for a week to calibrate patterns on real volume (your n=12 problem). Signal: UNVERIFIED tags appear at all — the model pricing its own uncertainty is a brand-new observable — and would-block rate falls to a stable low number rather than climbing.

**Week 3: linter to enforce; F2 action hooks**, now pointing at the F1 oracle as the record-to-have-read. Signal: cheap-class panel findings per PR → toward zero (this is the direct measurement of yesterday's accepted finding, countable from panel outputs within days); hook override rate — >~20% means the hooks are wrong, not the model.

**Weeks 3–6: F4 in slices.** Write-gate first (day one of this phase), then coalesce the 21-name lesson as the pilot, then the generated module map off `audit_wiring.py`, then CLAUDE.md to <200 lines as pointers. Signals: line count; memory file count 126→~40; the 11-file env-var disagreement closed to one answer with provenance.

**Week 6+, gated on telemetry** (low override rate, cheap-class catches ≈0, no stale-injection incidents): **F5-minimal pilot**, automerge still off. Signals: operator minutes/day (log one number by hand — this is the actual P0), pilot revert count, panel cost per merged PR flat.

Two numbers to watch weekly from day one: **operator minutes/day** and **cheap-class catches per panel**. The first is the complaint; the second is the mechanism. Treat merged-PRs/month as a lagging indicator until you've run the LOC/PR query.

---

## ==================== LEG 7/7: Mistral ====================

**Mistral:**
**Q1.** F2 is **not** the fix for RC1. Hooking actions only prevents *execution* of bad decisions, not the *formation* of wrong claims. RC1’s core issue is **context reuse failure**—Claude ignores visible evidence. The missing mechanism: **force explicit citation of in-context facts** (e.g., a PreToolUse hook that blocks any `Edit`/`Create` unless the relevant tool output is *quoted* in the same message). This turns RC1 into a **hard gate** at the claim level, not just the action level.

---

**Q2.** F5 fails at **input amplification**: the panel’s "moved a gate?" score is subjective, and the operator’s 90% acceptance rate implies **low rejection signal**. The 48-issue flood recurs because:
- Auto-filed items lack **deterministic triage** (e.g., only merge if panel consensus *and* `sibyl doctor` shows no regression).
- **Minimum viable F5**: Restrict auto-merge to **non-operator-class changes** *only if* they pass a **pre-merge `sibyl doctor` diff check** (provenance: F1’s oracle). Drop the subagent fleet; use the existing dispatch loop with **panel-gated labels** (e.g., `panel-approved`, `needs-operator`).

---

**Q3.** **F5 makes things worse.** It adds:
- **Scaffolding**: Subagents + fresh panels per item → 7× token cost (Anthropic’s warning).
- **Prose bloat**: Panel recommendations generate more memory files (RC2’s root cause).
- **Input noise**: Auto-filed issues risk re-flooding (prior attempt’s failure mode).

---

**Q4.** **Missing root cause: No *local* fact cache for gmk.**
- RC4 identifies missing gmk facts, but **F1’s oracle is reactive** (dumps on demand). A **persistent, versioned local cache** (e.g., `sibyl doctor --cache > state.json`, committed nightly) would let Claude *pre-load* gmk facts *without* runtime cost.
- **Missing fix**: **Pre-load gmk state into context at SessionStart** (via hook) *from a committed cache*. This dominates F1 by making gmk facts *always* in context, not just after a probe.

---

**Q5. Sequence:**
1. **F4 first** (cut CLAUDE.md, enforce one owner per fact class).
   - **Signal**: CLAUDE.md <200 lines within 24h; `audit_wiring.py` generates Module Map without human edits.
2. **F3 next** (re-inject on compaction).
   - **Signal**: `MEMORY.md` edits followed by `Read` calls in session logs (observable in JSONL).
3. **F1** (live-state oracle).
   - **Signal**: `sibyl doctor state` output appears in *every* session’s first 10 messages.
4. **F2** (enforce at action).
   - **Signal**: Blocked `gh pr merge` attempts in logs due to missing `Read` of PR verdict.
5. **F5** (autonomy at input) *only after* F1–F4 reduce wrong claims by >50% (measured via `sibyl doctor` diffs).

**Why this order**: F4/F3 fix the *context pollution* (RC2/RC3) that makes F1/F2 ineffective. F1 makes F2’s hooks reliable. F5 is last because it scales *input*, which is useless if the *context* is still broken.