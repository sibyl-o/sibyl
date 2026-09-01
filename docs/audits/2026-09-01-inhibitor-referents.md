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
citations` today and passes **vacuously**. `TestAgainstTheRealRepo` pins that
fact deliberately: it asserts the pass is empty, and reddens the day someone
adopts the grammar, so today's green is never mistaken for a verified one.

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
