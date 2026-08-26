# RSI Unblocking — Bootstrap Spec

**Date:** 2026-08-23
**Status:** Scope cut after panel F1; hardened after panels F2 (exit-code design) and
F3 (code review). Deterministic bootstrap only; no agents in scope.
**Shipped:** B-5, B-1 core + hardening, the pre-signing gate. **Diagnosed:** B-4.
**Blocked:** the 77-site exit-2 remap, until the A7 experiment seals.
**Supersedes:** the six-component "Agent Fleet Phase 1" design of the same date, now
demoted to Appendix A (recorded constraints, not a plan of record).

> **Why this document shrank by two thirds.** It began as a six-component agent-fleet
> design. Panel F1 (7 legs) reviewed the committed artifact and returned unanimously that
> it was scaffolding grown larger than the thing it scaffolds, and that **B-1 alone
> unblocks the next RSI run**. Three of its findings were verified defects, not opinions
> (§3). The fleet design is preserved in Appendix A and returns as its own spec when human
> merge is demonstrably rate-limiting a pre-registered experiment. It is not that today.

---

## 1. The objective

**RSI is the product.** Everything here is what has to be true for the RSI loop to turn
without operator babysitting. Development throughput is a real and separate problem
(Appendix A); it is not what is between the operator and RSI.

---

## 2. What is actually blocking RSI

Measured 2026-08-23, from the live box and the live repo.

### 2.1 Verdicts render as crashes

The operator's own rule (`feedback_a_detection_is_not_a_failure`): **0 = ran clean · 2 =
ran to completion AND detected · 1 = the script itself broke.**

**Corrected after panel F4 (OpenAI, verified):** an earlier draft said "19 permanent unit
files encode this via `SuccessExitStatus=2`". That was the count of files *containing the
string*, comments included. The real inventory:

| directive | units | meaning |
|---|---|---|
| `SuccessExitStatus=2` | 5 | the house rule |
| `SuccessExitStatus=0 2` | 2 | the house rule |
| **`SuccessExitStatus=0 1`** | **4** | **the INVERSE convention — see below.** MIGRATED 2026-08-26: all four now carry `0 42`; the inverse convention no longer exists in the tree. |
| `=3`, `=2 3`, `=0 143` | 3 | per-unit codes |

So **seven** units follow the house rule, not nineteen.

**A second, inverted convention is live.** `sibyl-daily-reconciler`,
`sibyl-network-postboot`, `sibyl-price-cache-seam-audit` and `sibyl-positions-reconcile`
all bless exit 1, each with a comment arguing the case — e.g. *"The wrapper exits 1 when
it FINDS a seam … Accept exit 1 at the systemd level so a genuine detection is not
indistinguishable from a crash. Exit 2+ remains a real failure."* Their vocabulary is
**0 = clean, 1 = detected, 2+ = broke** — exactly reversed from the house rule on the two
codes that carry meaning.

Consequences:

- These are deliberate, not oversights. But an uncaught Python exception also exits 1, so
  a crash *before* the unit's webhook fires is blessed into silence — the ipc-staleness
  shape ("a dead watchdog reporting OK"), narrowed to the pre-webhook window.
- **The B-1 remap must reconcile TWO legacy conventions, not one.** A mechanical
  "detected → 42" sweep over the 77 sites would silently invert these four. They need
  per-unit classification before any remap touches them.

Two units read as `failed` on gmk. **Both exited 2. Both succeeded:**

| Unit | Exit | What it actually reported |
|---|---|---|
| `sibyl-a6-collect.service` | 2 | Verified its freeze tripwire, ran the frozen derivation, emitted `TERMINAL: pass_fraction_endpoint_inviable_at_feasible_scale — run 4 does not launch`. A power calculation returning a valid negative verdict. |
| `sibyl-rsi-canary.service` | 2 | Ran 1h11m over 200 replicates / 12 shards / 11,513,899 per-event deltas, emitted `HALT: the experiment does NOT proceed to block 1; amendment required`. A pre-registered null control correctly firing. |

Both are **transient** (`systemd-run`), so neither inherits `SuccessExitStatus=2`. systemd
rendered two successful scientific detections as crashes, the liveness sweeper filed
criticals, and the operator read the resulting inbox as evidence the research program had
failed. **It had not — it returned two rigorous negative results.**

### 2.1a What blessing an exit code does NOT buy — RE-measured on gmk, systemd 257.13, 2026-08-25

> **This section previously carried a wrong measurement.** It claimed the blessed
> code collapsed to 0. It does not. The retraction and its cause are below, because
> the error propagated into five modules, a unit file, and a panel round.

