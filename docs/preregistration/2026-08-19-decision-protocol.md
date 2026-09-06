# Pre-registered Decision Protocol — Wave-3 Campaign · First Decision Look 2026-08-19

**Status: LOCKED at the merge of the PR that introduced this file** (the squash
commit hash on `main` is the lock stamp; `git log --follow` on this path is the
audit trail). After the lock, this document may change **only** via dated,
forward-only amendments appended to §9 — each an ordinary panel-reviewed PR
that never edits §§1–8.

**Authority:** operationalizes the ADR-023 §2 falsification bar — *"a
statistically-significant paired excess over the 1/N control, with a DSR that
survives the global n_trials penalty, for at least one fast domain — anything
less is not a learning flywheel."* Panel-ruled 2026-07-09 (6-leg design
consult, unanimous on the five design questions; a 6-leg adversarial review of
this document closed its evaluability and tail-direction gaps before lock).
ADR-023 §3-D3 named the campaign-wide FDR budget an open question; §2 of this
document closes it.

**Why this exists:** the 12 pre-registered sleeves began accruing net-of-cost
daily returns on 2026-07-09. Every analysis rule that could move a verdict is
fixed HERE, before the data can argue back. Goalposts do not move under
pressure; they move only in §9, dated, forward-only, and reviewed.

---

## §1 Scope and campaign clock

