# Proposal — bootstrapping Sibyl out of dev hell

**For:** the operator. **Read time:** ten minutes. **Status:** panel-reviewed diagnosis,
proposal folded with the panel's reversals. Nothing here is implemented.

Every number is measured or cited. The measurements: five-lens research
(`panel_raw_*` and `research_*` under `.claude/handoff/2026-09-09/`), a transcript forensic
over twelve wrong claims (`transcript_forensics_12_claims.md`), and a 7/7 panel attack on
the diagnosis and five candidate fixes (`panel_raw_process_diagnosis.md`).

---

## What is actually wrong

Not what either of us thought.

**It is not that Claude re-learns the architecture.** The repo's class catalog resolves
209 of 218 citations. The equities numbers agree in every store. Stale docs did not produce
the wrong claims.

**It is that Claude re-derives from a cheaper proxy while the answer is on screen.** Of
twelve wrong claims in one two-day session, **eight had the correcting fact already in the
context window** — three in the same tool result or sentence as the wrong claim, one refuted
seven seconds later by a call already in flight. The model reached for a call graph, a
filename, a PR body, a `MERGEABLE` token, a four-month-old comment, or a panel majority
instead of the tool output it had just read.

**And the only thing that stops that is prose, which does not fire.** Zero of twelve had
the relevant lesson in loaded memory. 126 lesson files exist; the same lesson appears under
21 names; nine carry "this is the 2nd/3rd time" markers; the write rate doubled in the month
velocity collapsed. The one rule that would have caught four of twelve at zero cost was
written mid-session and evicted by compaction sixteen minutes later. After that eviction,
every edit to the memory file returned *"file state is current in your context"* — the
harness said the rules were loaded while they were not.

**Three of twelve were genuinely not loaded**, and all three are facts whose ground truth
lives only on gmk or on a calendar: an env file's contents, a live gate's floor, a
season-start date. No repo artifact carries them. The ten-layer `/sync` skill omits every
gmk-resident fact by construction.

**And the sources that do speak contradict each other.** Eleven files disagree on one env
var. Six answers exist for one registry count. Serena, declared canonical, carries none of
the five audited facts. `CLAUDE.md` is 332 lines and 75 KB against Anthropic's documented
200-line target; Anthropic's words: *"Bloated CLAUDE.md files cause Claude to ignore your
actual instructions."*

**The cost asymmetry is the whole story.** Every correction cost one tool call. Every catch
cost seven legs and 55–200 KB. And today, while diagnosing that, I ran five parallel agents
each dispatching seven-leg panels over 200 KB diffs until the session limit killed two of
them. That is not an aside. It is the pattern, performed live.

---

## What the panel reversed in my first proposal

I proposed five fixes. Seven legs attacked them. Five things changed.

| I proposed | the panel said | who |
|---|---|---|
| hook the *actions* (merge, push, systemctl) | does not touch the plurality error; fires **after** the panel bill is paid; a forced Read becomes "tool-call theater" | 7/7 |
| autonomy fed by the master plan, panel-gated, auto-merge on silence | 0/7 for it as written; "converts the panel's false-negative rate into an unreviewed-merge rate"; the 90% acceptance is on operator-chosen work and does not transfer | 7/7 |
| inject a full live-state dump at session start | "another 75 KB CLAUDE.md" and a new cheaper proxy; cap it at 4–8 KB, scope it, stamp it | 6/7 |
| re-inject memory on compaction as a rule | the harness lie is a **tool bug**; fix it with a hook that issues the Read, not a paragraph asking for one | Grok, GLM |
| one owner per fact class | right but incomplete; must separate intended / observed / historical / derived state, or the generated map becomes source number twelve | OpenAI |

And four things the five fixes missed entirely:

- **The panel's correlation has no fix.** RC6 is measured — five of seven legs confirmed a
  wrong prior, six of seven endorsed a wrong reading — and nothing in F1–F5 addresses it.
  (Kimi, DeepSeek, Grok)
