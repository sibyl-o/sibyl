# Verdict Shepherd — the agent layer's first loop

**Date:** 2026-08-31
**Status:** DRAFT v2 — panel round F6 (7-leg spec review) adjudicated and applied.
F6's verdict: shape, authority model, sequencing and falsifier confirmed; four
localized Criticals fixed in this revision (§10). Awaiting operator review.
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
ranked seven candidate shapes; **7/7 ranked this one first**. Round **F6** reviewed
this spec (raw legs `fleet_panel_F6_specreview_raw.md`); provenance §10.

---

## 2. Evidence (measured, not argued)

- **The verdict→decision joint is the flywheel's broken link.** `rsi-canary` HALT:
  written Aug 20, read Aug 23 (3 days). `a6-collect` TERMINAL: written Aug 21, read
  Aug 23 (2 days). A7 `TERMINAL` (`terminal_non_powerable` finding): written ~Aug 26,
  read ~Aug 29 (3 days — AFTER the bootstrap shipped; the collector's page carried a
  headline, not a decision surface). Compute for each was hours. Read-latency
  exceeded compute by an order of magnitude, three times.
- **A digest does not fix this.** `incident_digest` (9am Slack) existed throughout;
  the operator has explicitly rejected another pull/brief surface. Both failures were
  PULL failures: an artifact requiring human eyes with no decision staged on it.
- **The collector substrate works** (verified live on gmk 2026-08-31):
  `sibyl-verdict-collect.timer` every 5 min, 81 verdicts recorded, actionable ones
  paged via `verdict_transport` → `send_telegram_text`, delivery-failure leaves the
  verdict `pending` (fail-open). The page is a headline; the decision work — read the
  artifact, re-derive the criterion, weigh amendments — still lands on the operator.
- **The campaign is parked on exactly that decision work.** A8 is VOID on
  identification (sharp bound **44.84x** over the bias budget — the corrected figure
  from `docs/preregistration/2026-08-30-a8-path-forward.md`; the 35.8x sometimes
  quoted is its retired predecessor — `B_WORLDS=None`, both signatures failed
  power). The next step is scientific — amend the composition criterion or change
  the instrument — and it has sat since 2026-08-26.
- **The bootstrap left three deterministic residues** (verified 2026-08-31):
  B-3 — PR #1948 still a draft, 9/9 checks green, untouched since 08-24 (the
  draft-rot class, again); B-4 — the coalescer set-key fork is diagnosed, unfixed,
  and the flood is live (6 open liveness/failed_units issues); B-6 — no CPU policy
  on any research unit (`Nice=`/`CPUWeight`/slice absent — including the shipped
  collector unit itself).

---

## 3. The Verdict Shepherd

### 3.1 Trigger, eligibility, and job state

A **timer-poll** (own unit, `sibyl-verdict-shepherd.{service,timer}`, 15-min
cadence, inside `sibyl-research.slice` per §4) over the collector's own store.
Deliberately NOT systemd unit state — that is the A7 null-test (§6, N1) — and
deliberately not a new scanner: the shepherd reads the same `VerdictStore` the
collector writes.

**Identity** is the shipped key, quoted verbatim from `verdict_scan.ack_key`:
`(run, attempt, kind, content_sha256)`. (Not `(run, attempt, artifact,
provenance_hash)` — two of those field names do not exist on `Verdict`.)

**Eligibility predicate** (stated once, in shipped vocabulary):

```
eligible = { v : v.actionable
               ∧ v.outcome ∈ ELIGIBLE_OUTCOMES          # closed, versioned list
               ∧ ack_key(v) ∉ adjudication-ledger identities
               ∧ ack_key(v) ∉ open shepherd-job identities }
ELIGIBLE_OUTCOMES v1 = {"TERMINAL", "HALT", "VOID"}      # real outcome values only;
                                                         # new classes require a spec bump
```

**`acks.log` MUST NOT gate eligibility.** `store.pending()` is the *collector's
delivery* predicate (unacked ∧ actionable) — A7's live state was acked-and-
unadjudicated, and a shepherd built on `pending()` would never have fired on it.
The shepherd never reads acks for eligibility and **never writes `verdicts.log` or
`acks.log`** (an agent-written ack would suppress the collector's own headline —
the fail-open layer §3.4 depends on).