```
exit 42 + SuccessExitStatus=42  ->  Result=success   ExecMainStatus=42
exit  0 + SuccessExitStatus=42  ->  Result=success   ExecMainStatus=0
exit 42 + no bless              ->  Result=exit-code ExecMainStatus=42
exit  2 + SuccessExitStatus=2   ->  Result=success   ExecMainStatus=2   <- the collision
```

`SuccessExitStatus` flips `Result` to `success` and **preserves** `ExecMainStatus`.

**Why the first measurement was wrong — the instrument, not systemd.** TWO mechanisms
produce the `0/0` artifact, and a plain `systemd-run` transient hits both, which is why the
wrong table looked self-consistent. *Before exit:* `Type=simple` reports
`ActiveState=active` the instant the process is **forked**, so polling `ActiveState` and
then reading `ExecMainStatus` reads an unset field. *After exit:* a transient without
`RemainAfterExit=yes` goes inactive and is unloaded, and `systemctl show` on an unloaded
unit answers with **defaults** — also `0/0`. Replayed on gmk:

```
at first active : ActiveState=active   Result=success Status=0 Code=0
after real exit : ActiveState=inactive Result=success Status=0 Code=0
```

The 42 is visible only under `Type=oneshot` + `RemainAfterExit=yes`. The harness ships as
`scripts/systemd_exit_contract_null_battery.sh` with its own null (`H0`: sleep 3, exit 7 —
read early it reports 0/0 instead of 7), because being unreproducible is what let the wrong
number stand.

**C2 is retracted in full — conclusion as well as premise.** The pair
`(Result, ExecMainStatus)` encodes all three states: `success|0` clean, `success|42`
detected, `exit-code|N` broken. "No `SuccessExitStatus` value can carry a three-state
verdict" survives nowhere. What survives is narrower: the verdict is **unsurfaced** (every
consumer is failure-triggered; systemd has `OnFailure=` and no `OnSuccess=`),
**unpersisted** on the production launch path (plain `systemd-run` loses it to unit GC, per
the replay above), and **unelaborated** (one code per detection is a bit, never the
evidence).

Consequences for this spec:

- **B-1 still earns its place, and 42-over-2 is now measured rather than argued.** The
  last row is the collision: blessing 2 makes a genuine usage error — argparse, a bad
  script path, a bash parse failure — read as `success`. Blessing 42 leaves it at
  `Result=exit-code`, where it still alarms.
- **B-1 does not deliver "systemd tells you a detection happened" — but not for the
  reason first given.** The status *is* distinguishable (`success|42` vs `success|0`).
  Nothing reads it: `decision_support.py` enumerates from `list-units --failed`, and a
  blessed unit whose `Result` is `success` never appears in that list.
- **B-7 is justified on durability and payload, NOT forced by impossibility.** It is the
  channel that carries *which* verdict fired and its evidence, and that survives the unit
  lifecycle. An `ExecStopPost=` hook reading `$EXIT_STATUS` / `$SERVICE_RESULT` fires
  before GC and is a genuine alternative **for the detection bit alone** — it cannot carry
  the artifact. Do not re-state B-7 as forced; that is C2's ghost.
- **A live defect this exposed.** `monitoring/metrics.py::_collect_timer_status` judged
  health on `ExecMainStatus` alone, so a blessed detection set `timer_last_run_status = 1`
  (failed). B-1 was *relocating* the false alarm, not removing it. Fixed to judge on
  `Result`.

**Panel note.** Legs that affirmed "B-1 cannot make a detection distinguishable" (C2 in
round F2) were reasoning from the number in this section and inherited the artifact. That
conclusion is now retired; their reasoning from it was sound.

### 2.2 The real cost is latency, not compute

| Verdict | Written | Read |
|---|---|---|
| `rsi-canary` HALT | Aug 20 | Aug 23 (**3 days**) |
| `a6-collect` TERMINAL | Aug 21 | Aug 23 (**2 days**) |
| A7 prelaunch sweep | Aug 23 17:27 | Aug 23 17:32 (**5 min**, with a watcher armed) |

The A7 sweep itself was 3h04m of wall clock. **The read-latency on the previous two
verdicts exceeded their compute time by an order of magnitude.** A flywheel's period is
compute *plus* the time a verdict sits unread; only the second term was broken, and it is
free to fix.

### 2.3 The alarm flood taxes the same attention

`sibyl-a6-collect.service` produced issues #1934, #1942, #1960, #1964, #1965, #1966 —
**7 issues over 3 days for one root cause.** Titles fork on failed-unit *set membership*
(`failed_units=…,sibyl-pa…` vs `…,sibyl-au…`), minting a fresh signature per change.

