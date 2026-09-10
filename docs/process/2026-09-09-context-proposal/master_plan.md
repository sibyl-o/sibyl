# Master plan v2 — 2026-09-09

Panel-reviewed. Seven legs attacked v1; this is what survived, with the reversals named.
Every number was checked against `origin/main` at `7f315a455`, the PR bodies, or gmk
directly on 2026-09-09. Where the panel and the source disagreed, the source won, and
that is recorded too.

## What the panel changed, in one table

| v1 said | v2 says | who moved it |
|---|---|---|
| merge 2149 first | **containment first, hotfixes second, 2149 split in two** | 6 of 7 |
| "2162 before 09-16" | the wrong rows are written **09-18** (`factory.py:4588`); **pause the settler** | Kimi, verified |
| 2145 tri-state last | **2145 early** — the dependency is epistemic, not an import | OpenAI, Grok |
| one stamp policy for all four ledgers | **two policies**: observations get a stamp; world labels get superseding rows | Grok, Kimi, OpenAI |
| one more round on 2148 | **park 2148**; the stopping rule never terminates by construction | 5 of 7 |
| D6 "compute both, record both, ship" | **waiver with expiry**; literals demoted to an annex | OpenAI, DeepSeek, Kimi |
| "DL stacker inert — env var set nowhere" | inert by three absences; **the env claim was false** | Kimi, verified on gmk |
| no CI change | **add a non-UTC CI leg before the ratchet merges** | GLM, Kimi |
| Track D after A+B | Track D gated on a **clean-from timestamp** per stream | Kimi, OpenAI, Grok |