**Job state** is a fourth append-only log in the store idiom:
**`shepherd_jobs.log`** — `(identity, campaign, pr_url, created_at, paged_at,
repaged_at, status)` — written immediately AFTER a successful `gh pr create`.
Crash between PR-create and job-append is recovered by a deterministic
branch/path existence check for the identity's adjudication file — never by
opening a second PR. Page counters increment **only on a confirmed Telegram
send**; the 24h re-page clock starts at the first confirmed page.
(Prior art composed, not reinvented: `kill_switch_investigator`'s
write-packet-then-invoke shape and its recency window; `VerdictCollector`'s
`try_lock`/`exclusive` for the single-runner claim.)

**Per-question coalescing:** while an adjudication PR for a `(campaign,
outcome-class)` is OPEN, a new eligible verdict of the same pair **updates that
PR** (a comment + memo refresh) — no new PR, no new page. One open decision
surface per open question; a chronic nightly HALT cannot mint a nightly page.

### 3.2 Context pack — deterministic, bare, auditable

Assembled by **Python, not agent search** — the assembler IS the allowlist. The
pack manifest names, per campaign, the explicit document set: the verdict row +
its full artifact JSON(s) + the governing pre-registration documents (for A8:
`2026-08-07-rsi-kernel-v1.1.md` + `2026-08-27-a8-regate-preregistration.md` +
`2026-08-30-a8-path-forward.md`) + all prior adjudication ledger rows for the
campaign + the relevant freeze/amendment records. Each source is logged with
path, sha256, and byte count; the pack carries a **byte budget** (default 256 KB)
and refuses over it rather than truncating silently.

**Runtime — the F6 Critical fixed here:** the runner invokes
**`sibyl.claude_cli.ClaudeCLIClient(bare=True, cwd=<fresh empty tmpdir>)`** —
NOT `claude_print_invoker.call_llm`, which inherits the full environment and
project settings and cannot accept isolation flags (as first specified, it would
have launched a full agentic session in the repo cwd: the A1-12 class delivered
by the sentence written to prevent it). Bare mode's flag set (`--tools ""`,
`--setting-sources ""`, `--strict-mcp-config`, empty MCP config, auto-memory
disabled — the #1914 lesson set) plus a fresh empty cwd, a pinned timeout of
600 s (the `claude_cli` default of 120 s has a recorded history of ceiling
deaths), and a `num_turns == 1` assertion. **§6 asserts the argv+env at launch**,
not only the pack content.

The **marker tripwire** stays as belt: a post-assembly grep of the pack for an
enumerated, repo-checked list of trading-context markers (schema names, exchange
module names), dry-run against the A7/A8 packs to burn in false positives. The
A1-12 contamination class (an agent loading the trading system's context into a
market-blind campaign) is a protocol violation, not a style problem.

**Model attribution:** the PR records which model drafted the memo. For the two
pilot memos (§5) the Ollama fallback is disabled — hard-fail rather than silently
switch the drafting model.

### 3.3 The artifact: an adjudication PR, redline-quoted

The agent drafts one **draft PR** touching `docs/adjudications/<campaign>/
<verdict-id>.md` **and nothing else**:

1. **The fired criterion, restated from the prereg** — quoted, with the measured
   value beside the registered bar (A8: 44.84x vs the bias budget; `B_WORLDS=None`).
2. **Failure analysis as math, not prose** — what the numbers exclude, what they
   leave open.
3. **2–4 options, each as a QUOTED diff block inside the memo** (never a committed
   patch to the prereg — the protocol's §9 makes amendments forward-only,
   *appended* as new sections after filing, never in-place edits; a committed
   redline would violate that even when the operator merges) **plus a consequence
   table**: power impact, bias-budget impact, precedent (A6/A7 history), cost.
   **Each option states its §9 forward-only status explicitly** — an option that
   changes a criterion after its data has been seen is disclosed as such, never
   offered silently.
4. **A non-binding recommendation.**
5. **Prohibitions, mechanically linted before `gh pr create`:** "restart
   unchanged" may never be an option; the memo must preserve the verdict's own
   terms (a VOID stays VOID; no invented passes). Lint failure → one retry →
   ERROR (same class as the pack tripwire).
6. **A fenced operator decision block, shipped EMPTY** (schema in §3.5), filled by
   the operator before merging.

