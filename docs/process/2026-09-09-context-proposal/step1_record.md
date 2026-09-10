# Step 1 record — CLAUDE.md cut (context proposal)

**PR:** #2168 (draft) · branch `claude/claudemd-cut-2026-09-09` · head `e4af8498f` (remote verified equal) · worktree `/Users/dro/rice/sibyl-claudemd`
**Operator authorization:** "do step 1 right now and also the 2-6. im not waiting its time to work" (2026-09-09 19:47 EDT)

## What shipped

| Commit | What |
|---|---|
| `fa3c76b3c` | `CLAUDE.md` 332 lines / 75 KB → 98 lines; Module Map → `docs/MODULE_MAP.md`; everything else → `docs/OPERATING_CONTEXT.md`; `.serena/memories/plans/` (33 files, 580 KB) → `_archive/plans/` + 7 reference fixes; `sync_stats --apply` |
| `279a097b9` | equities README documents `draw_series.py` (un-reds the Mac `audit_docs_coverage` gate, red since #2113); version-policy link → `OPERATING_CONTEXT.md` |
| `e4af8498f` | both moved files REBUILT mechanically from `origin/main` bytes after the verbatim check failed (below); deliberate edits re-applied + footer-listed; two dropped `CLAUDE.md` lines restored |

## Verification (quoted)

- Verbatim-move check — every non-trivial line of `git show origin/main:CLAUDE.md` (241) `grep -F`'d in the union of the three new files: **first pass 65 misses → final 5**, each a footer-listed deliberate edit (`db.py` row, System-tables pool line, doc-sync `CLAUDE.md` bullet, `plans/` pointer, "see the Module Map").
- `wc -l -c CLAUDE.md` → `99 9254`
- `scripts/sync_stats.py --check` → exit 0
- `scripts/serena_plan_cleanup.py` (dry-run) at the new path → `n_candidates: 30, errors: []`
- `just pre-push` → exit 0 (three runs: first died on a missing `fastapi` in the bare-worktree venv — env, not diff; second on the pre-existing `draw_series.py` red — fixed in `279a097b9`; third clean)
- `bash -n` on both edited machine-local hook files → OK

## The defect the check caught (belongs in the record, not glossed)

The first commit's moved files were transcribed from the **in-context** copy of `CLAUDE.md` (loaded at session start), not from `main`'s bytes. The two had drifted (`33.7K unit / 819 integration` vs `main`'s `33.2K / 839`; the Production-models line; the stats anchors). The commit message then claimed `main` was "stale at 500 / 1332 / 459K" — those were the in-context numbers; `main` had `498 / 1334 / 461K`. Cheaper-proxy substitution, inside the PR that implements the proposal against it. Caught by a 20-line mechanical check before any reviewer. Fix was header-range extraction from `origin/main`, not a second hand transcription.

## Machine-local change OUTSIDE the PR (operator: propagate)

`~/.claude/hooks/_archive_plan_lib.sh:46` (wired live in `~/.claude/settings.json` on `PostToolUse(ExitPlanMode)`) now prefers `.serena/memories/_archive/plans/` when it exists, legacy fallback otherwise. Without it the next plan exit would recreate the un-ignored folder. `archive-plan.sh:6` comment updated. **gmk verified 2026-09-10 05:20 EDT: no `~/.claude/hooks/` dir, `grep -c archive-plan ~/.claude/settings.json` → 0** — nothing on gmk writes to the legacy path, so there is nothing to propagate there. The Mac is the only machine with the hook. If `~/.claude/hooks/` is tracked in `raold/dotfiles`, commit the change there. The new `scripts/check_legacy_plans_dir.sh` (in `just pre-push`) is the loud backstop for any machine that gets the hook later.

## Known residuals

- `docs/MODULE_MAP.md`'s `deploy/` row is a second hand copy of a generated number (footer-declared); acceptable only until `scripts/gen_module_map.py` (PR `claude/enforcement-hooks-2026-09-09`) replaces the file.
- `docs/OPERATING_CONTEXT.md`'s Stats section is frozen at extraction; the live numbers are `CLAUDE.md`'s two generated anchors (footer says so).
- Panel review: pending at time of writing (payload scoped to `CLAUDE.md` + small diffs + the mechanical check; not the 38 KB byte-identical bodies).

## In flight (other lanes, same hour)

- `claude/enforcement-hooks-2026-09-09` — memory write-gate, compaction re-read, citation linter, action predicates, generated module map (agent).
- `claude/doctor-state-2026-09-09` — `sibyl doctor state` oracle + panel-prompt injection (agent).
- Steps 5 (telemetry) and 6 (WIP=1 autonomy) — not yet dispatched; two-agent cap.
