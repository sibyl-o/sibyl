Synchronize all project documentation, Serena memories, and file organization with the current codebase state.

Usage: /sync

This is a thorough 9-layer audit. For each layer, read the current source of truth, compare against the docs, and update anything stale. Report what changed and what was already current.

---

## Layer 1: Codebase Stats

Gather fresh counts to use as the source of truth for all subsequent layers.

```bash
echo "=== Python src ===" && find src -name '*.py' | wc -l
echo "=== Python tests ===" && find tests -name '*.py' | wc -l
echo "=== Test count ===" && uv run pytest --co -q 2>/dev/null | tail -1
echo "=== OCaml ===" && find ocaml/lib ocaml/test -name '*.ml' 2>/dev/null | wc -l
echo "=== R scripts ===" && find . -name '*.R' -not -path './.venv/*' -not -path './renv/*' | wc -l
echo "=== SQL ===" && find . -name '*.sql' -not -path './.venv/*' | wc -l
echo "=== Stan ===" && find . -name '*.stan' | wc -l
echo "=== Src LOC ===" && find src -name '*.py' -exec cat {} + | wc -l
echo "=== Test LOC ===" && find tests -name '*.py' -exec cat {} + | wc -l
echo "=== Research items ===" && python3 -c "import json; d=json.load(open('research/index.json')); print(sum(len(json.load(open(f'research/categories/{v}'))) for v in d.values()))"
echo "=== Models ===" && python3 -c "import json; print(len(json.load(open('models/registry.json'))))"
echo "=== Deploy units ===" && find deploy -name '*.service' -o -name '*.timer' | wc -l
```

Record these numbers — they feed into every layer below.

---

## Layer 2: CLAUDE.md

Read `CLAUDE.md` and compare each section against the codebase:

- **Module map table** — For each row, verify the module still exists and the description matches. Check for new modules in `src/sibyl/` not listed.
- **Key ABCs & Hierarchies** — Verify class lists match actual implementations. Check for new strategy/exchange/domain subclasses.
- **Exchange auth** — Verify env var names match each exchange's `auth.py`.
- **Stats section** — Update file counts, LOC, test counts, model versions from Layer 1.
- **Trained models** — Read `models/*/metadata.json` for each production model. Update accuracy, AUC, feature count.
- **Dependencies** — Cross-check core/ML/DL/optional deps against `pyproject.toml`.

Only update lines that are actually stale. Do not rewrite sections that are current.

---

## Layer 3: Auto-Memory (MEMORY.md)

Path: `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`

- Read each memory file referenced in the index
- Verify facts are still accurate (model versions, test counts, system status)
- Update or remove stale entries
- Add new memories for significant changes made this session
- Keep MEMORY.md index under 200 lines

---

## Layer 4: Serena Memories

Use `mcp__plugin_serena_serena__list_memories` to see all memories.

Check key memories for staleness:
- `core/project_overview` (or `project_overview`) — file counts, test counts, model versions, exchange list
- `handoff/session_handoff` (or `session_handoff`) — latest session summary
- `core/domain_symbol_index` (or `domain_symbol_index`) — all 7 domains indexed?

Actions:
- Archive stale memories to `_archive/` topic using `rename_memory`
- Update memories with outdated stats using `edit_memory`
- Fill gaps — if a domain is missing from the symbol index, add it
- Ensure `project.yml` has `ignored_memory_patterns: ["_archive/.*"]`

---

## Layer 5: docs/KEY_CLASSES.md

Read `docs/KEY_CLASSES.md` and verify the class catalog matches the codebase:
- New classes added since last update?
- Removed or renamed classes?
- Focus on domains/modules that changed this session

Use `find_symbol` or `grep` for any class names that look suspicious.

---

## Layer 6: docs/SESSION_LOG.md

If work was done this session:
- Append an entry with: date, summary of work, key commit hashes
- Follow existing format (S-series or date-based)
- Keep it concise — 3-5 bullet points per session

---

## Layer 7: README Files

Check each README against its source of truth. Only update if stale.

| README | Source of Truth | What to Check |
|--------|----------------|---------------|
| `README.md` | Architecture + CLI | Exchange list, domain list, CLI examples |
| `models/README.md` | `models/registry.json` | Model count, versions, production vs experimental |
| `research/README.md` | `research/categories/*.json` | Item count, category count, status breakdown |
| `configs/README.md` | `configs/*.toml` | Profile list, schema |
| `scripts/README.md` | `scripts/` directory | Script inventory |
| `tests/README.md` | `tests/` directory + pytest | Test counts, directory structure |
| `deploy/README.md` | `deploy/` directory | Service count, unit list |

For directory-level READMEs (`src/sibyl/*/README.md`), only spot-check directories that were modified this session.

---

## Layer 8: Serena project.yml

Read `.serena/project.yml` and verify:

- **`languages`** — matches actual project languages. Note: SQL and Stan lack LSP support so they can't be added, but verify python/ocaml/r/bash/toml/yaml are present.
- **`initial_prompt`** — stats match Layer 1 counts? Model versions current? Exchange list complete?
- **`ignored_paths`** — patterns still relevant? Any new large file types to exclude?
- **`ignored_memory_patterns`** — `["_archive/.*"]` configured to hide archived memories?

Update only what's stale.

---

## Layer 9: File Organization Audit

Check for organizational issues:

### Root clutter
```bash
# Files at project root that might belong elsewhere
ls *.jsonl 2>/dev/null   # Runtime logs → data/logs/
ls *.log 2>/dev/null      # Log files → logs/
```

### Audit files in wrong location
```bash
# Audit reports should be in docs/audits/, not data/
ls data/audit_*.md data/audit_findings_*.md 2>/dev/null
```

### Untracked file scatter
```bash
# Check for untracked files in unexpected locations
git status --short | grep '??' | head -20
```

### Convention compliance
```bash
# Every domain should have plugin.py, model.py, parser.py, __init__.py
for d in src/sibyl/domains/*/; do
  domain=$(basename "$d")
  [ "$domain" = "shared" ] && continue
  [ "$domain" = "__pycache__" ] && continue
  for f in plugin.py model.py parser.py __init__.py; do
    [ ! -f "$d$f" ] && echo "MISSING: $d$f"
  done
done
```

### Gitignore gaps
```bash
# Check for common patterns that should be ignored
for pattern in "*.pyc" "__pycache__" ".env" ".DS_Store"; do
  grep -q "$pattern" .gitignore && echo "OK: $pattern" || echo "MISSING: $pattern"
done
```

### Report
For each issue found, report: location, problem, suggested fix.
Do NOT auto-fix file organization issues — report them for user approval.

---

## Output Summary

After completing all 9 layers, provide a concise report:

```
## Sync Complete

### Updated
- [list of docs/memories that were updated and what changed]

### Already Current
- [list of docs/memories that needed no changes]

### File Organization Issues
- [list of issues found with suggested fixes, if any]

### Serena Health
- Memories: X current, Y archived, Z updated this sync
- Config: [any changes made to project.yml]
```