- **Campaign:** the wave-3 sleeve campaign — 12 pre-registered strategy
  sleeves (`configs/strategy_manifest.toml`, #1223): 11 options-family members
  (10 OCaml arms + `vrp_harvest_paper`) + 1 futures member
  (`futures_tsmom_mop`). Seeded 2026-07-08; first daily returns 2026-07-09.
- **Scored series:** the net-of-cost sleeve NAV/returns produced by the frozen
  booking layer (#1224/#1225: per-side cost debit is the sole spread model;
  NBBO-mid booking for quoted single-leg lines). The booking layer — meaning
  *how fills, marks, and costs are computed into the NAV series* — MUST NOT
  change during the campaign except via §6's preset-amendment mechanism; any
  other booking change ends the campaign and requires a new pre-registration.
  Stopping a sleeve's unit, or flipping its manifest row to `excluded`
  (kill-path execution), is NOT a booking change: it stops accrual forward and
  recomputes nothing.
- **Publication floor:** entries below `min_observations = 30` are recorded,
  never published (ADR-023 invariant 5). At the 2026-08-19 look the sleeves
  will have ~30 observations — the floor lifts essentially AT the look.
- **Look cutoff:** a look dated `D` includes all daily returns produced by the
  sweeps through `D` 22:30 UTC; the look artifact is generated after that
  accrual completes and persists the full evaluation table.

## §2 Decision-look discipline (campaign-wide FDR budget)

- **Decision looks:** `2026-08-19`, `2026-09-19`, then the 19th of each month
  (next business day when the 19th is not one), until the campaign is closed
  by an amendment.
- **Daily sweeps are monitoring-only.** The nightly artifacts
  (`paired_vs_control.json` incl. its `bh_significant` flags,
  `pbo_scoreboard.json`, `kill_recommendations.json`, PSR/DSR series points)
  carry **no decision authority**. No capital action, no sleeve status change,
  no documentation claim may cite a non-look artifact. Rationale: the same ~11
  hypotheses re-tested daily on nested data makes "first day a flag crosses
  BH" a textbook optional-stopping harvest.
  **Exception — safety kills are never delayed:** an ADR-023 §3-D4 kill trip
  executes on its own clock (operator-executed per ADR-005) regardless of the
  look schedule; the look merely *incorporates* it (§4).
- **FDR at a look:** Benjamini–Hochberg at **q = 0.10**, applied
  **separately per family AND per test direction** (§4: the validation
  direction and the falsification direction are distinct one-sided tests and
  are never pooled into one BH family — pooling a sleeve's two complementary
  p-values is incoherent). The BH family size `m` is the FROZEN membership
  count (§3), never the count of evaluable entries: a non-evaluable member
  (§4) enters the procedure with p = 1.0. This can only make the correction
  more conservative.
- **Across-look inflation is accepted and disclosed:** each look is corrected
  per-family-per-direction, not across looks. Protection against
  look-shopping is the bounded, pre-registered look schedule itself plus the
  DSR trials penalty. If interim (between-look) declarations are ever wanted,
  the only path is a §9 amendment pre-registering a group-sequential boundary
  (O'Brien–Fleming style) BEFORE the data it would apply to;
  K-consecutive-runs heuristics are rejected.

## §3 Families and tests at each look

All paired tests use the existing machinery, unchanged:
`monitoring/scoreboard_pairs.strategy_paired_daily` — paired daily returns on
shared dates, circular block bootstrap (`block = max(3, round(n^(1/3)))`).
Tail conventions (matching the shipped implementation):
- **validation p** = fraction of bootstrap mean-deltas **≤ 0** (small when
  the sleeve's excess over the comparator is robustly positive);
- **falsification p** = fraction of bootstrap mean-deltas **≥ 0** (small when
  the excess is robustly negative).

**`control_1n` (definition):** the equal-weight mean of the 11 options
sleeves' daily net-of-cost returns on shared dates, as computed by
`scripts/write_options_sleeve_returns.compute_control_1n` — membership frozen
at the 11 campaign members. RESERVED name: never a sleeve, never a trial,
never inside its own mean. If `control_1n` is degenerate (zero variance) at a
look, each paired test degrades gracefully to a one-sample test of the
sleeve's returns vs zero; the look artifact discloses this.

**Family A — fast-domain options (m = 11).** Each options sleeve vs
`control_1n`. BH q = 0.10 per direction within the family. Family A is the
ONLY family that can trigger VALIDATED.

**Family B — benchmarks (m = 3, informational).**
1. `ocaml_vrp_harvest` vs `benchmark_putwrite` (realized-step series),
2. `vrp_harvest_paper` vs `benchmark_putwrite`,
3. `futures_tsmom_mop` vs `futures_paper_book:sim` — quoting its manifest row
   verbatim: benchmark = "futures_paper_book:sim (vanilla 252d TSMOM PSR
   series, same window)". No 1/N control exists for the futures singleton
   (an equal-weight mean of one member is the member itself), hence the
   benchmark comparison.
   Fallback: if this comparison is not wired by 2026-08-19, `futures_tsmom_mop`
   is diagnostic-only at look 1 and Family B is m = 2 for that look; it joins
   at 2026-09-19 (m = 3 from then).

**Futures is declared NOT a fast domain** for the ADR-023 bar (weekly-cadence
signals). Family B results are reported in full and contribute to learning,
but cannot trigger VALIDATED.

**Frozen for look 1:** options family `m = 11`; benchmarks `m = 3` (or 2
under the futures fallback above); global `strategy_trials = 12`. DSR at any
look uses the `strategy_trials` count **as of that look date** — a
registration after look 1 (e.g. §7's `ratio_spread`) raises the count for
subsequent looks; it is never applied retroactively.

**No slicing.** No post-hoc sub-periods, no subset selection, no
per-instrument re-cuts at a look.

## §4 Evaluability, gates, and falsification (per sleeve, at a look)

**Evaluability.** A sleeve is **evaluable** at a look iff (i) it has ≥ 30
paired observations on shared dates with its comparator, and (ii) its paired
excess series has nonzero variance (a zero-trade / flat-NAV sleeve is not
evaluable). A non-evaluable sleeve: keeps its frozen family slot (m never
shrinks), enters both BH procedures with p = 1.0, has DSR/PSR reported as
`degenerate/NA`, **cannot** pass any gate, and **cannot** be statistically
falsified — it can be falsified only via the kill path below. A sleeve that
is non-evaluable at two consecutive looks is flagged in the look artifact for
mandatory operator review (a §9 amendment must then either grant it a dated
runway or move it to the kill path — it may not squat in the family
indefinitely).

**Gate 1 — paired excess:** evaluable AND validation-direction BH-adjusted
p **< 0.10** within Family A (m = 11).

**Gate 2 — deflated significance:** **DSR ≥ 0.95**, computed on the sleeve's
OWN daily net-of-cost returns (not the excess series; the relative question
is Gate 1's job) by `research/strategy_tournament.global_deflated_sharpe` —
a PSR-style probability (0.5 = coin-flip) evaluated against the
expected-maximum null Sharpe implied by the global `strategy_trials` counter
(Bailey–López de Prado convention; NOT "PSR divided by trials").

**Reachability, stated plainly:** at n ≈ 30 with 12 trials, Gate 2 is
expected to be mathematically out of reach for realistic effect sizes —
**VALIDATED is intentionally near-impossible at look 1.** Look 1 operates as
a falsification screen and data-quality checkpoint by construction; this is
declared here so nobody can later argue the gate was "miscalibrated" and
lower it mid-campaign. PSR (family-deflated) is a reported diagnostic, never
a gate, for the same reason.

**Falsification criterion (affirmative evidence of harm — low power alone can
never falsify).** A sleeve is falsified at a look iff:
- **(statistical path)** it is evaluable AND its falsification-direction
  BH-adjusted p **< 0.10** within Family A (m = 11, separate BH run); OR
- **(kill path)** its typed manifest kill criteria
  (`trading/sleeves/kill_criteria.evaluate_kill` — deterministic, machine-
  evaluated) tripped and the operator executed the disable per ADR-005.
  "Operator-confirmed" means execution of the deterministic trip, not
  discretionary classification: an operator may not falsify a sleeve whose
  criteria did not trip, nor un-falsify one whose trip was executed. A
  pre-look-killed sleeve keeps its family slot; its observed series through
  the kill date (shared dates only, never forward-padded) is used for all
  statistics, and it counts as falsified via this path.

## §5 Outcome branches at a look

**Pre-declared expectation for 2026-08-19: CONTINUATION.** See §4
reachability. 2026-09-19 (n ≈ 60) is the first serious power look, at which
Diebold–Mariano tests with HAC standard errors become available and may be
added as a diagnostic layer via a §9 amendment locked before that look.

**VALIDATED** — ≥ 1 Family-A sleeve passes Gate 1 AND Gate 2.
- The passing sleeve(s) are annotated `validated: <look date>` in the
  manifest (ordinary PR citing this protocol).
- ADR-021/023's flywheel framing may be updated to cite the specific
  sleeve(s) and look — and nothing broader.
- **No capital scaling.** ADR-005 asymmetry holds. Any scaling decision
  happens no earlier than the 2026-09-19 look, requires explicit operator
  sign-off, and its rule must be pre-registered by §9 amendment before that
  look.

**FALSIFIED** — EVERY Family-A sleeve individually meets the §4 falsification
criterion (statistical path or kill path). Non-evaluable sleeves that have
not been kill-path falsified block this branch (the verdict is then
CONTINUATION, with the §4 two-look review obligation as the anti-squatting
backstop).
- The look emits the verdict artifact; the operator (never the machine, per
  ADR-005) executes within 5 business days: flip falsified rows to
  `excluded` with reasons, stop their `sibyl-strat@` units, file a
  post-mortem.
- The flywheel claim in ADR-021/023 references is demoted to "not supported
  at wave-3 (<look date>)".
- `strategy_trials` is never decremented — trials are counted, not
  un-counted. Family B continues informationally.

**CONTINUATION** — everything else (the expected branch). Sub-branches are
pre-declared so none can be re-narrated later:

| | Gate 1 (BH p<0.10) | Gate 2 (DSR≥0.95) | Handling |
|---|---|---|---|
| C-a | pass | fail | Continue. Real excess vs control that does not yet survive the trials penalty — expected shape of an early true effect. No claim. |
| C-b | fail | pass | Continue. Absolute performance without relative excess over 1/N — not flywheel evidence. No claim. |
| C-c | fail | fail | Continue (unless falsified per §4). |
| C-d | non-evaluable | — | Continue; two consecutive non-evaluable looks trigger the §4 review obligation. |

All CONTINUATION sleeves keep accruing unchanged to the next look. The look's
full table (raw p both directions, BH-adjusted p both directions, DSR,
PSR-diagnostic, n, evaluability) is persisted so the next look can be
compared against a fixed record.

## §6 Cost-model presets (fill-simulator calibration)

- **Presets are frozen as scored** for this campaign: `spy_option` 1.5%
  half-spread per side; `us_equity` 1 bp per side (manifest, #1224).
- A **measure-only calibration harness** (built during days 2–8, then running
  **continuously** on a weekly cadence for the life of the campaign; no
  effect on scoring) accumulates observed half-spread
  `= (ask − bid) / 2 / mid` from the placement-time NBBO captured on every
  trade-log line since #1224, and emits a weekly per-instrument-class report:
  median observed half-spread, bootstrap 95% CI, and the ratio
  observed/preset.
- **Materiality trigger (per instrument class, pre-declared):** that class's
  observed median half-spread outside **[0.75×, 1.25×]** of its preset on
  **two consecutive weekly reports**. Any single class triggering suffices.
- **Amendment mechanics (pre-authorized by this protocol):** a triggered
  class's preset is amended at the **next decision look** to the median
  observed half-spread over the two triggering weekly windows. The amendment
  is recorded as a §9 entry for the audit trail but does not require
  re-litigation — this paragraph is its authorization. It applies
  **forward-only** from the day after the look; the historical NAV series is
  **never recomputed**; post-cutover trade-log lines carry a `cost_regime`
  tag. The observed-cost numbers remain a diagnostic; there is no dual-booked
  parallel scored series.

## §7 Family-membership freeze

- The per-leg fill schema (optional per-leg filled quantities on trade-log
  lines; ledger books per-leg when present) is a **booking-correctness fix**
  and may ship at any time — it is additive and changes no existing sleeve's
  booking.
- **`ratio_spread` seeds no earlier than 2026-08-20** (the day after the
  first look), via the standard registration path: its own start date,
  `strategy_trials` 12 → 13 at registration, options family `m` 11 → 12 from
  its date forward. Its first look of *membership* is 2026-09-19, at which it
  is expected to be below the 30-observation floor (~21 trading days) and
  therefore non-evaluable; its first *evaluable* look is expected to be
  2026-10-19. No other sleeve may be added or removed before the first look.

## §8 Data-quality precondition

The first-cycle launch-guard evidence (2026-07-09: oneshot unit results,
per-sleeve returns rows, `control_1n` row, artifact freshness, PSR/DSR series
rows) is recorded in the ops log. A material data-quality defect discovered
in the accrued series before a look (e.g. a booking bug, a torn checkpoint)
is handled per ADR-023 invariant 3 — fix forward, never rewrite; if the
defect invalidates the accrued window, the LOOK DATE moves by §9 amendment
rather than the data moving.

## §9 Amendments (append-only)

Each amendment is a dated entry added below by a panel-reviewed PR and must
state: (a) effective date and forward-only cutover, (b) exact scope of
change, (c) the §-references it modifies for future looks (never
retroactively), (d) the panel-review record, and (e) confirmation that no
historical data or previously persisted look table is rewritten.

### 2026-07-13 — Crypto scalar-bracket Σp partition-validity firewall

Pre-declares a data-quality gate on the crypto RPS families
(`crypto_paired_comparison_ledger`, wired into the mandatory `live_confirmation`
gate). This is a §9-only amendment; §§1–8 are unchanged.

**What the gate is.** A crypto event is scored by a per-event Ranked Probability
Score over a mutually-exclusive scalar-bracket *partition*: the per-bracket YES
probabilities of one settled event must sum to 1 (exactly one bracket settles
YES). Two pre-registered rules:

- **Grouping** — partitions are formed per `(event_ticker, model_id,
  model_version)`, never across models. A crypto event carries legs from
  production directional/ensemble AND the ADR-023 shadow forecaster; summing
  across identities is not a partition.
- **Σp firewall** — `PARTITION_SUM_TOL = 0.01`
  (`scoreboard_metrics.partition_sum_coherent`). A partition with `|Σp − 1| >
  0.01` (or a non-finite / non-positive sum, or `< 2` brackets) is **DROPPED**,
  never scored and **never renormalized** — scoring it would let
  `ranked_probability_score`'s internal `p / total` fabricate a distribution the
  model never emitted (an ADR-021 honest-or-empty violation). A sibling of the
  existing `n_yes != 1` completeness gate.

**Observability.** In the rolled-up scoreboard the drop is tallied in
`health['n_uncalibrated_events']`. In the paired `live_confirmation` path a
dropped partition simply un-pairs the event (intersection pairing): a one-sided
drop folds into `n_dropped_universe_mismatch`, a both-sided drop leaves the event
outside the pairing universe — the paired path has no dedicated uncalibrated
counter, so the pre-declared coverage figure below (not a gate-time tally) is the
audit anchor for the attrition.

**Pre-declared coverage consequence (declared before the look, not discovered
after).** As of 2026-07-13 the crypto model emits per-bracket probabilities
independently and does not normalize the partition: of 720 settled scoreable
partitions only ~11 pass the ε=0.01 firewall (~56 at 0.05, ~287 at 0.10). The
looser `[0.80, 1.25]` band of the observe-only `measurement_health` coherence
chip is a SEPARATE, coarser tripwire (it catches gross Σp≈2–800 model-mixing /
re-emission bloat, not ε-level un-normalization) and is NOT the scoreability
gate — a partition can read amber on that chip yet be dropped here. Until the
model-side partition-normalization + tail-calibration fix lands (tracked
separately, out of scope here), the crypto RPS family will be **under-powered or
empty** at the first look and is reported INSUFFICIENT rather than scored on
rescaled inputs. This bounds which families are evaluable; it does NOT move the
look date (§8).

(a) **Effective** 2026-07-13, forward-only, every look from 2026-08-19 onward.
(b) **Scope** the grouping + firewall + coverage declaration above. (c)
**Modifies** nothing in §§1–8 — it adds a §9 evaluability gate to the crypto RPS
families and leans on §8's fix-forward discipline; no change to any §1–§7 test or
threshold. (d) **Panel review** two `panel_consult` rounds (2026-07-13) confirmed
drop-not-renormalize as the honest handling (measurement-side renormalization
would fabricate a forecast the model never emitted), plus a 5-lens +
adversarial-verify diff review; the implementing PR carries both. (e) **No
historical rewrite** the firewall changes which future partitions are scored; no
persisted look table or accrued series row is altered.

### 2026-07-14 — Crypto scalar-bracket full-ladder recording (P1b coverage completion)

Closes the recording-completeness gap the 2026-07-13 amendment pre-declared
("until the model-side … fix lands"). The model half (P1a, PR #1346 + #1348)
already emits a coherent partition telescoping to Σ≈1 over the FULL ladder
(p_above source revised 2026-07-14 by #1352: `lognormal_p_above`, monotone and
strike-sensitive by construction, after live rows proved the original XGB
boundary sweep flat → coherent-sum but degenerate; this amendment is
p_above-source-agnostic — it records whatever partition the model emits) — but
the daemon persisted only the ~8 traded near-money brackets of an up-to-~188
bracket event, so the RECORDED partition summed to Σp<1 and was firewall-dropped
(the ~11/720 attrition declared above). This is a §9-only amendment; §§1–8 are
unchanged.

**What changes.** From the effective date the daemon's recording moves to a
single writer: an end-of-cycle pass records EVERY bracket of each event scored
that cycle — for BOTH the production identity and the ADR-023 shadow identity —
from each model's own warm coherent partition, at ONE shared snapshot (a single
`predicted_at` across both identities' rows, so a time-window predicate can
never bisect a partition). Mid-loop per-contract crypto recording is suppressed
(single-writer ⇒ a mixed-snapshot partition is structurally impossible). Each
row is quantity=0 with `record_only = TRUE` (migration 054): these are genuine
model forecasts the model emitted at the decision snapshot — recording completes
the persistence of an already-computed partition; it fabricates nothing. Crypto
paper remains observe-only ($0 live).

**Settlement is unchanged** (position-independent; reads Kalshi's authoritative
per-contract result). Full-ladder recording is what makes its `n_yes == 1`
completeness gate attainable — the realized YES bracket is now guaranteed to be
among the recorded brackets, closing the 0-YES skip class.

**Go/no-go verified before build (2026-07-14, live Kalshi).** Across 8 settled
events, every bracket of the full ladder (188/188 BTC, 75/75 ETH) is
exchange-listed and finalizes to a definitive yes/no — including never-traded
zero-volume far-OTM brackets — with exactly one YES per event. The settlement
resolver's 188-GET burst transiently rate-limits (4/188 None on one probe,
cleared by a throttled retry), so the resolver gained bounded retry/backoff + a
throttle; the strict `any(None)` do-not-guess gate is unchanged.

**Companion plumbing (evaluability inputs only, no §1–8 effect):** resolver
retry/backoff/throttle; the domain open-forecast fetch is cursor-paginated (the
prior 500-row cap would silently truncate 188 × N_events × 2 identities and
strand brackets unsettled).

**Pre-declared coverage expectation (before the data).** For post-cutover
partitions, from ~11/720 toward near-full coverage of events whose complete
Kalshi-listed ladder finalizes — this supersedes, forward-only, the 2026-07-13
"under-powered or empty" declaration for partitions recorded after the cutover;
pre-cutover partitions remain under that declaration. Residual expected drops:
events partially settled under the pre-cutover ~8-bracket regime (written off —
the fail-closed per-identity settled-bracket guard means they can never be
completed in place), events a transient resolver failure delays past the 14-day
re-poll window, and any genuinely incomplete exchange ladder. The ε=0.01
firewall tolerance is NOT tuned by this amendment.

(a) **Effective** on the implementing PR's merge date (2026-07-14+),
forward-only, every look from 2026-08-19 onward; no backfill of pre-cutover
events. (b) **Scope** the single-writer full-ladder recording (both identities,
one shared snapshot, `record_only` rows), the resolver + pagination plumbing,
and the coverage re-declaration above. (c) **Modifies** nothing in §§1–8 — it
raises which crypto partitions are scoreable (an evaluability input under §8's
fix-forward discipline); no §1–§7 test or threshold changes. (d) **Panel
review** a 5-subsystem understand workflow + adversarial critique of three
designs, a 6-leg `panel_consult` on the converged design (unanimous:
scored-events-only exact-context; force-computing untraded events would
fabricate forecasts), the live go/no-go verification, an opus source-verified
keystone review (five named risks all confirmed against source), and a 5-leg
`panel_review` of the keystone diff; the implementing PR carries the record.
(e) **No historical rewrite** — only post-cutover partitions gain rows; no
persisted look table or accrued series row is altered.

### 2026-08-16 — Family-A successor campaign (Wave 3b), forward-only

Family A as constituted 2026-07-09 is **non-evaluable by its own construction**
and cannot become evaluable. `control_1n` is a date-INTERSECTION across all
eleven members (`scripts/write_options_sleeve_returns.py::compute_control_1n`);
`ocaml_butterfly`'s NAV crossed zero on 2026-07-16 and
`returns_writer.write_returns_jsonl` correctly refuses to divide by a
non-positive base, so the member emits nothing and the intersection has been
frozen at **6 rows** against §4's 30-row floor ever since. Root cause is a
measurement-base vs sizing mismatch (the dx engine sized against the shared
~$100k account, not the $10k manifest base) compounded by risk limits that
never bound (`max_position_pct = 8.0` read as 800% of equity; #1859, fixed by
#1863). Evidence: `docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`.

This amendment does **not** rule on the 2026-08-19 look, which proceeds under
the frozen protocol and is expected to read CONTINUATION / C-d (§5) — every
non-kill-path sleeve is non-evaluable, which §5 states explicitly blocks the
FALSIFIED branch. It **adds** a successor campaign that accrues in parallel, so
the 30-observation-day clock is not held hostage to a look whose verdict cannot
change Family A's evaluability.

**Successor design — the two defects that voided Wave 3, both closed:**

1. **Isolated measurement base.** Each successor sleeve sizes against a base
   that its own exposure cannot exceed, so NAV cannot go non-positive and the
   return series cannot become undefined. A sleeve whose NAV would cross zero
   is withheld and flagged, never silently frozen.
2. **A control that one dead member cannot freeze.** The successor control is
   computed over the members evaluable ON EACH DATE, with the per-date member
   count recorded alongside it, rather than over the intersection of all
   members. A dead member removes itself from later dates instead of removing
   every date from everyone. The Wave-3 intersection semantics are NOT
   retroactively changed — they were correct for what they measured, and
   nothing in Wave 3's accrued series is touched.

Additionally, the producer-liveness attestation (#1858/#1861) and the
restart-aware degenerate-output check (#1864) are preconditions of the
successor's launch: Wave 3 froze for fifteen days without any control
reporting it, and a campaign that cannot detect its own producer dying is not
one whose accrual can be trusted.

(a) **Effective** on the implementing PR's merge date, **forward-only**. The
successor's clock starts at its first recorded observation date; no
back-dating, no pre-accrual, no import of Wave-3 rows.
(b) **Scope** a NEW family (Wave 3b) with its own membership, its own
`control` construction as above, and its own accrual clock. Wave 3's family,
members, m = 11, gates, thresholds, look dates and accrued series are
**unchanged**.
(c) **Modifies** nothing in §§1–8 for Wave 3. §7's family-membership freeze
binds Wave 3's family and is not relaxed here; this creates a separate family
rather than adding to or removing from the frozen one. Wave 3b's own first look
date, family membership and evaluability floor are pre-registered by a
subsequent §9 amendment BEFORE its first observation — this entry authorizes
the campaign's construction, not its verdicts.
(d) **Panel review** to be recorded by the implementing PR (7-leg
`panel_review` per standing practice). The design above follows a 7-leg
`panel_consult` (2026-08-16) that unanimously ranked starting the successor
clock above every other available work, and a protocol re-reading that
corrected the record: the "§8 termination path" assumed by
`docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md:58` and by
`docs/ROADMAP.md` **does not exist** — §8 provides only fix-forward and a
§9-moved look date, and §5 defines exactly three outcome branches, none of
them termination.
(e) **No historical rewrite.** No Wave-3 series row, persisted look table,
manifest row or booking convention is altered by this amendment. Wave 3
continues to accrue and to be looked at on its frozen dates.

### 2026-09-02 — Wave-3b registration (§9 amendment #2)

The subsequent entry amendment #1(c) required. Full text, decision history
(including two retracted analyses and three operator resolutions) and freeze
mechanics: `docs/preregistration/2026-09-02-wave3b-registration-amendment-2.md`
— that document's sha256 is pinned in
`src/sibyl/trading/sleeves/campaign.py::WAVE_3B` and re-verified by test and by
the weekly accrual health check, so the filed record, not file presence, is
what every selector keys on.

(a) **Effective** on the implementing PR's merge date, forward-only. The
confirmatory clock starts at the first member observation dated on/after the
effective date; earlier rows are calibration/liveness records, never
importable. (b) **Scope**: registers Wave 3b. Membership frozen at
`spy_put_credit_spread` (gate met 2026-09-01: 11 consecutive green sessions, 2
verified fills, `evaluate_registration.may_register=True`); control = the
EXTERNAL `benchmark_putwrite_v2` — superseding, for Wave 3b only, amendment
#1(b)'s internal-mean construction (the filed doc's §2.1: at N=1 the internal
control is non-computable, at every N it is ranking-only); confirmatory unit =
complete benchmark-realization windows (never days), evaluability floor K = 6,
exact one-sided sign-flip test; **first look = the first date on which K ≥ 6
complete post-cutover windows exist** — an event-derived rule computed weekly
by `scripts/check_accrual_health.py`, whose first qualifying run LATCHES the
announcement date, the chronologically first K windows and the input hashes
(exclusive-create, never rewritten) so the operator's ONE look evaluates that
frozen set and waiting cannot grow the sample; executed only by the operator; frozen
parameters `MIN_CREDIT_RATIO = 0.10` on executable credit (retiring
`MIN_CREDIT_CENTS = 60`; the streak accrued under the old floor carries over —
it measured liveness, not the floor), `SPREAD_WIDTH_DOLLARS = 5`,
`AGGREGATE_OPEN_RISK_CAP_PCT = 0.10`. (c) **Modifies** nothing in §§1–8 for
Wave 3; for Wave 3b it discharges amendment #1(c)'s registration requirement.
(d) **Panel review**: 7-leg `panel_review` recorded on the implementing PR per
standing practice; the decision-level panels of 2026-08-18/19 are recorded in
the filed doc's Decisions 1/1b/2. (e) **No historical rewrite**: no Wave-3
series row, persisted look table, manifest row or booking convention is
altered; the member's pre-effective rows stay on disk as calibration records.