`incident_signature.py` **already contains** `_canonicalize_service_enumeration`, written
for precisely this growing-tail shape, plus a canonical liveness set-key and its inverse
`parse_liveness_signature`. The coalescer exists and is not coalescing. That is a bug
report against existing deterministic code — **not a specification for an agent.**

### 2.4 A fix for 2.1 is stuck behind a visibility bug

Draft PR #1948 fixes an adjacent instance of the exit-code defect class. It cannot merge:
`_maybe_autoready` requires `classify_diff(...) == SAFE`, and under the `docs/`-only
allowlist that can never match a change to `src/sibyl/monitoring/`.

### 2.5 RSI compute was deprioritized on its own box

The A7 sweep ran at `nice 15` while CI runners sat at `nice 0` — 16 cores, load peaked at
32. The thing the operator called the goal was the lowest-priority work on the machine.
Corrected in-flight to `nice -5`; a durable policy is B-6.

---

## 3. Verified defects in the superseded design

Recorded because each was checked against source, not accepted on the panel's word.

1. **"The Executor holds the ONLY merge-capable credential" was false.** Four merge routes
   exist, all on ambient `gh` auth:
   `dispatch/automerge.py` · `dispatch/pr_merge_consumer.py:161` ·
   `monitoring/portal_routes.py:5071` (`api_portal_pr_merge`) · `scripts/safe-merge.sh`
   (whose own comment says "intentionally … defeatable"). Any agent that can run `gh`
   already has merge authority. Credential separation was asserted, never specified.

2. **"Retire the latch in place" removed the emergency brake.** Leaving
   `AUTOMERGE_SUSPENDED = True` while a new path bypasses it means setting that boolean
   during an incident stops nothing. 6/7 legs independently. The correct move is to
   **delete** the unattested path, not park it behind a constant.

3. **The Phase-2 gate passed the disaster it was designed to detect.** Tested against live
   data on the day it was written:

   | Clause | Status 2026-08-23 |
   |---|---|
   | G1 no PR >7d in any state | **PASSES** — 0 open PRs older than 7 days |
   | G2 alpha ≥40% of merged | **PASSES** — 54% |
   | G4 median decision ≤7d | **PASSES**, and is *logically implied by G1* — zero independent work |
   | G5 revert rate below baseline | **vacuous** — 0/0 denominator, no Executor existed pre-launch |
   | G3 ≥10 deny-list PRs decided | only clause that plausibly fails; "decided" counts closures |

   Four of five green while merged PRs fell 508→147 and 11 finished PRs sat parked.
   **A gate the disaster passes is mis-specified.** Same failure class as the pre-ADR-028
   equities metric and the RSI K=1 design (`min achievable p = 0.5`): a measurement
   structurally incapable of detecting its own subject. The null test for any gate is
   *"would this have fired during the incident?"* — one `gh pr list` answers it.

4. **§10 contradicted itself:** B-3 said land #1948 manually; a later line said #1948
   becomes the fleet's first attested merge. Resolved by dropping the fleet from scope.

---

## 4. Scope — the bootstrap

All deterministic. No agents. No LLM in any decision path.

| # | Item | Why it is on the RSI critical path |
|---|---|---|
| **B-1** | Exit contract on **42, not 2** (`monitoring/exit_contract.py`): `build_launch_argv` / `render_launch_block` / `lint_launch_text`. Panel F2 rejected blanket-2 7/7 — 2 is the getopt usage-error convention, so argparse, click, bash parse errors, grep/diff/tar/make and gzip-on-warning all emit it. **Shipped** `8cd5e528`+`cf97e542`. | **The** blocker. See §2.1a for what it does and does not buy. Remaining: CI registration, null tests on gmk, and the 77-site remap (blocked until A7 seals). |
| **B-2** | Make non-WIP drafts visible to `automerge` and `reconcile` | Unblocks #1948 and the documented draft-rot class |
| **B-3** | Land #1948, **by hand** | The adjacent exit-code fix. Do not wait for any fleet. |
| **B-4** | **DIAGNOSED** (see §2.3 — root cause is set-keying, not a broken canonicalizer). **Fix** the coalescer set-key fork — diagnose, then repair `_canonicalize_service_enumeration` | An open flood spends the attention RSI needs. Downgraded from "diagnosis only": leaving it open is the operator-terminus problem. |
| **B-5** | **SHIPPED** `076715a0`. Correct `automerge.py`'s stale "no branch protection" rationale | `main` on `sibyl-o/sibyl` now carries branch protection with six required contexts (`lint`, `typecheck`, `config-validate`, `ocaml`, `test (domains…)`, `test (non-domains…)`). A comment that justifies a policy is load-bearing on review. |
| **B-6** | Durable CPU policy: RSI research work outranks CI on gmk (systemd slice with `CPUWeight`, or launcher `Nice=`) | §2.5. Costs nothing, compounds on every future sweep. |
| **B-7** | **RSI verdict collector** — see §5 | The measurement leg of the RSI flywheel. |

