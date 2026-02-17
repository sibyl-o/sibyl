---
name: sync-before-commit
enabled: true
event: bash
pattern: git\s+commit
action: warn
---

**Pre-commit sync check required.**

Before committing, verify these are current with the changes being committed:

1. **MCP knowledge graph** — Use `mcp__memory__read_graph` to check if new classes/modules were added, paths changed, or relations altered. Update with `mcp__memory__*` tools as needed.
2. **Project CLAUDE.md** — Does module map, key classes, stats, or architecture need updating?
3. **Auto-memory MEMORY.md** — Does project status, test count, or key patterns need updating?
4. **README.md** — Do usage examples or feature descriptions need updating?

Run `git diff --cached --stat` to see what's being committed and determine which docs are affected.

If docs were already updated during this session, proceed with the commit. Only update what actually changed.
