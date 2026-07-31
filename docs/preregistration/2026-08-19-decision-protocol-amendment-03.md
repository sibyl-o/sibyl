# Amendment 03 to the 2026-08-19 Decision Protocol

**Date:** 2026-07-31
**Amends:** `docs/preregistration/2026-08-19-decision-protocol.md` (frozen 2026-07-09)
**Related:** amendments 01 and 02 (same day) both stand.
**Status:** filed BEFORE the look. No look has been run; no outcome observed.
**Subject:** the §4 kill path was inert; repairing it changes what the frozen
protocol computes, and the repair is recorded here whatever its direction.

---

## 1. What was wrong

`_load_kill_states` returned `{}` on every run, so **no sleeve could ever be
marked killed** and the §4 kill path could not fire. Four independent mismatches
between the writer of `kill_recommendations.json` and its reader, any one fatal:

| # | writer emitted | reader expected |
|---|---|---|
| 1 | top-level `verdicts` | top-level `strategies` |
| 2 | a **list** | a **dict** (`.items()`) |
| 3 | field `kill_recommended` | field `kill` / `recommend_kill` |
| 4 | the **bare manifest name** | the **stem** (`ocaml_{name}`) |

(4) is decisive: every active options arm is `runner="ocaml"`, so the two key
sets did not intersect at all — repairing 1–3 alone would have looked fixed and
still matched zero sleeves. A fail-soft `except` made the empty result
indistinguishable from a legitimate no-kills state, so nothing ever failed.

The §5 branch logic was correct and even tested (`test_killed_sleeve_never_
validates`). Only the **loading** was dead.

## 2. Why this is recorded even though the direction is unfavourable

With `killed` universally `False`, the protocol as executed differed from the
protocol as written, in the operator's favour on both branches:

- **VALIDATED was MORE reachable than intended.** §5 bars a killed sleeve from
  VALIDATED. With no sleeve ever killed, a sleeve that gave back **193.4% of its
  capital base** is currently eligible to be branded VALIDATED if it clears
  Gate 1 and Gate 2.
- **FALSIFIED was LESS reachable.** Killed sleeves stay in `blockers`, so the
  all-sleeves-falsified conjunction never completed and the verdict was biased
  toward CONTINUATION — "keep going".

**Why amendment 02's standing rule is not engaged — stated as an argument, not
asserted.** That rule governs a choice between **two defensible readings** of
the protocol's text. There is no second reading here. Nobody contends the
protocol intends `_load_kill_states` to return `{}` unconditionally; the text
says the kill path marks sleeves killed, and the implementation could not do it.
This is a **defect**, not an ambiguity, so the rule has nothing to arbitrate.

That distinction is the load-bearing one, and it is deliberately NOT "the repair
happens to be unfavourable, therefore the rule is satisfied". Direction is a
fact about this repair, not a licence: a calculation that is simply wrong is not
made acceptable by erring in the operator's disfavour, and amendment 02 does not
license an incorrect computation in either direction. Were the same defect to
favour the operator, the repair would be equally obligatory and equally
recordable.

Noting it explicitly because "the rule is not engaged" is itself a judgement,
and a judgement made by the interested party belongs in the record where it can
be contested — which is what this section is.

**That does not waive the record.** The obligation is to log a change to frozen
logic, not merely to resolve ambiguities unfavourably. A protocol whose
computation changes mid-campaign must say so, in writing, before the look — and
a future reader comparing an August artifact to a July one must be able to see
why the kill column stopped being uniformly empty. Direction determines whether
an amendment needs *justification*; it never determines whether it needs
*recording*.

## 3. The family is repaired as a family

The reader's Family A is **runner-agnostic** — 11 stems: 10 `ocaml_*` arms plus
the python `vrp_harvest_paper`. The writer evaluated kills for
`runner="ocaml"` only, and iterated the sleeves fed by the options trade log, so
`vrp_harvest_paper` was **structurally unkillable**: it appeared in no artifact
and could never be kill-falsified.

Per §5 a non-evaluable, non-killed sleeve **permanently blocks** the campaign
FALSIFIED branch. One arm could therefore hold the entire campaign in
CONTINUATION indefinitely, regardless of the other ten.

Repairing only the ocaml arms would have shipped a **half-working** kill path:
ten arms killable, one structurally not — an intra-family asymmetry that did not
previously exist. Uniformly-broken is at least uniform, and an asymmetry
introduced mid-campaign inside a family the look treats as one unit is a worse
state than the defect it replaces. So kill evaluation now covers **every active
options row, whatever its runner**.

**This widens WHO is evaluated, never WHAT they are evaluated against.** Each
row is still judged against its own pre-registered criteria. `vrp_harvest_paper`'s
manifest row declares a PSR floor and **no** `max_drawdown_pct`, and
`evaluate_kill` already skips a criterion a row does not declare — so that arm
remains subject to exactly the criterion its row pre-registered
("PSR < 0.2 after 60 daily obs"), and to no other. A test pins that a row
declaring no drawdown floor is never killed for drawdown.

**Documented staleness.** The python arm's return series is written at 22:30 UTC,
fifteen minutes after the options oneshot that now scores it, so that arm is
evaluated against a series one run old. Immaterial to the criterion — a
60-observation PSR window cannot be flipped by one day — and a kill
recommendation is observe-only regardless. Stated rather than hidden.

## 4. Kill recommendations remain OBSERVE-ONLY

Unchanged, and restated because this amendment makes the path live for the first
time: a tripped criterion is **recorded**, never actuated. Disabling a unit or
flipping a manifest row to `excluded` is the operator's move. §4's role for the
look is to mark a sleeve `killed` in the verdict table; nothing in this change
stops, starts, or resizes anything.

## 5. A stale artifact is refused, not read as "no kills"

An artifact written before this repair carries `verdicts` but no `strategies`,
so the reader's loop would not execute and a **real kill would read as no
kills** — the repaired bug returning through a stale file. Verified: an artifact
recording a 193.4%-of-base drawdown returned `{}`.

The reader now **refuses** such a file rather than compensating for it. The
artifact is regenerated daily by `sibyl-options-sleeves.timer`, so a pre-fix file
at look time means the pipeline is broken — and a broken pipeline must not be
read as "nothing to kill". An unanswerable question is not a negative answer.

## 6. What this does not change

Hypotheses, families and their frozen sizes, gate thresholds, the BH procedure,
the evaluability floor, the §5 branch rules, the no-slicing rule, and the look
date are all untouched. This amendment repairs an implementation that could not
execute the frozen protocol, records that the protocol's computed output will
therefore differ from what it would have produced before, and states the
direction of that difference.

---

*Filed 2026-07-31, before any 2026-08-19 look output existed. Operator sign-off
recorded same day.*