**Convert the research jobs to permanent units** with the correct exit contract as part of
B-1. Transients were the footgun; §2.1 is the receipt.

---

## 5. B-7 — the RSI verdict collector

The one thing the superseded design was *missing* rather than over-building. Every panel
leg that discussed measurement converged on it independently.

**The gap.** The superseded spec said "nothing scores whether a merged PR moved a gate."
One level down, **nothing scores the RSI verdicts either** — which is exactly why two of
them sat unread for days. ADR-021's critique applies to the research loop itself:
generation is real (417,792 evaluations in one sweep), but the verdict has no consumer.

**The loop this closes:**

```
experiment ──► verdict artifact ──► SCORED LEDGER ──► follow-up ticket ──► PR ──► merge
                                    ▲
                                    └── this is the missing middle
```

**Shape.** Deterministic, no LLM. A parser + an append-only table:

- Watches the known verdict artifacts: `derivation_report.json`, `canary_*_verdict.json`,
  `prelaunch/*.json`, `outcome.json`.
- Extracts the pre-registered decision fields as data — `verdict`, `passed`,
  `terminal_finding`, `launch_blocked_by`, `viable`, per-criterion booleans, provenance
  hashes (`corpus_sha256`, `geometry_sha256`, `script_sha256`, `base_seed`).
- Appends one row per verdict, keyed by `(run, attempt, artifact, provenance_hash)`.
  Never mutates; a re-derivation is a new row.
- **Notifies on write.** The 5-minute read-latency in §2.2 came from an ad-hoc watcher;
  this makes it structural.
- Emits nothing when nothing changed. It is a collector, not a producer of tickets.

**Precedent to follow, not duplicate:** `monitoring/scoreboard.py` +
`scoreboard_metrics.py` already implement exactly this shape against
`model_performance_series` for model quality. Point the same pattern at the experiment.

**Explicitly not in scope:** deciding what a verdict *means*, proposing amendments, or
touching the pre-registered protocol. It records; the operator adjudicates. The
pre-registration's amendment procedure and the launch checkpoint are untouched.

---

## 6. Non-goals

- **The ADR-005 capital gate is untouched.** Live capital still requires operator
  `/promote_from_shadow`. Safety, not throughput.
- **The RSI pre-registration is untouched.** Amendments stay forward-only per §9 of
  `docs/preregistration/2026-08-07-rsi-kernel-v1.1.md`; **launch remains an operator
  checkpoint.** Nothing here may auto-launch an experiment.
- **No agents.** Every item in §4 is deterministic code or a config change.
- **No new producers.** The RSI producers already exist and already run.
- **Not a rewrite of the incident pipeline.** B-4 repairs one function.

---

## 7. Current RSI state (2026-08-23 17:27)

Recorded so the next reader does not re-derive it.

- **A6: TERMINAL.** `pass_fraction_endpoint_inviable_at_feasible_scale`. Corpus of 640:
  323 duplicate / 207 abstained / 104 fail / 6 invalid / **0 pass**;
  `viability: collection passes 0 vs floor 5`. With a zero-pass null the pass-fraction
  slope is structurally blind. The report named the forward path: *instrument-lane
  amendment (gate, prompt, or proposal space), not further criteria-lane recalibration.*
