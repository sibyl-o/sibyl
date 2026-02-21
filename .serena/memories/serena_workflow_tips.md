# Serena Workflow Tips

## Session End Protocol
At the end of a session, use these tools in order:
1. `summarize_changes` — review what changed in this session
2. `prepare_for_new_conversation` — generates handoff context for the next session
3. Update memories if stats/patterns changed

## Custom Modes (in ~/.serena/modes/)
Switch modes during sessions with `switch_modes` tool:
- `testing` — test-focused work (patterns, counts, mock conventions)
- `training-pipeline` — ML training code (temporal safety, val splits, NaN handling)
- `risk-layer` — risk/trading/execution work (layer order, Kelly, cents)
- `audit` — code review, doc sync, registry validation

Usage: `switch_modes` with `["editing", "interactive", "testing"]`

## Preferred Tools for Common Tasks
- **Renaming across codebase**: Use `rename_symbol` instead of find-replace — LSP-backed, safe for ABC method renames that affect all 5 domains
- **Understanding dependencies**: Use `find_referencing_symbols` before modifying any ABC method or shared class
- **Complex multi-file refactors**: Use `think_about_task_adherence` mid-session to check for drift
- **Completing a task**: Use `think_about_whether_you_are_done` for systematic verification
- **Checking completeness**: Use `think_about_collected_information` before proposing changes to risk params or training configs

## Configuration
- `symbol_info_budget: 30` in project.yml (30s time budget for 194-file codebase)
- `initial_prompt` in project.yml reflects current stats (update after sessions that change stats)
- Memories are committed to git — update after significant sessions
