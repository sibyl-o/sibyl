---
name: sync-before-commit
enabled: true
event: bash
pattern: (?:^|[;&|]\s*)git\s+commit\b
action: block
---

**Pre-commit sync check required.**

Before committing, verify these are current with the changes being committed:

1. **Serena memories** — Use `mcp__plugin_serena_serena__list_memories` to check if project context needs updating. Update with `write_memory`/`edit_memory` as needed.
2. **Project CLAUDE.md** — Does module map, key classes, stats, or architecture need updating?
3. **Auto-memory MEMORY.md** — Does project status, test count, or key patterns need updating?
4. **README.md** — Do usage examples or feature descriptions need updating?

Run `git diff --cached --stat` to see what's being committed and determine which docs are affected.

If docs were already updated during this session, proceed with the commit. Only update what actually changed.
