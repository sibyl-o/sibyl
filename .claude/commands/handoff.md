Scaffold, list, or resume a session handoff in `.claude/handoff/`.

Usage: /handoff [init <title> | list | resume <date>/<slug> | close <date>/<slug>]

Formalizes the `.claude/handoff/` convention (today: ad-hoc dated dirs holding a
`.md` + a `.patch`). Use it to hand un-mergeable WIP to the next session WITHOUT
inlining cold detail into MEMORY.md (which is under token pressure — see the
offload convention: pointer + read-on-demand, never `@import`).

## init <title>

Create `.claude/handoff/<YYYY-MM-DD>/<slug>/` (slug = kebab-cased title) with:
- `summary.md` — what/why/state/next-steps + the branch and HEAD sha. Use today's
  date (check it — don't assume).
- `changes.patch` — `git diff` (and `git diff --staged`) of the current WIP, so
  the next session can `git apply` it cleanly.
Then add a ONE-LINE pointer to the relevant memory/MEMORY.md, not the full body.

## list

Show the handoff tree (date / slug / one-line summary / open|archived). Read the
first heading of each `summary.md`.

## resume <date>/<slug>

Read that handoff's `summary.md` into context. With a `changes.patch` present,
offer to `git apply` it onto the current worktree branch (review the diff first;
don't apply blind).

## close <date>/<slug>

Move the handoff dir under `.claude/handoff/_archive/` once its work landed.

## Notes

- This overlaps three existing surfaces — `.remember/`, Serena `handoff/_archive`
  memories, and the `remember` skill. Prefer this for **code WIP that needs a
  patch**; prefer `remember`/Serena for **narrative session state**. If you find
  yourself duplicating, consolidate rather than adding a fourth copy.
- Keep patches out of the main branch history — they live only under `.claude/handoff/`.
