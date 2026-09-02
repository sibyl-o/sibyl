# Inhibitors that cite a referent — what is actually there

**Date:** 2026-09-01. Companion to `scripts/check_inhibitor_referents.py`.

## What prompted it

`.github/deselect-ttls.yaml` suppressed a test with "Tracked as F13 in
TODOS.md". Its checker validated the **date** and that a reason string was
non-empty, never that the pointer resolved. F13 pointed at a different,
already-shipped item, and the dangling reference survived **two** TTL expiries —
each time the cheapest compliant action was to bump the date, because the
deadline was the only thing under test.

## First, a correction

An earlier bare-regex pass over this repo reported "6 of 9 cited referents
dangling (F10, R1, R2, R5, L2, L4)". **That was wrong**, and the way it was
wrong is the design constraint for the checker:

- `R1`, `R2`, `R5`, `L2`, `L4` appear in **no** inhibitor reason. They were
  matched in surrounding context by a loose pattern.
- `F5`–`F8` in `tests/unit/domains/equities/test_quality_screen.py` are
  **Piotroski F-score components**, not tracking codes. A bare `\b[A-Z]\d+\b`
  scan reads domain vocabulary as citations.
- Worse than a false positive: that vocabulary `F8` **collides with a real
  unrelated `F8`** in TODOS.md, so a naive checker marks it *resolved* and
  vouches for a citation that was never made.

Hence the checker requires a **declared marker** (`todo:F13` / `TODOS:F13`). A
citation is something an author states, never something a regex infers.

## The measured inventory (AST over `reason=` on xfail/skip/skipif)

84 inhibitors carry an explicit reason. 16 mention a tracking-code-shaped token:

| token | sites | resolves? |
|---|---|---|
| `F8` | 10 | **No.** TODOS's only `F8` is `VS-5 … (panel F8)` — the verdict-shepherd adjudication. These xfails mean an NFL **CI minimal-seed** item. Same shape as F13: a citation that looks live and points elsewhere. |
| `F10` | 5 | **No.** Zero mentions in TODOS.md, open or done. |
| `F7` | 1 | **No.** Zero mentions. |
| `P1` | 1 | **Not an id.** `P1` is a priority label (`VS-10 (P1)`), not an item identifier. |

None of the 16 uses the declared marker, so the checker reports `0 declared
citations` today and passes **vacuously** on the resolution question.

Pinning only that would be worse than useless, and a panel review said so: a
test asserting "0 declared citations" asserts the NULL, so the one thing it
cannot detect is its own collector silently breaking — if the AST walk stops
finding inhibitors, the count stays 0 and the test stays green. The checker
therefore also **counts** code-shaped tokens that are *not* declared citations
(20 today) and the suite pins that too. The count is a fact about the text;
resolution is where inference lied. Verified by mutation: breaking the AST walk
reddens four tests, including that one.

Two further grammar defects the same review measured, now fixed: the first id
pattern (`[A-Z]{1,3}-?\d{1,3}`) understood **22 of 125** real ids and missed 11
whole prefix families (`PR-`, `NFLP-`, `PROD-`, `CON-OP-`, `AU-FOLLOWUP-`, …) —
a citation to one of those was invisible, neither resolved nor dangling. And the
BROKEN guard fired only at *zero* parsed ids, so a grammar understanding 40% of
the ledger sailed through and would have false-dangled the other 60%; it now
refuses below 30% coverage of the checkbox lines.

## What needs an operator decision

These 16 are real deferrals with real prose explanations; the prose is good and
the pointer is what rotted. For each family, either:

1. **File the item** and convert the reason to `todo:<id>` — appropriate where
   the deferral is genuine and ongoing (`F8`'s CI-seed coverage looks like this:
   ten tests are waiting on the same missing seed data), or
2. **Drop the citation**, keeping the prose reason — appropriate where the code
   no longer refers to anything anyone tracks (`F7`, and probably `P1`).

Deliberately not done here: filing TODOS items to make citations resolve is
exactly the "stub entry that satisfies the parser without fixing the cause"
failure the panel warned about, and `TODOS.md` is the operator's ledger.

## Scope note

The checker reads pytest inhibitors and `deselect-ttls.yaml`. Not covered:
`# noqa` / `# type: ignore` codes (these cite lint rules, not work items — a
survey found the sole tracking-style citation resolves), CI step names, and
`docs/wiring_backlog.md` / `docs_coverage_baseline.json` notes. Those are
membership baselines whose entries are paths, not referents.

## Round-2 correction: the index could not parse `F13`

A second panel review found the checker's own id grammar was the weakest part
of it. `_OPEN_ITEM` / `_DONE_ITEM` required the id **immediately after `**`**,
which none of this ledger's real shapes guarantee:

```
- [x] **[F13 / F14] CI flake hardening**    two ids, behind a bracket
- [ ] **[P2] NFLP-12** — …                  a priority tag first
- [x] ~~**GA-FU-1 …**~~                     struck through
- [x] ✓ #722 **AD-1 (P5) …**                prefixed
- [ ] **866-FU-1 …**                        leading digit
```

So **`F13` itself did not resolve** — the code this whole incident is named
after. A correct `todo:F13` citation would have exited 2 with *"does not exist
in TODOS.md (open or done) — fix the citation or file the item"*, when the item
exists, is DONE, and the right remedy is the opposite one: remove the inhibitor.
A false detection carrying the wrong instruction is worse than the vacuum it
replaced.

Fixed by scanning the leading **bold span** and taking *every* id in it (the
first version would have read `**[P2] NFLP-12**` as `P2`). Index coverage went
from **41.8% to 88%**, and the BROKEN floor is now anchored at half the measured
value (0.44) rather than the guessed 0.30 that 41.8% had sailed past — the same
"anchor the threshold to a measurement" discipline this repo applied to 0.139.

The other round-2 fix worth recording: the repo-wide test pinned
`undeclared_tokens > 10`, which would have fired exactly when this audit's
remediation SUCCEEDED — converting the 16 citations moves them from undeclared
to declared. Its cheapest fix would have been to leave bare tokens in place: the
bump-the-date incentive, rebuilt inside the checker written to kill it. It now
pins `declared + undeclared`, which is invariant under adoption and moves only
when the collector breaks.
