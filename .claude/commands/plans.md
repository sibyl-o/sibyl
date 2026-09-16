List recent Sibyl plan history from `.serena/memories/_archive/plans/` (the legacy pre-SDD plan archive — moved under Serena's ignored `_archive/` pattern 2026-09-09 so it is never auto-loaded; live implementation plans are `docs/superpowers/plans/`).

Usage:
- `/plans` — show last 5 plans (date + slug + title)
- `/plans --n 10` — show last 10
- `/plans --body <slug>` — print full body of one plan into context
- `/plans --index` — raw tail of `_index.md`

Plans are auto-archived by the global hook `~/.claude/hooks/archive-plan.sh`
on every `PostToolUse(ExitPlanMode)`. Archive filename pattern is
`<DATE>_<slug>.md` under `.serena/memories/_archive/plans/`. The rolling
`_index.md` rollup lists each plan with date + title hook.

Implementation: invoke `scripts/show_recent_plans.sh` with the matching
flags and print its output. For `--body`, the script emits the full
markdown of one plan so the conversation has it in context for the
rest of the session.

When invoked with no arguments, show the titles list and offer
follow-ups (e.g. "load <slug> in full?"). When invoked with `--body`,
print the body verbatim and briefly summarize what the plan was about.

Operator workflow:
```
/plans                                                     # see recent
/plans --body 2026-05-14_lets-take-a-look-happy-alpaca     # pull one in
```