- **The revision loop is a cold start.** When the panel catches an error, the fix session
  starts fresh, and the panel's feedback enters as prose, which RC2 proves does not fire.
  That is the direct mechanism of "multiple session→panel→revision cycles per PR." (GLM)
- **No standing telemetry.** Every number in this document came from one artisanal forensic
  pass. Without a weekly harvester, no fix's effect is observable. (Kimi)
- **Nothing gates memory writes.** 126 files, 21 names for one lesson. The pattern is the
  48-issue flood in a different store, and it was solved there with signature coalescing.
  (Kimi, Grok)

---

## The plan, in the order the panel sequenced it

Four of seven put F4 first. Every leg put F5 last or never. The one-week signal for each
step is something you can grep, not a feeling.

### Step 1 — Cut the always-loaded context in half. (F4, sliced, not big-bang)

- `CLAUDE.md` to under 200 lines. Facts become pointers. The Module Map moves out.
- The Module Map becomes a **generated** artifact, extending `scripts/audit_wiring.py`
  (which already exists, already ratchets, and whose own docstring warns against the exact
  method that produced wrong claim #1). `just pre-push` fails when it is stale.
- Fact ownership follows OpenAI's four classes: **intended** (config, source control),
  **observed** (a timestamped `sibyl doctor` result), **historical** (immutable log),
  **derived** (generated, stamped with generator version and source digests). A generated
  artifact is a view, never a new authority.
- Serena `plans/` (43% self-declared dead, 508 KB) is deleted or demoted. Duplicate fact
  stores are not opened at session start.
- **Memory write-gate**: a PreToolUse hook on writes to the memory directory computes a
  signature; if a file with that signature exists, require an Edit of it instead. The 21
  names collapse to one line in the cut `CLAUDE.md`. No new feedback files whose class
  already exists.

*One-week signal:* `wc -l CLAUDE.md < 200`; SessionStart bytes down by half in the hook log;
the generated map exists and `just pre-push` fails on drift; memory file count trending
toward ~40.

### Step 2 — Fix the harness lie and give gmk facts a home, as one small hook. (F3 + scoped F1)

- A SessionStart hook matching the **compaction** event that re-Reads `MEMORY.md` and the
  day's handoff record. Not a rule. A hook. It also strips or overrides the false "file
  state is current" message after a compaction.
- `sibyl doctor state` — one command, **scoped to the audited fact classes only**: every
  `SIBYL_*` flag with the file that set it (values redacted, presence and source only);
  each unit's scope / enabled / active / last-fire; production model per domain and
  `dl_expert` count; per-domain ledger row / settled / unsettled with oldest-unsettled.
  Output capped at roughly 4–8 KB, stable ordering, stamped with observation time and a
  content hash so staleness is visible. Injected once at session start and once on
  compaction; **pulled** on demand otherwise.
- The same dump goes into the **panel prompt** via the existing bridge, with a per-leg
  contract: quote a `measured` line or tag the claim. That is the only cheap fix RC6 has.

*One-week signal:* post-compaction transcript contains a known `MEMORY.md` line; zero
"file state is current" responses after a memory Edit; Bash calls hunting the five gmk
fact classes ≈ 0 per session; at least one panel leg quoting the dump per round.

### Step 3 — Enforce at the claim, before the panel. (the fix the panel gave me)

This replaces F2. Seven legs converged on it from different angles.

- **A citation linter on the Stop hook**, warn-only for a week: scan the last assistant
  message for assertions matching a vocabulary (`SIBYL_*`, unit names, `merged`, `count`,
  `enabled`, `scope`, `settled`, `min_n`, …); each must carry an inline quote from a prior
  tool result or an explicit `[UNVERIFIED]` tag; otherwise re-prompt once. False positives
  cost a tag, not a block. This is the only candidate that touches the same-message
  contradictions, because it forces re-grounding at emission time.
- **A claims manifest before code.** Before an implementation, a list of every factual
  assertion it depends on, each with a source or `[UNVERIFIED]`. The panel reviews the
  manifest first. Revision touches a line of the manifest, not a re-implementation.
- **Panel feedback becomes a machine-readable constraint**, not prose:
  `{claim, correct_value, source, rule}` injected by SessionStart into the revision session.
  This is the fix for the cold-start revision loop.
- **Hook the panel dispatch, not the merge.** Refuse to spend seven legs on a PR body whose
  consequential claims are neither quoted nor tagged. That is F2 moved to the cost center.

*One-week signal:* `[UNVERIFIED]` tags appear at all (the model pricing its own uncertainty
is a new observable); cheap-class panel findings per PR trending toward zero; panel rounds
per merged PR drop; hook override rate under ~20%, or the hooks are wrong.

### Step 4 — Action hooks, narrowly. (F2, corrected)

Only after step 3 fires. PreToolUse on `gh pr merge` (all seven legs on the exact head SHA
or refuse), `gh issue create` (signature search ran and returned empty), `systemctl
stop/disable` (unit identity and live state quoted). Predicates, not "did you Read a file."
Blocked actions report the failed predicate.

### Step 5 — Telemetry, from day one, running alongside everything above.

A weekly JSONL harvester, grep-class: hook fires, refusals, overrides, `[UNVERIFIED]` tags,
gmk-oracle probes, memory writes, cheap-class panel catches per PR, panel bytes per merged
PR, and **operator minutes per day**. One table. Without it, none of the signals above are
measurable and the next regression announces itself as another 485→66.

### Step 6 — Autonomy, minimal, gated on steps 1–5 having moved their numbers. (F5, cut down)

What survives the panel's attack:

- Input comes from **committed artifacts**, not chat: the master plan as a PR-reviewed file,
  items older than N days needing re-acknowledgement.
- **WIP = 1.** One item, one fresh subagent, one PR, one panel round with the oracle dump in
  the prompt. No descendants. No auto-filed work.
- **No auto-merge.** Automerge is disabled by policy; it stays disabled. You merge from a
  daily batch: one paragraph, the verdict, the doctor delta. The merge click is the cheap
  part of the loop; generating a correct PR is the expensive part.
- The operator-only classifier is **deterministic** — path and table globs in the dispatch
  worker — never judgment, because the classifier is itself a claim about the system.
- Pilot on the cheapest reversible class: docs sync, tests, lint ratchets. Pause if any
  pilot PR is reverted or the daily batch exceeds thirty minutes.
- If the design grows a new daemon, it is the fleet spec again, and the fleet spec was
  killed by its own panel as "scaffolding grown larger than the thing it scaffolds."

---

## On taking you out of the loop

The honest answer: the bottleneck was never the merge click. You accept ~90% of post-panel
recommendations on work *you* chose. That rate does not transfer to a mill. And the panel
you trust inherits my priors in both directions — it confirmed a wrong fee claim five legs
deep and endorsed a wrong "producer died" reading six legs deep, then raised a fail-open
alarm about a gate that was already fail-closed.

What *can* come out of your loop is the part that costs you the eight hours: re-explaining
context, adjudicating cheap-fact disputes, and reading panel rounds that exist because a
premise was wrong. Steps 1–3 remove those. Step 6 then hands you a daily batch of correct
PRs to click, which is a different job from the one you have now.

## On what I did today

I ran the review cadence this proposal argues against. Five agents in parallel, each a
seven-leg panel on a 200 KB diff, two of them killed at the session limit with work
uncommitted. The #2145 round-2 legs ran and persisted nothing. That spend produced real
findings — the Kimi re-run's kill-switch CRITICAL, the `SettlementBatch` pending state, the
copy-CLI risk pipeline that never existed — and it also produced the exact bill the
operator cannot afford. The proposal's first three steps would have made most of it
unnecessary: a claims manifest before the code, an evidence gate before the panel, and one
lane at a time.

## What I would do first tomorrow

Step 1's `CLAUDE.md` cut and the memory write-gate. One session, no panel, one PR. It is the
only step every leg agreed on, it removes context rather than adding it, and its signal is a
line count you can check yourself.
