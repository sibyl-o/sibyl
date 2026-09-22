# Session handoff — 2026-09-21/22

(The prior 2026-09-05/06 handoff was archived to `_archive/handoff_2026-09-05-06.md`
rather than deleted.)

## Where things stand

`main` = `7c8043c3f`, clean of tracked `_build` artifacts, root ignore rule in place.

**Merged this arc:** #2209, #2310, #2308, then #2211, #2307, #2210, #2311.
**Open, adjudicated through round 6–7, CI running:** #2212, #2303.
**Open, adjudicated through round 6:** #2305, #2306.

Each open PR's head already carries its round-N remediation; none is blocked on
anything but CI and a `PANEL-VERDICT` record naming the head that will merge.
That record's marker must be the **final non-blank line** of the comment.

## What the arc actually found (not process)

- **#2305** `AND NOT realized_value IS NULL` inverts the idempotency guard AND
  contains the substring the fragment check looks for — a daily backfill that
  overwrites hand-corrected values, silently, at exit 0.
- **#2306** crypto `between` brackets priced as P(S > midpoint): 49c quoted
  where 2c was true, on 98.8% of rows.
- **#2307** fail-open zeros from the tail-risk estimator reaching
  `CVaRGate.check()` — `max(0.0, nan)` is `0.0` in CPython.
- **#2212** SVI deploy gate failing OPEN on NaN (every comparison false in the
  negative form).
- **#2210/#2211** contract units in accounting (100-share option booking 100c,
  not 10,000c); option pricing limits.
- **#2303** Gauss-Laguerre property tests — a wrong-n hole, then four rounds of
  the guards themselves being unguarded.

## Process lessons that cost the most

1. **Sweep before you panel.** A 60-second local mutation sweep on one's own
   delta out-yielded a six-leg panel 3:0 at round 4. Rounds 1–3 found
   subject-matter defects; rounds 4–7 found test-structure defects.
2. **A guard that never fires on any test input has a free connective.**
   `&&` → `||` survived on the precondition written to reject an infinite
   bound, and survived together with `bound -> infinity`. Fix: extract the
   predicate and assert its TRUTH TABLE over the degenerate values.
3. **"A second reference tracks nothing" recurred SIX times**, including inside
   the fix for the fifth. Root cause: the rule was generalised one level too
   narrow — every fix collapsed a duplicated VALUE, while the sixth instance
   duplicated the PATH from assertion to subject (one binding, two reads).
   Second tell: the comment narrated the lesson while the code below violated
   it. Now recorded as an enumerable procedure, not a description.
4. **`git add -A` after a build put 594 dune artifacts on main** (#2211, removed
   by #2311). `git status --short | wc -l` showed 321 staged paths for a
   two-file edit, on screen, every time.
5. **CI "CANCELLED" = a 35-minute timeout**, not concurrency cancellation, and
   pushing many branches at once causes it (gmk's 16 cores are shared with the
   live fleet). This was ALREADY in WORKLOG for 2026-09-07/13 and was
   re-derived the hard way.

## THE VECTOR for the next arc (operator goal: v1.1 + RSI working)

ADR-021: the settlement → anomaly → tournament → shadow loop earns $0 because
BOTH the actuation and measurement halves are incomplete. That sets the order.

**Premise to verify first:** ADR-031's 09-17 finding was ~500 units and 34k
tests with ZERO assertions that a prediction matches what the venue settled. If
still true, the "measurement harness" measures internal consistency, not
reality — and **an RSI loop with an untrustworthy fitness function is worse than
no RSI loop**, because it optimises confidently toward the wrong thing and every
improvement it reports is real-looking and unfalsifiable.

Dependency order:

1. **Make ONE prediction scoreable end-to-end.** Known blocker: `predicted_prob`
   means P(YES) in some domains and P(bet side) in others, unrecorded per row,
   so `realized_value` cannot be compared against it. Proof: one domain with a
   Brier score you would defend.
2. **Give that score a reality-contact assertion** — not "probabilities sum to
   1" (normalisation, not event identity) but "the event we priced is the event
   the venue settled".
3. **Then point RSI at it.** A9 = #2093 only (operator 09-05). The recorded next
   step is SCIENTIFIC — amend the composition criterion — expressed against the
   fitness function from (1)+(2). Not a restart.
4. **Actuation in parallel, not first.** v1.1 gates were blocked on production
   fills, not calendar ("163 fills ever, 9/11 arms never traded"). More fills
   without (1) only generate more unscoreable rows.

A read-only audit agent was dispatched 2026-09-22 to ground each link with
measured evidence: realized_value coverage per domain, whether `predicted_prob`
semantics are recorded anywhere, whether any reality-contact assertion exists,
fill counts, #2093's real state, and the v1.1 gate list. **Its findings
supersede the snapshot numbers above.**

## Not done in this /sync (deferred — operator near quota)

Layers 1 (stats), 2 (CLAUDE.md), 7 (KEY_CLASSES), 8 (READMEs), 9 (project.yml)
and 10 (file org / `.claude` tooling drift) were NOT run. Only the memory-write
layers — Serena, MEMORY.md, SESSION_LOG, WORKLOG — were completed. Treat any
stat line in CLAUDE.md/README as unverified since 2026-09-12.
