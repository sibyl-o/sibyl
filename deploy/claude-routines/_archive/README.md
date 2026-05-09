# `deploy/claude-routines/_archive/` — orphaned/superseded routines

Routines moved here have **zero active schedulers** (not in `crontab.txt`,
not in `~/.config/systemd/user/`, not in `/etc/systemd/system/` on gmk)
AND no caller references in `src/`, `scripts/`, or other routines.

They're kept (rather than deleted) because:

1. The git history is searchable for "what did the cross-side digest do?"
2. They're tiny shell scripts — repo cost is negligible
3. Some routines are intentionally seasonal (only run at quarter-end,
   only when a market regime changes, etc.) — moving to `_archive/`
   while preserving them keeps the option open

## Eligibility

Move a routine here when ALL of:

- No grep ref to its filename in any active scheduler (cron, systemd-user,
  systemd-system) on gmk
- No caller in `src/`, `scripts/`, `deploy/`, or `.claude/`
- Last log entry > 5 days old (per `~/claude-routines/logs/`) — recent
  logs imply something IS still invoking it

## Reviving

Just `git mv deploy/claude-routines/_archive/<name>.sh deploy/claude-routines/`
and re-add to `crontab.txt` or write a systemd timer. Git history
follows the rename.

## Current contents (2026-05-09)

| Routine | Reason archived | Last run |
|---|---|---|
| `15-cross-side-digest.sh` | Daily mac→gmk lesson sync. Superseded by `14-daily-lessons-synthesis.sh` and `13-weekly-lessons-synthesis.sh`, both of which read the same lessons store. No scheduler exists for it. | 2026-05-04 (5 days before archival) |