- **A7 filed the same day** (#1940 draft → #1941 IN FORCE) and is implemented across ~20
  PRs, most recently #1967 (over-binding scope, anchor family, parallel sweep).
- **A7 prelaunch sweep completed 17:27**, 3h04m, 12 workers:

  ```
  verdict            "satisfiable"
  launch_blocked_by  []
  degenerate_legs    []      over_binding_legs  []
  417,792 evaluations · 340,608 eligible · 64 block worlds · grid 24×16×17
  decision_null_mc   rate 0.0035  CI95 [0.00277, 0.00442]
                     within_ceiling: true   non_inert: TRUE
  ```

  **`non_inert: true` is the repair of the exact defect A6 was terminal on** — the null now
  moves (70 promotions in 20,000) instead of being floored at zero, while staying inside
  the A5 ceiling (0.7 implied promotions in a band whose cap is 4).

Next: freeze record, then the **operator launch checkpoint**.

---

## Appendix A — deferred design (constraints, not a plan)

The six-component fleet (Change Governor, Merge Executor, Incident Correlator, Triage
Watchdog, exit-contract enforcer, Scoreboard) is deferred in full. Its defensible ideas
are recorded here so they are not re-derived, and so the defects in §3 are not repeated.

**Preserve when it returns:**

- **Merge authority fails CLOSED; alarm authority fails OPEN.** Their catastrophic failures
  are opposite — merging bad code versus hiding a real alarm — so their defaults must be.
- **Coalescing groups, never drops.** May only comment on an existing issue; never suppress
  first-seen creation, never close. The flood becomes one issue with `occurrences=7`. If the
  coalescer dies you get seven issues again — loud, not silent.
- **Capability separation, done properly.** Per-SHA attestation bound to `head_sha` *and*
  `base_sha`, hashing reviewed content rather than the filename list, with a dedicated OS
  identity and scoped credential. **Blocked on first closing the four merge routes in §3.1**
  — credential separation is meaningless while four paths share ambient `gh` auth.
- **Delete, do not retire in place.** Removing the unattested merge path is the control; a
  boolean is not.
- **Meta-deny by capability closure, not a path list.** A static list cannot express blast
  radius: a new file matches nothing at creation and is governance-critical after the
  one-line import that wires it in. Needs default-deny on governance namespaces plus
  reserved-name globs. Additions the panel identified as missing: `tools/mcp-expert-panel/`,
  all of `.github/**`, the attestation harness and ledger schema/migrations/grants, the
  dispatch worker and tool-allowlist interpreter, CI config consumed by required checks
  (`pytest.ini`, `conftest.py`, `scripts/check_*.py`), `pyproject.toml`, branch-protection
  config, the deny-list's own definition file, and B-1's wrapper once it lands.
- **Any gate must be null-tested against the incident that motivated it** before it ships.
  See §3.3.

**Revisit trigger:** when human merge is demonstrably rate-limiting a pre-registered
experiment. Not when the loop feels slow — that is verbatim the rationalization
`automerge.py`'s own comment forbids.

---

## Appendix B — panel provenance

Two rounds, both `panel_consult`, `reasoning_effort=high`. Raw legs preserved before
adjudication per `feedback_persist_panel_results_before_adjudicating`.

| Round | Legs | Subject |
|---|---|---|
| **F1a** | 6/7 (DeepSeek `HTTP 402`) | the design sketch — produced the six-component shape |
| **F1b** | **7/7** | the committed artifact — returned "cut most of it" |

Payload arrival verified against fabrication by grepping leg responses for identifiers
present only in the payload (`#1718`, the `0.067 ms`/`64.6 ms` EXPLAIN pair, `#1603`,
`778`, `11,513,899`, `head_sha`). Confirmed both rounds.

**Adopted from F1b:** cut §4–§9 (7/7) · B-1 alone unblocks the next RSI run (OpenAI, Grok,
GLM) · B-4 upgraded from diagnosis to fix (Grok, Kimi) · merge #1948 by hand rather than
via a bootstrap recursion (Grok) · the verdict collector (Kimi, GLM via §11.2) · delete
rather than retire the latch (6/7) · the four merge routes (OpenAI, verified) · the gate's
null failure (Kimi, verified).

**Rejected from F1b:** Mistral's (C), which judged the gate "robust." It tested exploits
one clause at a time and missed combinations; the empirical test in §3.3 refutes it
directly — four of five clauses pass during the collapse.

---

## References

- `docs/preregistration/2026-08-07-rsi-kernel-v1.1.md` — the RSI protocol; §9 amendments
- `docs/adr/021-measurement-first-flywheel.md` — the generation/actuation/measurement critique
- `docs/adr/005-autonomous-multi-domain-learning.md` §7 — the capital gate left intact
- `src/sibyl/research/rsi_experiment/` — A6/A7 modules (`a7_prelaunch.py`, `a7_derive.py`, …)
- `src/sibyl/monitoring/incident_signature.py` — `_canonicalize_service_enumeration` (B-4)
- `src/sibyl/monitoring/scoreboard.py` — the collector pattern B-7 should follow
- `src/sibyl/dispatch/automerge.py` — `AUTOMERGE_SUSPENDED`, `classify_diff` (B-5)
- `src/sibyl/dispatch/draft_sweep.py` — `_maybe_autoready`, `_ci_fully_green` (B-2)
