# Why three blockers stacked, and what actually prevents it

**Date:** 2026-09-01

On 2026-08-31 three independent blockers were live at once and self-hosted CI
reporting had stopped for an unknown period (hosted jobs still ran):

| | blocker | how it presented |
|---|---|---|
| 1 | `SHARP_BOUND_MEASURED` stale (#2024) | silent — found by reading, 3 days later |
| 2 | deselect TTL expired (#2050) | every PR red at UTC midnight |
| 3 | runner pool orphaned (#2057) | every job queued forever |

## The generalization I reached first was wrong

I proposed: *each was invisible to the check meant to catch it — the monitoring
vocabulary could not express the state.* Tested case by case, it fits **one**:

- **#1 — there was no check.** Nothing compared the recorded constant to what
  the code produced; that class of check did not exist until
  `scripts/rsi_a8_recompute.py` was written in response. You cannot be invisible
  to a check that does not exist. Absence and inexpressibility have different
  cures.
- **#2 — the check worked perfectly.** It fired on time, at midnight, exactly as
  designed. It was the *opposite* of invisible. What failed was that the signal
  had no owner, so the locally rational response was to bump the date — and the
  entry's own text records a previous bump for the same reason.
- **#3 — this one fits, and even it leaks.** systemd's state vocabulary cannot
  express "flapping" (a trajectory, not a state), and `sibyl doctor`'s units
  probe scopes itself to `prefixes=("sibyl-",)`, so `gh-runner-*` was outside it
  by construction. But `NRestarts` was sitting at 420–489 in the vocabulary the
  whole time, unsampled. The words existed; nobody read them.

## Two better generalizations, which agree

**Nothing monitored the joins.** Every failure lived in a disagreement between
two sources that were each individually fine:

| | source A | source B | joined by |
|---|---|---|---|
| 1 | the recorded constant | what the code computes | nothing |
| 2 | the calendar deadline | the tracker referent it names | nothing |
| 3 | host-side unit liveness | GitHub's runner list | nothing |

Nothing was *down*. Three things were **lying**, and a lie is only visible from
two sources at once. In #2 the referent had actually rotted: "Tracked as F13 in
TODOS.md" resolved to a different, already-shipped item — a dangling foreign key
that no check validates.

**Or equivalently: three incomplete control loops** — (1) no measurement, (2)
measurement with no owned actuator, (3) measurement in the wrong state space
*and* in the same failure domain as the thing measured.

## The stacking mechanism, which is the actual question

The three faults co-occurred. My first account of *why* was that detection
concentrated in CI and #3 took CI down — that #3 "removed the surface on which
#1 and #2 would have surfaced". That does not survive the case analysis above.
#1 had no check to hide: nothing was going to surface it on any runner. #2's
check, `check-deselect-ttl`, runs in the `workflow-lint` job on
`ubuntu-latest` (`.github/workflows/ci.yml`), so it kept running while the pool
was orphaned — it was red and visible throughout. Neither was hidden by #3.

What #3 did do is two things, both real:

- **It blinded every self-hosted check.** 18 of the 25 workflow jobs on this
  tree are `self-hosted` (counted with
  `git grep -c 'runs-on:' -- .github/workflows`), and that is the surface any
  future #1-class check — a recorded-vs-recomputed gate that needs repo state —
  would use. A prospective loss, not a retrospective one: it did not hide these
  faults, it removed the place the next one would show.
- **It correlated the alarms.** With every PR red or queued, one more red
  carried no information. That is the mechanism by which #2's perfectly-working
  check was ignored — not silence, but a signal indistinguishable from the
  background it was sitting in.

The one true failure-domain case is in the repo already:

```yaml
# .github/workflows/nightly.yml
runner-roll-call:
  runs-on: self-hosted          # <- the fleet health check runs ON the fleet
```

A roll-call that cannot run when the roll is empty reports nothing, exactly when
its report matters. The seven jobs on `ubuntu-latest` were the only ones still
speaking, and none of them was asking about the runners.

## What would have caught each, at the time

Deliberately not "add monitoring" — the repo has `sibyl doctor`, `sibyl audit`,
`measurement_health`, and an incident pipeline. Those missed these because they
are the wrong **class**, not because there is too little of them.

1. **#1 — a recorded-vs-recomputed check.** Any registered measurement that
   cannot be re-derived by a committed script, exiting nonzero on drift. This
   now exists for the bias bound (B7) and generalises to every recorded constant.
2. **#2 — referential integrity on inhibitors.** Any deadline that names a
   tracking item should fail when that referent does not resolve. The TTL
   checker validates the *date* and never the *pointer*, which is why a dangling
   reference survived two expiries. Also: surface bump-count, so a repeat bump
   cannot look like a first bump.
3. **#3 — one out-of-band probe.** A check that runs somewhere the fault cannot
   reach, comparing `gh api .../actions/runners → total_count` against the
   expected pool size. Cheap, and it fails loudly in exactly the case where
   every in-band check goes quiet.

## The rule worth keeping

**A monitor must not share a failure domain with what it monitors**, and
**anything that can silence a monitor is itself a monitored quantity**. The
roll-call is the counter-example to build against.

## See also

#2024 (stale constant), #2050 (TTL), #2057 (runners),
`docs/preregistration/2026-08-31-a8-registration-blockers.md` (B7 is the
generalisation of finding 1).
