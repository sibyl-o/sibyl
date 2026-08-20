# Run-3 canary instrument amendment (filed 2026-08-20)

**Lane.** Operational amendment in the instrument-failure lane — the same
lane as run 1's absent-binary false HALT (#1895) and, in spirit, the 08-15
replay-for-persistence amendment. It repairs the *instrument* and its
observability. **No frozen criterion moves**: crit1/crit2/crit3 thresholds,
K=8, H=2, 20 slots/block, the ITT taxonomy, the gate, the geometry
(`rsi_geometry.npz`, sha `73e15603f4c3…`, re-verified at canary time — the
F12 drift refusal stays), and the pooled null artifacts (200 replicates,
11,513,899 per-event deltas — the same pool, no re-draw) are all unchanged
and are what the authorized re-run binds to.

**Post-observation disclosure, stated first because it is the deviation.**
The 08-15 precedent was filed *before* the affected data was read. This
amendment is filed **after** run 2's verdict was observed. That credibility
cost is accepted and disclosed rather than papered over. What authorizes the
re-run is not the verdict's direction but the independently auditable
starvation evidence in §2 — the *sufficiency argument*: given 639 of 640
slots contributing nothing, the verdict was determined by the instrument's
state regardless of any state of the experimental world. A starved PASS
would be voided by this same argument, identically. (For the same reason,
crit1's apparent PASS in run 2 is equally void — all three criteria values
are void together, not selectively.)

## 1. What happened, verbatim

Canary run 2 (2026-08-19 05:21:37 → 08-20 00:43:29 EDT, 19.4 h), launched
after run 1's absent-binary defect was fixed (`SIBYL_CLAUDE_CLI_BIN`):

```
crit1 max-passes 0 <= 3: True; crit2 not-extreme (attained-max=True, ties included): False;
crit3 per-event KS p=0.0000 > 0.01 (n_canary=101, n_null=11513899): False
PASSED: False  >>> HALT
```

Run 2's HALT-of-record is **preserved, not erased**: it stands permanently
in the record, administratively classified **non-adjudicative** (instrument-
starved). Its slots, deltas, and criteria values never enter any analysis,
combined test, power calculation, or "directionally suggestive" note. The
authorized replacement run receives a **new run index (run 3)**.

## 2. The audit that classifies it as instrument failure

- `crit3_events_per_slot = 100` (frozen subsample; the step arithmetic yields
  101 for some batch sizes). **n_canary = 101 is exactly ONE slot's
  contribution.** The null pooled ~90 deltas/slot with essentially all 640
  slots contributing per replicate; in run 2, **639 of 640 slots produced
  nothing**.
- Runtime arithmetic: 19.4 h / 640 slots = **109 s/slot mean** against the
  120 s CLI timeout — consistent with ~90% of calls dying at the ceiling.
  systemd accounting agrees: 2 h 23 m CPU over 19.4 h wall (the process was
  overwhelmingly *waiting*).
- A fresh single generator-shaped CLI call on the same host completes in
  **3.2 s**. The instrument is fast cold; it starved under sustained
  sequential load.
- **Proven: starvation. Hypothesis: throttling.** Subscription rate-limit
  throttling (the CLI blocking until its usage window resets — the failure
  class `dispatch/claude_resilient` exists for) is the *leading hypothesis*
  for the mechanism, not an established cause; the §4 pacing repair is
  justified either way. The launch-time single-call probe was structurally
  incapable of detecting this: it measured cold-start, not sustained
  throughput.
- The ERROR / ABSTAINED / INVALID_ARTIFACT composition of the 639 empty
  slots is **unrecoverable** — per-slot records lived only in process
  memory. The amendment does not guess at that composition retroactively;
  the observability gap is itself one of the defects §4 repairs.

## 3. Honesty constraints this amendment binds itself to

- **A fully-instrumented run could still legitimately HALT.** Nothing here
  presumes the LLM generator would pass crit2 or crit3. Instrument repair
  removes a confound; it does not predetermine the outcome. **Run 3 binds
  regardless of direction** — a refusal-clean HALT is a real HALT and
  forces the criteria lane, exactly as the frozen protocol says.