Refuted from the panel, with reasons: "1,012 is unsourced" (it is in #2164's body, sampled
1,200); "the R job will revert #2159 nightly" (#2159 rewrites `ingest_games.R` itself);
"migrate the Festina prices in place" (the 162 unexplained rows need a rule a migration
would have to invent; a stamp does not); "leave the three DL gates alone" (the count reads
5 on gmk, so they hang on one guard — worth a separate PR, not worth leaving).

---

## The shape, unchanged

**R1 — time has no named basis.** Nine demonstrated wrong numbers, each with a green PR.
**R2 — absence coerces to "fine."** Six faces found 09-08; the promotion gate is the one
place it is done right.
**D — the DL experts** are worse than a constant at n≈85k, decommissioned on paper 07-24,
retrained 09-06, and **still counted as 5 on the live registry** — so the ADR-005 "≥5"
precondition is currently satisfied and three fail-closed gates hang on the Spearman
guard alone (`adr005_gate.py:134`, enforced, fail-closed, 0.987 vs 0.95).

---

## Track A0 — containment. Ops, today. No PR, no panel.

The plan's largest omission. Three legs independently named it the highest-EV change:
every stamp, migration, baseline and revalidation downstream is worth exactly the
cleanness of the data after some date, and that date does not exist yet.

| stream | action | why now |
|---|---|---|
| DL retrain timers (`sibyl-retrain-dl-experts`, `-equities`) | **stop and disable** | fires Sun 09-13 03:08; trains decommissioned models |
| Fed settler | **pause until #2162 lands** | writes 45 wrong rows on **09-18** |
| Festina decision-price recorder | pause, or fix-forward via #2164 within days | appends a wrong price to the primary strategy's ledger every session |
| each of the above | **record the clean-from timestamp** | Track D reads only rows after it |

Also today: read `/proc/<pid>/environ` for every paper daemon and record which carry
stale flags — the crypto stacker flag is live in three sports cohort daemons that never
read it, which is harmless and also a leak nobody knew about.

## Track A1 — hotfixes. Independent of everything. This week.

| PR | why it does not wait |
|---|---|
| **2163** kill switch | live; one ET day, two budgets; halts silently lifted at 20:06 ET. One-file fix naming `America/New_York`. |
| **2162** Fed settler | 09-18. Gates on the data, not the calendar. |
| **2145** tri-state | annotate-only, no import dependency, and the reason every later "green" is interpretable: ERROR above CRITICAL cannot mean anything until "unknown" is a state |

Each merges only after its own panel round. 2163 has one; 2162 has none.

### First-batch panel outcomes, 2026-09-09 12:20–12:50 EDT

All three came back **request changes**. Every one was 9/9 green in CI. That is the fact
about this arc worth stating once, plainly: CI green measured that the tests passed; the
panels measured whether the tests could have failed. Raw legs in
`.claude/handoff/2026-09-09/panel_raw_pr{2162,2163_r2,2145}.md`. Each finding below was
checked by me against the branch before the fold was briefed; the file:line is the check.

| PR | verdict | the finding that decided it | verified at |
|---|---|---|---|
| **2162** Fed settler | 7/7 do not unpause | the new refusal is counted as a miss by `_sweep_forecast_domain`; at `_FORECAST_DEAD_LETTER_MISSES = 3` and a 60s poll, the 45 rows are dead-lettered **three minutes after restart**, days before DFF lands. "Settled wrong" becomes "never settled." Plus: KXRATECUTCOUNT untouched with the identical offset; the "late data" fixture models an August-4 *observation*, not late July data, because the fetcher stamps `obs.date`. | `live_trader.py:501`, `paper_economics.toml:52`, `factory.py:4673`, `macro_fetcher.py:166` |
| **2163** kill switch | 7/7 named a surviving mutation | five of eight books can be moved to UTC with a green suite (only `futures` is pinned; two tests read the table as their own oracle); the `_day_key(now=)` seam has no caller so `.date()` survives ~18h/day; a future-dated key is adopted verbatim and re-anchors mid-session; the code comment says 9.65% where `1−0.951²` is 9.56% | `test_daily_loss_day_boundary.py:163,245,420`, `kill_switch.py:831,847,51` |
| **2145** tri-state | OpenAI request changes, Mistral do not merge, six legs on one CRITICAL/HIGH | **"annotate-only" is false where it matters**: `default_providers()` runs synchronously on the event loop and opens the DB pool with no timeout; the 1s `wait_for` cancels the await, not the thread, so a stalled DB leaves a zombie thread per warning cycle holding a pool connection. And the harness's failure markers are prose substrings that the venue provider's exception path does not emit, so a dead calendar exits green. | `live_trader.py:1370-1382`, `wiring.py:36-46`, `venue_session.py:83` |

**Consequence for Track A1:** 2145 stays early for the epistemic reason, but its fold is now
a prerequisite, not a nicety — as written it can stall the poll cycle of every paper book.
**Q3 decision recorded:** equities stays UNKNOWN; a timer-derived clock would model process
execution, not market expectation, and would be the hand-maintained calendar the PR's own
rules forbid (Gemini, Kimi, against four). But a domain that is 100% UNKNOWN across a replay
must render as UNVALIDATED, never as a clean exit.

**Folds landed, 13:15 EDT.** Every mutation reddened only its own tests; every push verified
against the remote ref.

| PR | fold head | what changed | round 2 |
|---|---|---|---|
| 2162 | `0f323bfaf` | `SettlementBatch` with a `.pending` third state the sweep never dead-letters; RATECUTCOUNT routed through the shared read; `post` = first observation ≥ effective, bounded ≤3d; delta quantized to 25bp (3.875 verified); the five 2026 "held" rows left for D1 | running on the folded diff |
| 2163 | `eee4ab5cc` | every `_DOMAIN_BASIS` value pinned literally, mapping bidirectional; `_day_key(now=)` fixed-instant tests per basis; future-dated key clamped with anchor HELD in both languages; 9.65→9.56; `domain is None` now warns; 19 vectors incl. 07:30Z and 16:59 CT | fold 2b running (Kimi re-run's three additions, as mutations to execute) |
| 2145 | `815b3ae41` | single-flight fire-and-forget annotation, provider construction inside the thread; `Reading.broken` contract, substring markers deleted; `UNVALIDATED` line for 100%-UNKNOWN domains; 23 mutations killed | running on the folded diff |

**Two facts the folds corrected in my briefs:** the DB pool is **16** by default (`db.py:114`),
not 5, and `SibylDatabase.from_env()` builds a **second** pool rather than sharing the
singleton — so the pre-fold leak was worse and differently shaped than stated.
**One new production defect** from 2163's constructor grep, filed as **#2167**:
`copy_cli.py:438` constructs `RiskManager` with no bankroll and no domain under a
`type: ignore[call-arg]`, catches the `TypeError`, prints a yellow warning, and runs. The
copy trader has never had a risk pipeline. `sibyl-paper-copy-trader.service` is active on
gmk.

## Track A2 — the civil module, split from the ratchet.

#2149 bundles two things: the **foundation** (ADR-029 + `src/sibyl/civil.py`, what
2163/2164 call) and the **sweep** (the 506-site ratchet + baseline). The foundation is
small and needs design review; the sweep is mechanical and needs a non-UTC CI leg first.

1. **Add a CI leg with `TZ=America/New_York`** alongside the UTC one. All nine bugs live
   in the UTC/Eastern seam; CI as configured defines the seam away, so every Track A PR
   merges green against the failure mode it exists to fix. One line. Prerequisite.
2. Split #2149. Panel and merge the foundation.
3. Merge **2164** (stacked on the foundation; rebases to the Festina files).
4. Merge the domain fixes **2147, 2152, 2134, 2159** in any order, each with a
   **next-day probe** asserting the wrong rows stopped (exit 2 on detection). Merged is
   not fixed here; a writer already reverted one deployed fix daily.
5. Merge the ratchet. It proves the count did not grow. It does not prove the 497
   uncharacterised sites are right, and nothing in this plan pretends it does.

## Track B — measurement honesty. After 2145.

2161, 2160, 2082, 2157 in any order; **2072 after 2161**. 2157/2160/2161 need panels.

## Track C — symptom fixes. Any time.

2153, 2156. **2115** merges with the rule that no equities metric is compared against the
deployed artifact afterward — both were trained on the same corruption.

## Track D — re-baseline. Gated, not scheduled.

Two prerequisites, both hard:
- a **clean-from timestamp** per stream (Track A0), and the retrain window starts after it;
- every site reachable from the training, serving and evaluation slice either **names its
  basis, is proven unreachable, or is excluded by a predicate with an expiry**.

Without both, a "fresh" baseline registers corruption as the reference and every drift
gate thereafter certifies consistency with it. That is ADR-028 with a civil-module
costume. Shadow promotion is automatic, so the risk is not theoretical.

## Track E — the DL experts. Two motions, not one.

1. **Today (A0):** stop the timers. Then close **#1874** and issue #2142 — not before,
   since #1874 is the only containment for Sunday's run if the stop slips.
2. **Separate panelled PR, after timers are verified stopped:** replace
   `count_dl_experts()` with an explicit `disabled` state that `tournament.py:2063`,
   `hedger_gate.py:167` and `rl_deploy_gate.py:102` read as HOLD; run
   `retire_crypto_v17_cohort.py --apply` so the registry matches the docs; remove the
   default-on `use_dl_stacker` in `equities/model.py:641`. Editing three safety gates is
   its own change, reviewed on its own.

## Track F — consolidate. 2166 + 2150 + 2137 → one PR. One incident, itself R1.

## Track G — records. 2158 (your read; then close 1995, 1997). 2144 merge. 2085, 2066 yours.

## Track H — #2148. Rebase, then round 9.

Conflicts with `main` in the driver and its test (verified with `merge-tree`). Unsigned,
inert by design. Rounds 7 and 8 found defects in the previous round's fixes, which is a
fix process injecting defects — so the next round runs **after** the rebase, on the
rebased diff, asked as "which mutation survives." Not parked for throughput; sequenced so
the round reviews the bytes that will be signed. Turn the round-7/8 defects into
regression tests now regardless.

---

## The seven decisions, v2

**D1 — contaminated ledgers. Two policies, by what the row is.**

| kind | rows | policy |
|---|---|---|
| **observation** of what the instrument used | 1,816 Festina decision prices | stamp the writer version (the `code_build_sha` pattern from #2160), gate every reader that feeds a gate to the corrected side, leave the rows as the record of what the system believed. **Name the 162 unexplained rows before stamping** — a stamp asserting provenance for rows whose provenance is unknown is ADR-028 in metadata. |
| **world label** | 20 MLB outcomes, 171 weather truths, every 2026 Fed row | append a **superseding correction row**; readers take the latest. Append-only is preserved, and "Detroit won" stops being the default read for anything that does not know about a stamp. |

One policy was wrong because recoverability differs: a world label is externally
verifiable and every future training run reads it; an observation is not recoverable
and should not pretend to be.

**D2 — merge 2149 first?** No. Containment, then hotfixes, then the split foundation.

**D3 — round 9 on 2148?** Yes, after the rebase, on the rebased diff. Reviewing
pre-rebase bytes reviews text that will not be signed.

**D4 — DL experts.** Yes, in the two motions above. Correcting my own record: the stacker
path is inert because no crypto process runs, no `dirichlet_stacker.json` exists on gmk
under either model dir, and no crypto process carries the flag. It is **not** inert
because "the env var is set nowhere" — it is set in three live daemons, and a call graph
cannot see that. The conclusion held; the reasoning did not.

**D5 — #1874.** Close, after the timer is verified stopped.

**D6 — the 10-01 revalidation.** Do not run the literals and call it a measurement, and
do not "record both and ship" — that is the same thing with extra steps. Use the waiver
convention: *revalidation deferred until a fresh baseline is registered on the corrected
basis; expires 2026-10-31.* Then revalidate once, on the stamped series, on that basis. The
literals may be run as a sensitivity annex; they are never co-equal evidence. If any
literal is a money threshold it is also a float where the convention demands cents.

**D7 — the three unpanelled PRs.** Panel before merge. Unchanged.

---

## Calendar

| when | what |
|---|---|
| **today** | A0: stop DL timers, pause the Fed settler, record clean-from stamps, read daemon envs |
| this week | panel + merge 2163, 2162, 2145; add the ET CI leg; split 2149 |
| next | foundation → 2164 → domain fixes with next-day probes → Track B → Track C |
| then | ratchet; the stamp/supersede PRs (D1); Track E motion 2 |
| then | Track D, only when both gates are met |
| 09-18 | Fed settler fires on real data, or stays paused |
| 10-31 | D6 waiver expires |

## What this plan still does not do

It does not fix the 506 sites; it makes them visible and stops the count growing. It does
not claim any current metric is right. It does not merge anything today. And it does not
resolve the 162 Festina rows, the three unexplained crypto-flag injections, or what the
equities "third behaviour" is — those are named as open, not absorbed into a policy.

## Review load

Twenty-eight PRs, seven legs each, every one. No PR merges on fewer. The operator's
instruction on 2026-09-09: the reviews are the point, not the cost. Two practical notes,
not shortcuts: the OpenAI leg hit its usage limit twice on 09-08 and returns after a
cooldown, so a round that comes back six-of-seven is re-run for the seventh rather than
adjudicated short; and yesterday's binding constraint was the CI runner queue, not the
panel, so pushes are paced to keep every shard under its 35-minute cap. Track F still
consolidates three PRs into one — because one incident deserves one record, not because
it saves two reviews. The consolidated PR gets its own full round.

## What "useful" would mean, and when it becomes measurable

The operator's framing on 2026-09-09: Sibyl has never been useful, and the plan should be
revised as far as it takes to change that. This section is the honest answer to that,
and it is narrower than the question.

**This plan makes the instruments honest. It does not make the models good.** Tracks A0
through D exist so that, for the first time, the question "does any of this have skill"
can be asked of a number that means what it says. Today it cannot: every published
metric — v7's 0.0474, the 0.0563 bar, the DL cohort's shadow Brier, Festina's shadow NAV,
the draw-series dispersion — was computed on a clock that disagrees with itself, against
labels that were sometimes wrong, by a measurement layer that reads absence as health.
Nobody knows whether anything here works, and that includes the operator.

**Track D is where "useful" first becomes a measurement.** A retrain on the corrected
basis, scored against corrected labels, from a clean-from timestamp, registered as a
fresh baseline. What that measurement shows decides everything after it, and the plan
does not pretend to know the answer. Three outcomes, and what each implies:

| Track D shows | what it means | what follows |
|---|---|---|
| a domain has skill on the corrected basis | the model is the asset; the harness around it was hiding that | build the live path for that domain only; everything else is harness until it earns its place |
| no domain has skill, but the measurement layer now says so honestly | the harness is the asset; the models were never it | point the harness at strategies that do not require prediction — the basis-harvest sleeve is already pre-registered and is the only sleeve here with a mechanical edge |
| Track D cannot be run cleanly | the clean-from gate is not met; something still writes corrupt rows | that is a finding, not a delay — name the writer and go back to A0 |

**What this plan will not do, by design:** propose the thing that makes Sibyl useful
before the first honest measurement exists. Every previous plan for this system did
that. ADR-005's flywheel, the DL cohort, the v8 levers, the RSI lane — each was built on
the assumption that the measurements underneath it were real, and each was later
re-labelled once they turned out not to be. The revision the operator is asking for is
the one that stops doing that: measure first, then decide what to build, and treat "we
cannot yet measure this" as an answer rather than a delay.

**The one commitment that survives every outcome:** the ledger, the time basis, the
settlement paths and the honesty states are worth building right regardless of what the
models turn out to be, because they are what would let a solo operator trust any number
this system produces. That is what Tracks A through E are.