The PR is the decision surface; review-a-diff is the operator's strongest habit.
**Automerge fencing is a cited mechanism, not an assertion:** Phase 0 adds
`"docs/adjudications/"` to `automerge._MACHINE_READ_PREFIXES` (today the path
would classify SAFE — latent behind `AUTOMERGE_SUSPENDED`, but the one real
authority leak F6 found; the prefix matches that tuple's own rationale, since the
memo IS machine-parsed by §3.5's writer).

### 3.4 Delivery — push, bounded, layered

On PR creation: **one Telegram page** via `verdict_transport`'s
`send_telegram_text` path — **informational only** (PR link + option labels as
text), never `send_telegram_with_inline_kb`: an approve button would put a
decision affordance on an action §3.6 reserves to the PR merge. If unadjudicated
at 24h: **exactly one re-page**, coalesced on the verdict identity. Never a
third. No new surface, no digest, no dashboard.

**Fail-open, layered — and fenced:** the collector's own headline page is
untouched and fires regardless of the shepherd (invariant test: mask the
shepherd unit; the collector still pages). A shepherd/GitHub/claude failure
leaves the verdict eligible and logs at ERROR; the shepherd unit carries
`OnFailure=sibyl-alert@%N.service` (the collector unit gains the same — it ships
today without one). Enrichment failure can delay the memo, never suppress the
alarm.

### 3.5 The adjudication ledger and its writer

A fifth append-only log in the collector's store idiom: **`adjudications.log`**
— one row per operator decision: `(identity, campaign, decided_at, decision,
chosen_option, pr_url, merge_commit_sha, operator_note)`.

**The writer is named:** on the shepherd's own tick, a merged-PR poll
(`gh pr list --state merged` scoped to `docs/adjudications/`) parses the fenced
decision block of newly merged adjudication PRs. Schema (fenced, machine-read):
`decision` ∈ {adopt, reject, park} · `chosen_option` ∈ the memo's option ids ·
`operator_note` free text · `decided_at`. Append key =
`(identity, merge_commit_sha)`; a duplicate poll is a no-op; a **malformed block
appends a parse-error row and pages** — never a silent skip. A PR **closed
without merging appends a `withdrawn` row** (same key shape) and ends the loop
for that identity — and since "restart unchanged" is never an option, a
withdrawn verdict cannot silently return as a fresh unchanged run. No webhook,
no GitHub Action, no new ingress: gmk polls out, as everything else on the box
does.

**Ordering gate (F6):** the ledger writer is deployed and fixture-tested
**before the first adjudication PR may be merged** — otherwise Milestone 1's
"zero ledger rows" passes with the writer never once exercised and its first
live use is the A8 merge itself.

(NOT `research_verdicts`: that table's identity is a tournament hypothesis
fingerprint and its containment posture — decision-support only, DB-role-fenced —
must not acquire an operator-decision write path. Two stores, one discipline.)

The ledger is what makes the campaign's "why we amended" reconstructible, and
what future shepherd runs read as precedent (§3.2).

### 3.6 Authority — unchanged, testable

| Action | Who |
|---|---|
| Draft memo, open draft PR, page, refresh an open PR | agent |
| Mark PR ready, fill the decision block, merge | **operator** |
| Amend the pre-registration | **operator** (append-only per protocol §9, after the merge records the decision) |
| Launch any experiment | **operator** (existing checkpoint, untouched) |
| Create research tickets | **nobody in this phase** (§8, gated A→B) |
| Merge routes / capital | untouched; the 4 ambient-`gh` route hazard remains OPEN and documented |

---

## 4. Phase 0 — the deterministic residue ships first

Pre-adjudicated by the sealed bootstrap spec (+two F6 additions); ~1-2 days:

- **B-3:** land #1948 (operator marks ready; `just safe-merge 1948`).
- **B-4:** fix the coalescer set-key fork so the live 6-issue flood coalesces;
  null-test = replay the a6-collect flood signatures and assert ONE canonical
  key; **close the six open issues as part of the fix** (retro-coalescence is
  explicit, not implied). **Why B-4 gates the shepherd** (F6, refuting "not on
  this loop's path"): the shepherd's `OnFailure` page rides
  `unit_failure_alert → incident_ingress → the GitHub projection` — straight
  through the broken coalescer; its own failure alarms must not flood.
- **B-6:** `sibyl-research.slice` with `CPUWeight` above CI's; the collector AND
  the new shepherd unit join it (with their own `MemoryMax`/timeout); the A7
  `nice 15` inversion never recurs.
- **B-8 (new, one line):** `"docs/adjudications/"` →
  `automerge._MACHINE_READ_PREFIXES` (§3.3's fencing citation).
- **B-9 (new, one line):** `OnFailure=sibyl-alert@%N.service` on
  `sibyl-verdict-collect.service` (asserted by §3.4, absent today).

## 5. Milestone 1 — replay-first pilot (the F fold-in)

Build the harness, then **backfill A7 and A8 through the live-shaped path before
any future verdict needs it** (5/7 F5 legs independently). **M1 runs against an
explicit identity allowlist `{A7, A8}`** — general eligibility over the 81-row
backlog is a separate, later flag flip gated on the fidelity bar (§6); the first
enable must not sweep history.

- **A7 replay = the null-test** (§6 N1): must fire from the collector row alone
  — **seeded in its true live state: already acked** — and the memo must restate
  `TERMINAL` / the composition split-half criterion correctly.
- **A8 live run = the campaign unblock**: the identification memo (44.84x,
  `B_WORLDS=None`, both signatures underpowered) with
  amendment-vs-instrument-change options. This PR is not a demo — it is the
  decision surface for the parked campaign.
- **Ledger-writer fixture test precedes any merge** (§3.5 ordering gate).

Deliverable: two draft PRs + two pages + zero ledger rows (they await the
operator). Clone `kill_switch_investigator`'s shape (context-pack → LLM → draft
PR → dedup window); replace its NOTIFY trigger with the store poll and its 24h
artifact window with `shepherd_jobs.log` — one job-manager idiom, not two.

## 6. Pre-registered acceptance — system bars, observed outcomes, falsifier

**System bars (the build passes/fails on these):**
- **N1 null-test:** the A7 replay fires from the verdict row despite clean unit
  state AND despite being acked; a static assertion shows the shepherd module
  makes **no systemd call**; negative controls — an ineligible-outcome row and an
  already-adjudicated row produce **no** PR.
- **Coverage/dedup:** both allowlisted identities produce exactly one PR and ≤2
  pages each, under a restart drill (kill the unit mid-tick, re-run, re-scan).
- **Latency (system):** PR staged < 4h from eligibility (reported as **max**, not
  p95 — n≈2).
- **Isolation:** launch argv+env assert bare-mode (`--tools ""`, empty
  setting-sources, strict MCP, fresh tmpdir cwd); pack tripwire zero hits; model
  attribution present; no Ollama fallback fired.
- **Authority:** zero autonomous ready/merge/launch/ticket actions;
  `docs/adjudications/` in `_MACHINE_READ_PREFIXES`; ledger writer
  fixture-tested before first merge.
- **Fidelity lint:** memo conclusions match the sealed verdicts (A7 TERMINAL
  preserved, A8 VOID preserved); zero invented passes; zero "restart unchanged"
  options.

**Observed outcomes (measured, not pass/fail — the operator is the judge, recorded
in the decision block):**
- Verdict→operator-decision latency vs the 72h baseline; target < 24h.
- Operator adjudicates from the PR alone (no SSH, no raw-JSON read), ≤ ~15 min;
  ≤1 material factual correction per memo (operator-recorded).

**Falsifier (Kimi, F5):** the 24-48h band is *inconclusive*; **if both pilot PRs
are staged and paged and adjudication still takes > 48h (working days, ET), pull-
friction was not the binding constraint — decision-friction is** — and the next
iteration narrows option sets and pre-commits decision schedules instead of
staging harder. The two weeks decide which failure mode is real.

## 7. Cheap adjacencies shipped with Milestone 1

- **Touchpoint annotation** (Kimi): the launch tooling prints pending
  unadjudicated verdicts inline before launching anything — **read-only,
  non-blocking, fail-open: on any error it prints "verdict annotation
  unavailable" and the launch proceeds** (it must never add a failure mode to the
  launch path, and the ledger it reads may be young).
- **TODOS entry** for the weekly pull-failure audit agent (grep for verdict-like
  artifacts with no push subscriber; file fix-PRs) — deferred, recorded.

## 8. Deferred, with entry conditions

- **Gated A→B bridge** (approved adjudication → staged `research_queue` tickets):
  only after **≥1 human adjudication row exists AND Milestone 1's system bars are
  met**. Raw-verdict→ticket is prohibited — five F5 legs independently called it
  laundering a VOID into a legitimate-looking next experiment.
- **C — health detections as fix-PRs** (the investigator generalized): same
  harness, new trigger config; entry conditions = B-4 fixed AND Milestone 1's
  fidelity bar met; expands one coalesced incident family at a time (never "all
  events" — a flood of PRs is still a flood).
- **E — ingest-health diagnosis depth**: additional trigger sources on C's harness.
- **G (unattended dev teams) and D (auto-merge): stay cut.** Same evidence as
  F1b; dev capacity upstream of a non-bottleneck is inventory, not throughput.

## 9. Non-goals

- No new pull surfaces (no digest, no dashboard, no queue-to-check) and no new
  network ingress (the ledger writer POLLS GitHub; nothing calls into gmk).
- The RSI pre-registration and its §9 forward-only amendment procedure are
  untouched; **launch remains an operator checkpoint**; nothing here may launch,
  amend, or adopt.
- The ADR-005 capital gate is untouched.
- Not a rewrite of the incident pipeline, the collector, or chat_ops — the
  shepherd composes them.
- The 4 ambient-`gh` merge routes are out of scope here (the shepherd only
  creates draft PRs) but remain an open hazard on the fleet roadmap; credential
  separation is a precondition for any future merge-capable agent, per Appendix A.

## 10. Panel provenance and adjudication

**F5** (7-leg `panel_consult`, high effort, 2026-08-31; raw legs persisted before
adjudication): unanimous — shape A first; G and D stay cut; B gated behind human
adjudication; F folds in as A's pilot. Adopted: redline-quoted artifact +
adjudication ledger + timer-poll dedup (Kimi) · backfill-first + trigger-on-row
null-test + no-agent-atop-unfixed-coalescer (Grok) · fail-open enrichment + dedup
keys + gated A→B + "restart unchanged" prohibition (OpenAI) · A8-as-first-payload
(DeepSeek/GLM/Gemini) · 24h single re-page (GLM) · touchpoint annotation +
pull-failure audit + the >48h falsifier (Kimi). Rejected: Gemini's 48-hour
full-pipeline milestone; Mistral's extra auto-page.

**F6** (7-leg `panel_review` of this spec, high effort; adjudicated against spec
text + repo source both directions): **confirms the spec — edits, not redesign.**
Four Criticals fixed in v2: the §3.2 invoker (named runner could not compose the
isolation flags — found stronger by the adjudicator than by any leg), durable job
state (`shepherd_jobs.log`, 7/7), the ledger writer named as a merged-PR poll
with schema + ordering gate (7/7), acks-never-gate-eligibility (the A7 live
state). Importants fixed: shipped identity key quoted; M1 allowlist vs the 81-row
backlog; `docs/adjudications/` SAFE-classification closed (B-8); redlines as
quoted blocks per prereg §9; §6 split into system bars vs observed outcomes;
per-question coalescing; withdrawn state; transport pinned to text-only; slice
membership for the new unit (B-6) + collector OnFailure (B-9); pack manifest with
sha256/byte budget/600s timeout; model attribution + no-fallback pilots; memo
lint; investigator-reuse line; annotation fail-open; B entry condition
strengthened. Rejected (with reasons recorded in the F6 adjudication): webhook or
GitHub-Action ledger writers (new ingress / cannot reach gmk's filesystem);
branch-protection ADJUDICATE roles (solo-operator scaffolding); runtime
`is_coalescer_fixed()` preflight (a human sequencing gate, not code); deleting
§7/§8; formal lease/state-machine beyond the one job log; allowlist-vs-denylist
as a redesign (the Python assembler IS the allowlist; the grep stays as belt).

Constraints carried forward verbatim from the bootstrap spec's Appendix A: merge
fails closed / alarms fail open · coalescing groups, never drops · gates
null-tested against their motivating incident · capability separation blocked on
closing the four merge routes · delete, don't retire in place.

## References

- `docs/superpowers/specs/2026-08-23-rsi-unblocking-bootstrap.md` — the bootstrap + Appendix A
- `src/sibyl/monitoring/verdict_collector.py` / `verdict_scan.py` (`ack_key`) / `verdict_ledger.py` / `verdict_transport.py` — the store, scanner, page (B-7)
- `src/sibyl/learning/kill_switch_investigator.py` — the job-manager shape to clone
- `src/sibyl/claude_cli.py` — `ClaudeCLIClient(bare=True)`: the ONLY sanctioned runtime (#1914 lesson); `claude_print_invoker` is explicitly NOT usable here
- `src/sibyl/dispatch/automerge.py` — `_MACHINE_READ_PREFIXES` (B-8)
- `src/sibyl/chat_ops/telegram_sender.py` — `send_telegram_text` (text-only path)
- `src/sibyl/monitoring/incident_signature.py` — B-4's set-key fork
- `docs/preregistration/2026-08-07-rsi-kernel-v1.1.md` §9 — forward-only amendments; launch checkpoint
- `docs/preregistration/2026-08-30-a8-path-forward.md` — the 44.84x corrected bound
- Anthropic: [multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system) · [when to use multi-agent systems](https://claude.com/blog/building-multi-agent-systems-when-and-how-to-use-them) — parallel attention ≠ authority; don't multi-agent what one agent + tools can do