- **Finality (self-denying ordinance).** No future amendment may void a run
  whose instrument-refusal predicate passed. This clause exists precisely so
  the instrument-failure lane cannot become a redo loophole.
- **Honest low-n pre-commitment.** A run-3 that passes the refusal predicate
  is valid even if heavily ABSTAINED or INVALID_ARTIFACT — an abstaining or
  garbage-emitting model is an experimental observation, and crit3 at an
  honestly small n is a valid low-power test. Run 2 is voided for
  starvation; run 3 will not be voided for small-but-honest contribution.
- **REFUSE ≠ HALT ≠ PASS.** An instrument refusal (§4.2) claims only "the
  instrument could not measure" — never "the generator failed the
  criteria". For scheduling it is HALT-class (block 1 does not open). A
  refusal does **not** consume the run-3 authorization; **total execution
  attempts are capped at 3**, each refusal requiring a filed composition
  dump plus a repair note appended to this document's ledger. Persistent
  refusal past the cap escalates to a FULL protocol amendment (including a
  hard look at whether a subscription-CLI instrument can run this design at
  all) — never a quiet fourth attempt.
- **No outcome peeking.** Instrument composition (slot statuses, attempt
  metadata) may be monitored during run 3 only to evaluate the
  pre-registered refusal predicate; experimental outcomes (criteria values)
  are read only at the end, by the frozen code path.
- **Checkpoint/resume is the same execution.** A run 3 that sleeps through
  usage windows, checkpoints per slot, and resumes after a crash is ONE
  attempt under one run id — resumption is operational, not a new draw
  (§4.3 fixes the no-second-draw rule at the committed-record level).
- **Instrument smoke tests are non-experimental.** Pacing/classifier
  verification calls made outside the registered geometry (different
  prompts, no gate evaluation) are declared non-experimental instrument
  data and may be run freely before run 3.

## 4. Authorized instrument repairs (#1895, scope-extended), with the constants bound here

1. **Composition persistence.** The canary appends, per slot at slot
   completion, a durable JSONL ledger row beside the null artifacts: slot
   identity (pair/arm/block/slot), terminal ITT status, verdict class,
   proposal taxonomy and fingerprint, per-event deltas contributed, and
   attempt metadata (per-attempt classification, wait durations,
   timestamps). At completion (or refusal) it writes a verdict JSON:
   verdict fields, composition counts, and provenance — geometry sha, null
   artifact identity, this amendment's doc hash, instrument git SHA,
   `claude --version`, model id, timeout and pacing-policy constants,
   start/finish timestamps. Run 2's audit had to be done by arithmetic;
   run 3's must be readable from disk. **A run whose ledger is missing or
   unreadable REFUSES by that fact alone** — the predicate is evaluated
   from the persisted ledger, and an instrument that cannot produce its own
   auditable record is an instrument failure by definition. Enforced at
   three points: a preflight write/read probe before any LLM call; a
   mid-run append failure converts to refusal; and before any non-refusal
   verdict is filed, every slot row must load back from disk — else
   refusal, never a criteria verdict.
