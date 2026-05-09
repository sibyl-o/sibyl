# `scripts/_archive/` — historic one-off + obsolete scripts

Scripts moved here have **zero references** anywhere in the active tree
(`src/`, `deploy/`, `configs/`, `docs/`, `tests/`, `.claude/`,
`.gmk-sync/`) and are not invoked by any systemd unit, CLI subcommand,
OpenClaw routine, or other script.

They're kept (rather than deleted) for two reasons:

  1. **Git history is searchable**: `git log --follow scripts/_archive/<name>`
     traces the script's introduction commit + any later edits, which
     is more useful than a hard delete when you're trying to remember
     "how did we do X back in March?"
  2. **Cheap to keep**: shell scripts are kilobytes; this dir won't
     bloat the repo.

## Convention for adding here

A script is eligible for archival when ALL of the following are true:

- No reference in any tracked file (`grep -rF <name> .` returns only
  the file itself)
- Last touched > 30 days ago, OR the introducing commit message
  explicitly described it as one-off (e.g., "one-off EV scanner",
  "operational fix")
- Either tagged for a deprecated model/feature, OR functionally
  superseded by a newer script (note the replacement in the move
  commit)

## Convention for removing from here

If you genuinely need to revive an archived script, just `git mv` it
back to `scripts/`. The git log follows the rename. Do not delete
files from `_archive/` — empty the directory only if it accumulates
genuine churn (>50 files), in which case prune the oldest in a
dedicated commit with rationale.

## Current contents (2026-05-09)

| Script | Reason | Last touch |
|---|---|---|
| `train_equities_v3.sh` | equities_v3 deprecated in registry; superseded by v7+ training scripts | 4 weeks ago |
| `nhl_ev_scan.py` | commit msg "feat(nhl): one-off EV scanner for Kalshi futures vs nhl_v1" — explicit one-off | 5 days ago |
| `openclaw_raise_turn_limit.sh` | commit msg "ops: bump per-turn caps 4×" — operational fix that's been in effect since | 11 days ago |