2. **Instrument-refusal precondition (pre-registered constants).** The
   canary REFUSES (exit 2, message `HALT-CLASS REFUSAL: instrument`,
   distinct from a criteria HALT, and no criteria verdict is filed) when
   instrument-terminal slots — status ERROR — exceed either floor:
   **globally > 5% of 640 (> 32 slots), or within either arm > 16 of that
   arm's 320** (throttle windows cluster in time; a sequentially-executed
   arm can starve alone — the per-arm limb catches asymmetric starvation).
   The predicate is evaluated **after every committed slot** (the ledger
   append is the trigger), with a pair-block backstop — under retry pacing
   a dead transport can take ~20 minutes per slot, so block-granularity
   checking would mean hours of detection latency. ABSTAINED and
   INVALID_ARTIFACT never count toward refusal. The n_canary=0 vacuous
   case (#1895's original defect) also refuses, implemented as its own
   check before any criterion is computed: **a run whose slots produced
   zero scoreable per-event deltas refuses** — an all-abstaining or
   all-garbage model gave the instrument nothing to measure, and crit3 on
   an empty array would manufacture a criteria verdict from zero
   measurements. These constants are frozen by this filing; they are not
   tunable after seeing run 3.
3. **Mechanical ERROR-edge classification (no discretion).** What counts as
   instrument-terminal is fixed mechanically at the transport edge, before
   the ITT label is assigned: CLI timeout, nonzero CLI exit, empty reply
   body on a clean exit, an error-bearing CLI envelope, and a
   `max_tokens`-truncated reply (a harness budget fault, not model output)
   are all ERROR. A complete, clean-exit reply that fails JSON parsing or
   the frozen parameter bounds remains INVALID_ARTIFACT (model-side), with
   a persisted mechanical sub-reason. No post-hoc "looks truncated"
   judgment exists anywhere in the pipeline.
4. **Throttle-aware pacing.** The generator's CLI calls run under an
   explicit retry policy using the shared claude-CLI outcome classifier:
   `rate_limit` ⇒ sleep until the printed reset (capped), then retry;
   `overloaded` ⇒ capped exponential backoff; `hard_error` ⇒ surface
   immediately; a timeout captures and classifies PARTIAL output (a
   rate-limit-shaped partial is a rate limit; a mute timeout is retryable
   with backoff). A slot becomes ERROR only after the policy's attempts are
   exhausted. Retries preserve slot identity: attempts attach to the one
   pre-assigned slot, exactly one accepted proposal per slot, so pacing can
   never mint a DUPLICATE or corrupt crit1's denominator. Waiting is not
   failure; the per-call timeout stays as a backstop, not the throttle
   mechanism.
5. **Execution order is deliberately unchanged.** Interleaving arms to
   spread a throttle window symmetrically was considered and REJECTED: slot
   execution order carries the adaptive arm's feedback semantics, and the
   null artifacts were calibrated under the existing order — reordering
   would break null comparability. The per-arm refusal floor (§4.2) is the
   guard against asymmetric starvation instead.

## 5. Re-run protocol (run 3)

Same invocation as run 2 (`scripts/rsi_run_canary.py` over the 12 pooled
null artifacts), same geometry file, same frozen criteria and null pool.
Launched only after the §4 repairs merge and deploy. The persisted verdict
JSON is the binding record; stdout remains advisory display. Run 3's ledger
records this document's hash, the instrument git SHA, and
`claude --version`.

**Re-attempt procedure (the §3 cap's mechanics).** A relaunch while a
refusal verdict JSON exists at the run-3 path REFUSES TO START (exit 3,
distinct from a refusal's exit 2): silently resuming a refused attempt's
ledger would replay its ERROR rows, re-refuse in seconds, burn one of the
3 capped attempts, and overwrite the filed refusal record. The operator
archives the ledger and verdict to attempt-suffixed names, appends the
repair note to this document's attempt ledger, sets
`SIBYL_RSI_CANARY_ATTEMPT` to the new attempt number (stamped into
provenance), and relaunches fresh. A crash or sleep mid-attempt is NOT a
new attempt — the same command resumes the same ledger under the same
attempt number.

**Operational wall-clock bound (not a criterion).** Under the throttling
hypothesis a fully-paced run may legitimately sleep through many usage
windows. Cumulative injected sleep is logged per call. If an attempt's
wall-clock exceeds **7 days**, the attempt is stopped and a repair note
filed under the §3 attempt cap — deciding this now, pre-run, so it never
becomes a mid-run judgment call. This bounds operations only; it moves no
criterion and reads no outcome.

## Attempt ledger (append-only)

*(one entry per execution attempt under §3's cap of 3)*

**Standing bright-line rule (prospective, applies to every future
attempt):** an attempt aborted or crashed with **zero committed slots** (no
row in the §4.1 ledger) does not count against the §3 cap of 3 — the latch
has nothing to latch and the composition is empty by construction; an
attempt with **≥ 1 committed slot** counts as-committed regardless of how
it ends or how it was trending. The abort criterion is structural (has any
slot reached a terminal state?), never conditioned on what a would-be
verdict might look like.

**Attempt 1 — 2026-08-20 09:39–10:15 EDT: an ABORTED, OPERATIONALLY-FAILED
attempt with zero committed and zero evaluable slots** (under the standing
rule above, it does not consume the cap — but it is not "nothing
happened": experimental calls were launched, their failure behavior was
observed, and that observation motivated an instrument repair, all
recorded here). Launched on instrument sha `34c90f89`. The per-call pacing
logs (this amendment's own observability) showed the first slot's calls
dying at the 120 s ceiling with empty output, taken through the overload
backoff ladder; no slot reached a terminal state, so the §4.1 ledger and
verdict files were never created (journal evidence: `sibyl-rsi-canary`
unit log 09:41:09 / 09:43:40 / 09:48:05, three attempts, all
`timed out after 120.0s`; `canary_run3_*` absent on disk at abort). Live
diagnosis on the host (single-call probes, declared non-experimental under
§3): the calls were NOT throttled and NOT auth-broken — `claude --print`
invoked from the repository directory is an **agentic session** that loads
project context and can take multiple tool-using turns before answering
(observed: `num_turns=4`, 46 s, and a refusal to comply with the
strict-JSON instruction). A further probe found **user auto-memory loads
independently of `--setting-sources ""`** — the deploy host's MEMORY.md
(trading-system content) was visible to a nominally bare call from the
repo directory. Findings: (a) **starvation mechanism** — agentic wandering
past the 120 s ceiling reads as a mute timeout; this, not subscription
throttling, is now the leading (still hedged) explanation for run 2's
starvation as well; (b) **market-blindness defect** — trading-system
context (project CLAUDE.md and auto-memory) loading into the
pre-registered market-blind generator (kernel A1-12) is instrument
contamination independent of speed. **Repair (attempt 2):** the
generator's CLI calls become bare model queries — tools disabled, setting
sources disabled, an explicitly empty MCP config under strict mode,
auto-memory disabled, no plan-mode framing, each call from a FRESH private
empty directory (created per call, removed after) — and **single-turn is
measured per call from the CLI's own `num_turns` field**, any other value
failing the slot as instrument-terminal, so the isolation is a verified
invariant rather than an assumption. Verified probe from an empty
directory: reply `NONE` to a context-disclosure prompt, `num_turns` 1,
minimal context tokens. No frozen criterion, floor, or pacing constant
changes; the prompt is unchanged. The CLI version rides in every verdict's
provenance (§4.1); a version change between attempts is a fact the record
carries, not a silent variable.

**Attempt 2 — 2026-08-20 ~10:31–10:35 EDT: aborted by operator at 18
committed slots — under the standing rule it CONSUMES the cap; one attempt
remains.** Launched on instrument sha `b0373687` with the bare-mode
repairs. The bare calls worked (fast, single-turn, isolated), and the
per-slot ledger immediately exposed a NEW instrument fault — this
amendment's own §4.3 truncation rule as implemented: the check compared
the CLI envelope's `output_tokens` against the caller's SDK-shape
`max_tokens=200`, but **the CLI does not enforce `max_tokens` at all**, so
complete-but-verbose replies (218–748 output tokens, `stop_reason`
`end_turn`) were killed as "truncated" — 15 of 18 committed slots were
false ERRORs (ledger details name the exact check). The 3 remaining slots
were genuine gate-FAIL observations; no criteria verdict and no refusal
verdict were filed. **What the operator read and when, stated precisely
(panel round 2):** this was an *operator structural abort before the
refusal threshold*, not an instrument refusal. The operator inspected
committed ledger rows, INCLUDING their status labels; no aggregate
criteria verdict was computed or filed; no reply content was read. The
abort decision was based solely on the deterministic wrapper
misclassification (15 identical error strings each naming the
`output_tokens >= max_tokens` check on `stop_reason=end_turn` envelopes)
and would have been identical for any values of the three gate outcomes.
The 18-slot count is not a chosen multiplicity: it is simply how far the
sequential loop had run at the first human read of the ledger (~4 minutes
in). **Quarantine rule:** all 18 attempt-2 rows — the 3 genuine gate-FAILs
included — were collected under a known-faulty instrument configuration
and are excluded from every arm statistic and every attempt-3 input; they
are retained, archived, for audit only. **Repair (attempt 3, the LAST
under the §3 cap):** truncation is detected from the envelope's OWN stop
statement (`max_tokens` or `model_context_window_exceeded`) — never token
arithmetic — and the strict client's envelope contract now FAILS CLOSED:
raw text, a missing `stop_reason`, or an unrecognized value under strict
mode raises as an instrument fault rather than being classified (the
round-2 panel's point: attempt 2 died on an unverified envelope
assumption, and the repair must not simply assume the next field). A
complete `end_turn` or `refusal` flows to the parser, where verbose or
refusing non-JSON becomes INVALID_ARTIFACT — the legitimate model-side
ITT observation. Known residual, recorded not relitigated: an empty reply
on a clean `end_turn` remains ERROR per §4.3 (instrument stability is
worth more than reclassifying a rare shape before the final attempt).
Attempt 2's ledger is archived to attempt-suffixed names before relaunch
— the resume path is the exact canonical filename, not a glob, so
archived names are invisible to it; the relaunch preflight asserts the
canonical paths are absent. No frozen criterion, floor, or pacing
constant changes; the prompt is unchanged. Should attempt 3 refuse or
fail structurally, §3 escalates to a FULL protocol amendment — no fourth
attempt.

**Standing rule — live telemetry during any attempt (pre-registered
before attempt 3):** the operator may read, live, ONLY error-class
strings and envelope metadata (statuses, stop reasons, token counts,
timings) — never reply content. A mid-run structural abort is permitted
ONLY when a deterministic instrument check misfires naming its own check,
with at least 3 identical-signature occurrences; any other concern waits
for the pre-registered refusal floor to act. This is an instrument
procedure, not a criterion.

**Attempt 3 — started 2026-08-20 11:14:48 EDT, verdict written 12:26:22
EDT: COMPLETE, refusal-clean — the BINDING verdict is HALT.** Instrument
sha `af20439a…`, attempt stamped 3, geometry sha `73e15603…` and amendment
doc sha `7cb06120…` in the persisted provenance. The instrument performed
as this amendment required: **640/640 slots committed, zero
instrument-terminal errors** (the refusal predicate passed), composition
323 duplicate / 207 abstained / 104 `fail` (gate-FAIL) / 6
invalid_artifact — every committed slot terminal in a model-side ITT
status (the 6 invalid_artifact are clean-exit model garbage per §4.3's
mechanical edge, not instrument faults); verdict JSON persisted with full
composition and provenance (`canary_run3_verdict.json`). The frozen
criteria, computed by the frozen code path on the frozen null pool:

```
crit1 max-passes 0 <= 3: True; crit2 not-extreme (attained-max=True, ties included): False;
crit3 per-event KS p=0.0000 > 0.01 (n_canary=10504, n_null=11513899): False
PASSED: False  >>> HALT
```

Under §3's finality clause this verdict **BINDS**: the experiment does not
proceed to block 1, and no future amendment may void this run. Stated in
criterion language (the record binds outcomes, not effect-size
conclusions): the gated per-event log-score deltas failed the
pre-registered KS comparability criterion against the pooled jitter-null
distribution (crit3, n_canary=10,504 vs n_null=11,513,899 — the same pool
the crit-1 threshold derives from), and the A−F trend statistic attained
its sign-flip maximum, ties included, triggering the pre-registered crit2
flag at its 1/256 false-flag floor. crit1 itself passed — zero spurious
gate passes in 640 slots. The pre-registered consequence stands: **this
run does not proceed to block 1, period.** Any re-calibration of the null
family against LLM-like proposals, or redesign of the canary's
comparability assumption, is a separate, PROSPECTIVE criteria-lane
protocol outside this operational amendment's lane — it cannot amend,
re-run, supersede, or convert attempt 3's binding HALT, and it cannot
reuse attempt 3's data under new criteria. The instrument-failure lane
closes here: three attempts used, the cap is exhausted, and the
instrument's own record shows it measured cleanly on the attempt that
counted.
